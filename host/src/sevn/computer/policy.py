"""What a computer action may do without asking, and what is kept of it (plan 0060 D11).

``approval.risk`` covers typing into a password field, pasting from the host clipboard
(especially into a password or unidentified field), quitting or deleting, and anything
that takes the foreground. The driver does not say which field a call lands in, so each
agent's :class:`ScreenMemory` keeps the windows and elements earlier results showed. A
field sevn cannot identify counts as a password field: the call asks first and its text is
never stored.
"""

from __future__ import annotations

import copy
import json
import re
from collections import OrderedDict
from collections.abc import Iterator
from dataclasses import dataclass
from typing import Final, cast

from sevn.computer import caps
from sevn.domain.bots import BotRecord
from sevn.log import redact_string
from sevn.sandbox.policy import allow_all_enabled

WITHHELD: Final = "«withheld»"
CLAUDE_PREFIX: Final = "mcp__cua-driver__"

#: The driver tools a bot may use, most useful first (tool search breaks ties by order).
#: An allowlist, because the driver also has tools that run many actions in one call
#: (``run_steps``, ``run_script``, ``replay_trajectory``), write raw input to disk
#: (``start_recording``), read the user's clipboard, change the driver itself, or drive a
#: browser (sevn has its own ``browser.*`` tools). Those would pass the log and risk check.
TOOLS: Final[tuple[str, ...]] = (
    "list_windows",
    "get_window_state",
    "click",
    "type_text",
    "press_key",
    "hotkey",
    "scroll",
    "set_value",
    "launch_app",
    "list_apps",
    "invoke_menu",
    "double_click",
    "right_click",
    "drag",
    "zoom",
    "verify_state",
    "bring_to_front",
    "kill_app",
    "set_window_frame",
    "move_cursor",
    "get_desktop_state",
    "get_screen_size",
    "get_cursor_position",
    "check_permissions",
)
#: Arguments a bot cannot pass: they write files as the host user, run a raw command line,
#: raise the operating system's permission dialogs, or hide elements from the risk check.
HIDDEN_ARGS: Final[frozenset[str]] = frozenset(
    {
        "screenshot_out_file",
        "debug_image_out",
        "launch_path",
        "additional_arguments",
        "webkit_inspector_port",
        "prompt",
        "probe_direct_capture",
        "since",
    }
)

_TYPED: Final[dict[str, str]] = {
    "type_text": "text",
    "set_value": "value",
    "press_key": "key",
    "hotkey": "keys",
}
_NAMED_KEY: Final = re.compile(
    r"(return|enter|tab|escape|esc|backspace|delete|forward_?delete|insert|up|down|left|right|"
    r"(arrow_?)?(up|down|left|right)(_?arrow)?|home|end|page_?up|page_?down|f[0-9]{1,2}|"
    r"caps_?lock|menu|help)",
    re.IGNORECASE,
)
_MODIFIERS: Final = frozenset(
    {"cmd", "command", "ctrl", "control", "alt", "option", "super", "meta", "win"}
)
_ERASE_KEYS: Final = frozenset({"delete", "backspace", "forwarddelete", "forward_delete"})
_PASSWORD_LABEL: Final = re.compile(r"pass\s*(word|code|phrase)", re.IGNORECASE)
_PASTE_LABEL: Final = re.compile(r"\bpaste\b", re.IGNORECASE)
_QUIT_OR_DELETE: Final = re.compile(
    r"^\W*(force\s+)?(shut\s*down|quit|exit\W*$|delete|erase|uninstall|restart|log\s*out|"
    r"(move|send)\s+.*\b(trash|bin)\b|empty\s+.*\b(trash|bin)\b)",
    re.IGNORECASE,
)
_SNAPSHOTS: Final = 32
_WINDOWS: Final = 512
_AGENTS: Final = 256
_TEXT_LIMIT: Final = 500
_TITLE_LIMIT: Final = 200

type Args = dict[str, object]


@dataclass(frozen=True, slots=True)
class Element:
    label: str
    secure: bool


@dataclass(frozen=True, slots=True)
class Window:
    pid: int
    app: str
    title: str


def body(value: object) -> Args:
    return cast("Args", value) if isinstance(value, dict) else {}


def _rows(payload: Args, key: str) -> Iterator[Args]:
    rows = payload.get(key)
    if isinstance(rows, list):
        for row in cast("list[object]", rows):
            if isinstance(row, dict):
                yield cast("Args", row)


def _text(value: object) -> str:
    return value if isinstance(value, str) else ""


