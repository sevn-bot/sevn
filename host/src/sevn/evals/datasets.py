"""Agent datasets (plan 0095 D1).

A dataset is a ``pydantic-evals`` ``Dataset`` YAML file. Each case has
``inputs = {text, attachments?, setup?: {files: {path: content}}, allow_tools?}``, an
optional ``expected_output``, ``metadata = {tags, timeout_s}`` and its evaluators; the
dataset may list evaluators for every case, and the sevn-only top-level ``online: true``
marks its dataset-level evaluators for online scoring.

Datasets live in three places: bundled ``host/evals/agents/``, per bot
``$SEVN_HOME/evals/datasets/bots/<bot_id>/`` and per skill ``<root>/<skill>/evals/``.
A file holding a registered secret value or a key-shaped string is refused before it is
parsed (``secret_in_dataset``).
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Literal, cast

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator
from pydantic_evals import Dataset

from sevn.evals.errors import DatasetError
from sevn.evals.evaluators import EVALUATORS
from sevn.log import contains_secret
from sevn.paths import Paths
from sevn.skills.library import builtin_root

type DatasetSource = Literal["bundled", "bot", "skill"]

MAX_TIMEOUT_S = 600
DEFAULT_TIMEOUT_S = 300
_SUFFIX = ".yaml"
_ONLINE_KEY = "online"
_EVALUATOR_NAMES = frozenset(cls.get_serialization_name() for cls in EVALUATORS)


def _no_strings() -> list[str]:
    return []


def _no_files() -> dict[str, str]:
    return {}


class CaseSetup(BaseModel):
    """Files written into the case workspace before the turn."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    files: dict[str, str] = Field(default_factory=_no_files)

    @field_validator("files")
    @classmethod
    def _relative_paths(cls, files: dict[str, str]) -> dict[str, str]:
        for name in files:
            path = PurePosixPath(name)
            if name.strip() == "" or path.is_absolute() or ".." in path.parts or "\\" in name:
                raise ValueError("setup.files paths must stay inside the workspace")
        return files


def _no_setup() -> CaseSetup:
    return CaseSetup()


class AgentInputs(BaseModel):
    """One case's request."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    text: str = Field(min_length=1)
    attachments: list[str] = Field(default_factory=_no_strings)
    setup: CaseSetup = Field(default_factory=_no_setup)
    allow_tools: list[str] = Field(default_factory=_no_strings)


class AgentMetadata(BaseModel):
    """Tags and the per-case time limit."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    tags: list[str] = Field(default_factory=_no_strings)
    timeout_s: int = Field(default=DEFAULT_TIMEOUT_S, ge=1, le=MAX_TIMEOUT_S)


type AgentCases = Dataset[AgentInputs, object, AgentMetadata]


@dataclass(frozen=True, slots=True)
class AgentDataset:
    """A loaded dataset file."""

    name: str
    path: Path
    online: bool
    dataset: AgentCases


@dataclass(frozen=True, slots=True)
class DatasetRef:
    """A dataset file found by ``discover`` and where it came from."""

    path: Path
    source: DatasetSource
    name: str
    owner: str | None


def load_dataset(path: Path) -> AgentDataset:
    """Read, scan and validate one dataset file. Raises ``DatasetError``."""
    data = read_dataset(path)
    online = data.pop(_ONLINE_KEY, False)
    if not isinstance(online, bool):
        raise DatasetError("invalid_dataset", f"invalid dataset {path}: online must be a boolean")
    _check_evaluator_names(path, data)
    try:
        dataset = Dataset[AgentInputs, object, AgentMetadata].from_dict(
            data, custom_evaluator_types=EVALUATORS, default_name=path.stem
        )
    except ValidationError as exc:
        raise invalid_dataset(path, exc) from exc
    except (ValueError, ExceptionGroup) as exc:
        raise DatasetError("invalid_dataset", f"invalid dataset {path}: bad evaluator") from exc
    return AgentDataset(name=path.stem, path=path, online=online, dataset=dataset)


def read_dataset(path: Path) -> dict[str, object]:
    """The mapping in a dataset file. One that holds a secret is refused before it is parsed."""
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeError) as exc:
        raise DatasetError("invalid_dataset", f"cannot read dataset {path}") from exc
    if contains_secret(text):
        raise DatasetError(
            "secret_in_dataset",
            f"dataset {path} holds a secret value; store it as a secret and refer to it",
        )
    return _parse(path, text)


def invalid_dataset(path: Path, exc: ValidationError) -> DatasetError:
    """What is wrong with ``path``: the first error's place and rule, never the value."""
    return DatasetError("invalid_dataset", f"invalid dataset {path}: {_first(exc)}")


