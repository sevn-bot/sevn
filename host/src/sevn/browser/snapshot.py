"""Accessibility snapshots with stable element refs (plan 0060 D3).

``Accessibility.getFullAXTree`` becomes an indented outline, one node per line::

    - textbox "Username" [ref=e3]

Refs name DOM nodes (``backendNodeId``) and stay the same across snapshots of the
same document; a navigation starts a new document and voids them. The outline is
cut to :data:`SNAPSHOT_BUDGET` characters.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Final

from sevn.browser.cdp import CDPMessage, CDPSession
from sevn.browser.cdp.protocol import as_int, as_list, as_object, as_str
from sevn.log import redact_string

SNAPSHOT_BUDGET: Final[int] = 12_000
_NAME_LIMIT: Final[int] = 200
_TRUNCATED: Final[str] = "- … (snapshot truncated: scroll or navigate to see the rest)"
# Structural roles that add depth but say nothing; their children are kept.
_SKIP: Final[frozenset[str]] = frozenset(
    {"generic", "none", "presentation", "InlineTextBox", "LineBreak", "ignored"}
)
_TEXT: Final[frozenset[str]] = frozenset({"StaticText", "text"})
_ROLE_NAMES: Final[dict[str, str]] = {"RootWebArea": "document", "WebArea": "document"}
_STATES: Final[tuple[str, ...]] = ("checked", "disabled", "expanded", "selected", "required")


@dataclass(slots=True)
class RefMap:
    """Refs for one document: ``eN`` ↔ ``backendNodeId``."""

    target_id: str
    loader_id: str
    by_node: dict[int, str] = field(default_factory=dict[int, str])
    by_ref: dict[str, int] = field(default_factory=dict[str, int])

    def ref_for(self, backend_node_id: int) -> str:
        ref = self.by_node.get(backend_node_id)
        if ref is None:
            ref = f"e{len(self.by_node) + 1}"
            self.by_node[backend_node_id] = ref
            self.by_ref[ref] = backend_node_id
        return ref


@dataclass(frozen=True, slots=True)
class Snapshot:
    text: str
    truncated: bool


@dataclass(slots=True)
class _Node:
    role: str
    name: str
    backend_id: int | None
    children: list[str]
    states: list[str]


def _value(entry: object) -> str:
    raw = as_object(entry).get("value")
    if isinstance(raw, str):
        return raw
    if isinstance(raw, bool | int | float):
        return str(raw).lower() if isinstance(raw, bool) else str(raw)
    return ""


def _parse(nodes: list[object]) -> tuple[list[str], dict[str, _Node]]:
    parsed: dict[str, _Node] = {}
    roots: list[str] = []
    for item in nodes:
        raw = as_object(item)
        node_id = as_str(raw.get("nodeId"))
        if not node_id:
            continue
        states: list[str] = []
        for prop in as_list(raw.get("properties")):
            prop_obj = as_object(prop)
            name = as_str(prop_obj.get("name"))
            if name in _STATES and _value(prop_obj.get("value")) in {"true", "mixed"}:
                states.append(name)
        role = "ignored" if raw.get("ignored") is True else _value(raw.get("role"))
        parsed[node_id] = _Node(
            role=role,
            # Redact before ``_clip``: a clipped secret no longer matches its registered value.
            name=" ".join(redact_string(_value(raw.get("name"))).split()),
            backend_id=as_int(raw.get("backendDOMNodeId")),
            children=[as_str(child) for child in as_list(raw.get("childIds"))],
            states=states,
        )
        if not as_str(raw.get("parentId")):
            roots.append(node_id)
    return roots, parsed


def _clip(text: str) -> str:
    return text if len(text) <= _NAME_LIMIT else text[: _NAME_LIMIT - 1] + "…"


def render(nodes: list[object], refs: RefMap, *, budget: int = SNAPSHOT_BUDGET) -> Snapshot:
    """Outline ``nodes`` (an ``Accessibility.getFullAXTree`` list) within ``budget``."""
    roots, parsed = _parse(nodes)
    lines: list[str] = []
    used = 0
    truncated = False
    stack: list[tuple[str, int, str]] = [(root, 0, "") for root in reversed(roots)]
    seen: set[str] = set()
    while stack:
        node_id, depth, parent_name = stack.pop()
        node = parsed.get(node_id)
        if node is None or node_id in seen:
            continue
        seen.add(node_id)
        child_depth = depth
        line: str | None = None
        if node.role in _TEXT:
            if node.name and node.name != parent_name:
                line = f'{"  " * depth}- text "{_clip(node.name)}"'
        elif node.role not in _SKIP and node.role:
            role = _ROLE_NAMES.get(node.role, node.role)
            parts = [f"{'  ' * depth}- {role}"]
            if node.name:
                parts.append(f'"{_clip(node.name)}"')
            parts.extend(f"[{state}]" for state in node.states)
            if node.backend_id is not None:
                parts.append(f"[ref={refs.ref_for(node.backend_id)}]")
            line = " ".join(parts)
            child_depth = depth + 1
        if line is not None:
            if used + len(line) + 1 + len(_TRUNCATED) > budget:
                truncated = True
                break
            lines.append(line)
            used += len(line) + 1
        name = node.name or parent_name
        stack.extend((child, child_depth, name) for child in reversed(node.children))
    if truncated:
        lines.append(_TRUNCATED)
    return Snapshot(text="\n".join(lines), truncated=truncated)


async def take(session: CDPSession, refs: RefMap) -> Snapshot:
    """Snapshot the page behind ``session``, reusing ``refs`` for known nodes."""
    result: CDPMessage = await session.send("Accessibility.getFullAXTree")
    return render(as_list(result.get("nodes")), refs)


__all__ = ["SNAPSHOT_BUDGET", "RefMap", "Snapshot", "render", "take"]