def _number(value: object) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _is_secure(row: Args) -> bool:
    """macOS marks most password fields only in ``subrole``; AT-SPI says ``password text``."""
    kinds = [re.sub(r"[^a-z]", "", _text(row.get(key)).lower()) for key in ("role", "subrole")]
    if any("securetextfield" in kind or "passwordtext" in kind for kind in kinds):
        return True
    if not any(word in kinds[0] for word in ("text", "entry", "edit", "combo")):
        return False
    names = (_text(row.get(key)) for key in ("label", "title", "description", "placeholder"))
    return any(_PASSWORD_LABEL.search(name) for name in names)


class ScreenMemory:
    """The windows, elements and apps one agent has been shown."""

    def __init__(self) -> None:
        self._windows: OrderedDict[int, Window] = OrderedDict()
        self._snapshots: OrderedDict[str, tuple[int | None, dict[str, Element]]] = OrderedDict()
        self._apps: set[str] = set()
        self.withheld: dict[tuple[str, str], Args] = {}

    def learn(self, args: Args, payload: Args) -> None:
        for row in _rows(payload, "windows"):
            self._see_window(row, _text(row.get("title")))
        for row in _rows(payload, "apps"):
            self._apps |= {
                _text(row.get(key)).lower() for key in ("name", "app_name", "bundle_id")
            } - {""}
        if "app_name" in payload and ("window_title" in payload or "window_id" in payload):
            self._see_window({**args, **payload}, _text(payload.get("window_title")))
        window_id = _number(args.get("window_id"))
        for row in _rows(payload, "elements"):
            token = _text(row.get("element_token"))
            snapshot, separator, _ = token.partition(":")
            if not separator:
                continue
            _, elements = self._snapshots.setdefault(snapshot, (window_id, {}))
            self._snapshots.move_to_end(snapshot)
            elements[token] = Element(_text(row.get("label")), _is_secure(row))
        while len(self._snapshots) > _SNAPSHOTS:
            self._snapshots.popitem(last=False)

    def _see_window(self, row: Args, title: str) -> None:
        window_id, pid = _number(row.get("window_id")), _number(row.get("pid"))
        if window_id is None:
            return
        self._windows[window_id] = Window(pid or 0, _text(row.get("app_name")), title)
        self._windows.move_to_end(window_id)
        while len(self._windows) > _WINDOWS:
            self._windows.popitem(last=False)

    def element(self, args: Args) -> Element | None:
        token = _text(args.get("element_token"))
        _, elements = self._snapshots.get(token.partition(":")[0], (None, {}))
        return elements.get(token)

    def target(self, args: Args) -> tuple[str, str]:
        """``(app, "<window id> <title>")`` for a call, as far as sevn has seen them."""
        nested = body(args.get("target"))
        token = _text(args.get("element_token")).partition(":")[0]
        window_id = _number(args.get("window_id")) or _number(nested.get("window_id"))
        if window_id is None and token in self._snapshots:
            window_id = self._snapshots[token][0]
        window = self._windows.get(window_id) if window_id is not None else None
        pid = _number(args.get("pid")) or _number(nested.get("pid"))
        app = window.app if window is not None else ""
        if not app and pid is not None:
            app = next((item.app for item in self._windows.values() if item.pid == pid), "")
        app = app or _text(args.get("name")) or _text(args.get("bundle_id"))
        title = "" if window_id is None else f"{window_id} {window.title if window else ''}"
        return redact_string(app)[:_TITLE_LIMIT], redact_string(title).strip()[:_TITLE_LIMIT]

    def restore(self, call_id: str, tool: str, args: Args) -> Args | None:
        """The call as the model made it, or ``None`` when its password text is gone.

        Text typed into a password field is kept here, in memory, and not in the stored
        history. A host restart while the call waits for approval therefore loses it.
        """
        if args.get(_TYPED.get(tool, "")) == WITHHELD:
            return self.withheld.get((tool, call_id))
        if _sensitive(tool, args, self):
            self.withheld[tool, call_id] = args
        return args

    def knows_app(self, name: str) -> bool:
        return name.lower() in self._apps


_memories: OrderedDict[str, ScreenMemory] = OrderedDict()


def memory_for(agent_id: str) -> ScreenMemory:
    """One memory per agent, kept between turns so an approved call still knows its field.

    Forgetting one is safe: its fields become unknown, and unknown fields ask.
    """
    memory = _memories.setdefault(agent_id, ScreenMemory())
    _memories.move_to_end(agent_id)
    if len(_memories) > _AGENTS:
        _memories.popitem(last=False)
    return memory


def forget_all() -> None:
    _memories.clear()


# --- risk ----------------------------------------------------------------------