def _parse(path: Path, text: str) -> dict[str, object]:
    try:
        loaded: object = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        raise DatasetError("invalid_dataset", f"invalid dataset {path}: not YAML") from exc
    if not isinstance(loaded, dict):
        raise DatasetError("invalid_dataset", f"invalid dataset {path}: expected a mapping")
    return dict(cast("dict[str, object]", loaded))


def _check_evaluator_names(path: Path, data: Mapping[str, object]) -> None:
    """Refuse evaluators outside D2, including pydantic-evals' own defaults."""
    specs: list[object] = list(_items(data.get("evaluators")))
    for case in _items(data.get("cases")):
        if isinstance(case, Mapping):
            specs.extend(_items(cast("Mapping[str, object]", case).get("evaluators")))
    for spec in specs:
        name = _spec_name(spec)
        if name not in _EVALUATOR_NAMES:
            shown = name if name is not None else "?"
            raise DatasetError(
                "invalid_dataset", f"invalid dataset {path}: unknown evaluator {shown}"
            )


def _items(value: object) -> list[object]:
    return list(cast("list[object]", value)) if isinstance(value, list) else []


def _spec_name(spec: object) -> str | None:
    if isinstance(spec, str):
        return spec
    if isinstance(spec, Mapping):
        keys = list(cast("Mapping[object, object]", spec))
        if len(keys) == 1 and isinstance(keys[0], str):
            return keys[0]
    return None


def _first(exc: ValidationError) -> str:
    errors = exc.errors(include_input=False, include_url=False)
    if not errors:
        return "schema error"
    first = errors[0]
    where = ".".join(str(part) for part in first["loc"])
    return f"{where}: {first['msg']}" if where else first["msg"]


# --- locations ------------------------------------------------------------------------


def bundled_root(suite: str = "agents") -> Path | None:
    """``host/evals/<suite>`` of the source checkout, or ``None`` outside one."""
    here = Path(__file__).resolve()
    for parent in here.parents:
        candidate = parent / "host" / "evals" / suite
        if (parent / "host" / "src" / "sevn").is_dir() and candidate.is_dir():
            return candidate
    return None


def skill_roots() -> list[Path]:
    """Folders whose ``<skill>/evals/`` hold skill datasets."""
    return [builtin_root()]


def bots_root() -> Path:
    return Paths.from_env().home / "evals" / "datasets" / "bots"


def discover(*, bot_id: str | None = None, skill: str | None = None) -> list[DatasetRef]:
    """Dataset files, without loading them.

    No filter: bundled, every bot and every skill. ``bot_id``: bundled and that bot's.
    ``skill``: only that skill's.
    """
    if skill is not None:
        return _skill_refs(only=skill)
    found = _bundled_refs()
    found.extend(_bot_refs(only=bot_id))
    if bot_id is None:
        found.extend(_skill_refs(only=None))
    return found


def dataset_files(folder: Path) -> list[Path]:
    """The YAML files of ``folder`` by name; none when it does not exist."""
    if not folder.is_dir():
        return []
    return sorted(path for path in folder.glob(f"*{_SUFFIX}") if path.is_file())


def _bundled_refs() -> list[DatasetRef]:
    root = bundled_root()
    if root is None:
        return []
    return [DatasetRef(path, "bundled", path.stem, None) for path in dataset_files(root)]


def _bot_refs(*, only: str | None) -> list[DatasetRef]:
    root = bots_root()
    if only is not None:
        folders = [root / only] if _plain_name(only) else []
    else:
        folders = sorted(path for path in root.iterdir() if path.is_dir()) if root.is_dir() else []
    return [
        DatasetRef(path, "bot", path.stem, folder.name)
        for folder in folders
        for path in dataset_files(folder)
    ]


def _skill_refs(*, only: str | None) -> list[DatasetRef]:
    if only is not None and not _plain_name(only):
        return []
    found: list[DatasetRef] = []
    for root in skill_roots():
        if not root.is_dir():
            continue
        folders = [root / only] if only is not None else sorted(root.iterdir())
        for folder in folders:
            if folder.is_dir():
                found.extend(
                    DatasetRef(path, "skill", path.stem, folder.name)
                    for path in dataset_files(folder / "evals")
                )
    return found


def _plain_name(name: str) -> bool:
    """A bot id or skill name that names one folder (no separators, no dots)."""
    return name not in {"", ".", ".."} and "/" not in name and "\\" not in name


__all__ = [
    "MAX_TIMEOUT_S",
    "AgentDataset",
    "AgentInputs",
    "AgentMetadata",
    "CaseSetup",
    "DatasetRef",
    "bots_root",
    "bundled_root",
    "dataset_files",
    "discover",
    "invalid_dataset",
    "load_dataset",
    "read_dataset",
    "skill_roots",
]