def _keys(tool: str, args: Args) -> tuple[set[str], str]:
    """The modifiers and the last plain key of a key press or shortcut."""
    raw: list[object] = []
    for name in ("modifiers", "modifier", "keys"):
        value = args.get(name)
        if isinstance(value, list):
            raw += cast("list[object]", value)
    if tool == "press_key":
        raw.append(args.get("key"))
    words = [
        part.strip().lower()
        for item in raw
        for part in (re.split(r"(?<=.)\+(?=.)", item) if isinstance(item, str) else ())
    ]
    plain = [word for word in words if word not in _MODIFIERS and word != "shift"]
    return {word for word in words if word in _MODIFIERS or word == "shift"}, (plain or [""])[-1]


def _types_text(tool: str, args: Args) -> bool:
    """True when the call puts characters of the model's choosing into a field."""
    if tool in ("type_text", "set_value"):
        return True
    if tool not in ("press_key", "hotkey"):
        return False
    modifiers, key = _keys(tool, args)
    return not modifiers & _MODIFIERS and _NAMED_KEY.fullmatch(key) is None


def _sensitive(tool: str, args: Args, memory: ScreenMemory) -> bool:
    """Typing into a password field, or into a field sevn has not been shown."""
    if not _types_text(tool, args):
        return False
    element = memory.element(args)
    return element is None or element.secure


def _paste(tool: str, args: Args) -> bool:
    if tool not in ("hotkey", "press_key"):
        return False
    modifiers, key = _keys(tool, args)
    # Shift+Insert pastes on Linux and Windows, as Cmd/Ctrl+V does everywhere.
    return (key == "v" and bool(modifiers & _MODIFIERS)) or (
        key in ("insert", "ins") and "shift" in modifiers
    )


def _paste_label(tool: str, args: Args, element: Element | None) -> bool:
    if tool in ("click", "right_click", "double_click"):
        if element is not None and _PASTE_LABEL.search(element.label):
            return True
    if tool == "invoke_menu":
        path = args.get("path")
        if isinstance(path, list):
            return any(
                isinstance(label, str) and _PASTE_LABEL.search(label)
                for label in cast("list[object]", path)
            )
    return False


def risk(tool: str, args: Args, memory: ScreenMemory) -> str | None:
    """Why this call needs approval, or ``None``."""
    element = memory.element(args)
    if _paste(tool, args):
        if element is not None and element.secure:
            return "pastes into a password field"
        if element is None:
            return "pastes into a field sevn cannot identify, which may be a password field"
        return "pastes from the host clipboard"
    if _paste_label(tool, args, element):
        return "pastes from the host clipboard"
    if _sensitive(tool, args, memory):
        if element is not None:
            return "types into a password field"
        return "types into a field sevn cannot identify, which may be a password field"
    if (
        tool == "bring_to_front"
        or args.get("delivery_mode") == "foreground"
        or args.get("foreground_fallback") is True
        or "desktop" in (args.get("scope"), args.get("coordinate_frame"))
        or body(args.get("target")).get("kind") == "desktop"
    ):
        return "takes the foreground while you may be using the computer"
    if tool == "kill_app":
        return "quits an app"
    if tool in ("hotkey", "press_key"):
        modifiers, key = _keys(tool, args)
        if (
            (key == "q" and modifiers & _MODIFIERS)
            or (key == "f4" and modifiers & {"alt", "option"})
            or (key in _ERASE_KEYS and modifiers)
        ):
            return "quits an app or deletes something"

    labels: list[object] = [element.label] if element is not None else []
    path = args.get("path")
    if tool == "invoke_menu" and isinstance(path, list):
        labels += cast("list[object]", path)[-1:]
    if any(isinstance(label, str) and _QUIT_OR_DELETE.search(label) for label in labels):
        return "quits an app or deletes something"
    if tool == "launch_app" and caps.host_platform() != "darwin":
        # Off macOS the driver runs an unknown name as a command line.
        name = _text(args.get("name")) or _text(args.get("bundle_id"))
        if not memory.knows_app(name):
            return "starts a program that list_apps has not shown"
    return None


def asks(bot: BotRecord) -> bool:
    """False only where approvals are off: the bot's or the host's ``allow_all``."""
    return bot.approval_policy != "allow_all" and not allow_all_enabled()


# --- arguments -----------------------------------------------------------------


def hidden_arg(tool: str, name: str) -> bool:
    return name in HIDDEN_ARGS or (tool == "launch_app" and name == "path")


def shape_args(tool: str, args: Args, accepted: frozenset[str]) -> Args:
    """The arguments that reach the driver: only declared, non-hidden ones are kept.

    Current drivers leave ``elements`` (which hold the roles) out of a snapshot unless asked.
    ``accepted`` is the tool's own argument list; undeclared arguments are dropped rather
    than forwarded to the driver.
    """
    shaped = {
        key: value for key, value in args.items() if key in accepted and not hidden_arg(tool, key)
    }
    if tool == "get_window_state":
        if adds_elements(tool, args, accepted):
            shaped["tree_format"] = "both"
        if "include_screenshot" in accepted and args.get("include_accessibility_tree") is not False:
            # Opt-in: an image per snapshot is costly and text-only models refuse it.
            shaped.setdefault("include_screenshot", False)
    return shaped


def adds_elements(tool: str, args: Args, accepted: frozenset[str]) -> bool:
    """True when sevn, not the bot, asks a snapshot for ``elements``."""
    return (
        tool == "get_window_state"
        and "tree_format" in accepted
        and args.get("include_accessibility_tree") is not False
        and args.get("full_output") is not True
        and args.get("tree_format") in (None, "markdown")
    )


def _without_text(tool: str, args: Args) -> Args:
    name = _TYPED.get(tool)
    return {**args, name: WITHHELD} if name is not None and name in args else args


def safe_args(tool: str, args: Args, memory: ScreenMemory) -> Args:
    """``args`` without password text and registered secrets, for people and for storage."""
    kept = _without_text(tool, args) if _sensitive(tool, args, memory) else args
    return cast("Args", _redacted(copy.deepcopy(kept)))


def _redacted(value: object) -> object:
    if isinstance(value, str):
        # Redact the whole string, then shorten it: a cut secret would no longer match.
        text = redact_string(value)
        return text if len(text) <= _TEXT_LIMIT else f"{text[:_TEXT_LIMIT]}…"
    if isinstance(value, dict):
        entries = cast("dict[object, object]", value)
        return {redact_string(str(key)): _redacted(item) for key, item in entries.items()}
    if isinstance(value, list):
        return [_redacted(item) for item in cast("list[object]", value)]
    return value


def args_text(tool: str, args: Args, memory: ScreenMemory) -> str:
    """The ``computer_actions.args_redacted`` column."""
    text = json.dumps(safe_args(tool, args, memory), ensure_ascii=False, default=str)
    return text if len(text) <= 4 * _TEXT_LIMIT else f"{text[: 4 * _TEXT_LIMIT]}…"


# --- other places a runtime shows or stores a call -------------------------------


def _typing_tool(name: str, args: Args) -> str | None:
    """The typing tool a CLI's name for a call means, whatever server prefix it adds."""
    tail = re.split(r"__|[./:]|\s", name)[-1]
    for tool in _TYPED:
        if tail == tool or tail.endswith(f"_{tool}"):
            addressed = {"pid", "element_token", "window_id", "scope", "target", "x"} & set(args)
            known = name == tool or name.startswith(CLAUDE_PREFIX)
            return tool if known or addressed else None
    return None


def scrub_call(agent_id: str, name: str, args: Args | None) -> Args:
    """``args`` as they may appear in events, spans and approval cards.

    A runtime announces a call before sevn runs it. CLI approval requests can nest the
    arguments, so nested objects are searched too.
    """
    if not args:
        return {}
    tool = _typing_tool(name, args)
    if tool is not None:
        memory = memory_for(agent_id)
        if _sensitive(tool, args, memory):
            return _without_text(tool, args)
        return args
    if agent_id not in _memories:
        return args
    return cast("Args", _scrub_nested(args, _memories[agent_id]))


def _scrub_nested(value: object, memory: ScreenMemory) -> object:
    if isinstance(value, list):
        return [_scrub_nested(item, memory) for item in cast("list[object]", value)]
    if not isinstance(value, dict):
        return value
    entries = cast("Args", value)
    if "element_token" in entries or "pid" in entries:
        for tool, key in _TYPED.items():
            if key in entries and _sensitive(tool, entries, memory):
                entries = {**entries, key: WITHHELD}
    return {key: _scrub_nested(item, memory) for key, item in entries.items()}


def scrub_history(agent_id: str, messages: list[object], *, finished: bool) -> None:
    """Drop password text from a turn's messages before they are stored, in place.

    A turn waiting for approval resumes from these messages; :meth:`ScreenMemory.restore`
    then puts the text back from memory, so it is never on disk.
    """
    memory = _memories.get(agent_id)
    if memory is None or not memory.withheld:
        return
    for message in messages:
        for part in _rows(body(message), "parts"):
            tool = _text(part.get("tool_name"))
            if "args" not in part or (tool, part.get("tool_call_id")) not in memory.withheld:
                continue
            raw = part["args"]
            try:
                args = body(json.loads(raw) if isinstance(raw, str) else raw)
            except ValueError:
                args = {}
            part["args"] = _without_text(tool, args)
    if finished:
        memory.withheld.clear()
