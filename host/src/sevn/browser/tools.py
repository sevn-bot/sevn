"""The deferred ``browser.*`` tools (plan 0060 D2-D4), registered through K-REG.

Each bot drives its own Chrome (:mod:`sevn.browser.lifecycle`), launched on first
use. ``browser.snapshot`` gives refs (``e12``) that ``click``/``type``/``press``
take; a navigation voids them (``stale_ref``). ``browser.evaluate`` runs page
JavaScript only after approval unless the bot's policy is ``allow_all`` (D4), and
its result is size-capped and redacted. ``browser.assist`` hands the browser to the
user (D6). ``browser.fill_secret`` types a ``secret://`` handle's value host-side, so
the value never passes through the model; it waits for owner approval naming the
origin, field ref and handle unless the bot's policy is ``allow_all``, and refuses
an origin where ``browser.evaluate`` ran (D7). Failures return
``{"error": <code>, "message": …}`` so the model can recover.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import sys
from collections.abc import Awaitable, Callable, Generator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Final, Literal, cast
from urllib.parse import urlsplit

from pydantic_ai.messages import BinaryContent

from sevn.browser.assist import request_assist
from sevn.browser.cdp import CDPError, CDPSession
from sevn.browser.cdp.protocol import as_str
from sevn.browser.chrome import resolve_chrome_executable, resolve_headless
from sevn.browser.element import KEYS, ElementError, ElementHandle, dispatch_key
from sevn.browser.errors import BrowserError
from sevn.browser.lifecycle import BotBrowser, launch, running
from sevn.browser.page import Page, PageError
from sevn.browser.persistence import record_profile
from sevn.browser.redaction import redact_browser_credential_paths
from sevn.browser.snapshot import RefMap, take
from sevn.computer.approvals import require_approval
from sevn.computer.errors import ComputerError
from sevn.config import Settings
from sevn.contracts.errors import ProtocolError
from sevn.domain.bots import BotRecord
from sevn.domain.session import open_session
from sevn.log import logger, redact_string
from sevn.runtime.approvals import record_pending_approval
from sevn.sandbox.policy import allow_all_enabled
from sevn.secrets.errors import SecretsBackendError
from sevn.secrets.inject import resolve_ref
from sevn.secrets.registry import register
from sevn.store.models import Bot as BotRow
from sevn.tools.registry import TurnDeps, register_toolset

# Search order: Pydantic AI's deferred-tool search breaks ties by toolset order, so a
# plain "browser" query surfaces the login workflow (fill_secret, assist) before tabs
# and the approval-gated evaluate even within the shared 20-hit search budget.
TOOL_NAMES: Final[tuple[str, ...]] = (
    "browser.open",
    "browser.navigate",
    "browser.snapshot",
    "browser.click",
    "browser.type",
    "browser.fill_secret",
    "browser.press",
    "browser.assist",
    "browser.scroll",
    "browser.screenshot",
    "browser.tabs",
    "browser.evaluate",
)
# Characters of JSON an evaluate result may return to the model.
EVALUATE_LIMIT: Final[int] = 16_000
# Shortest whitespace variant of a filled secret that is worth redacting.
_VARIANT_MIN: Final[int] = 8
_HTML_SPACE: Final[re.Pattern[str]] = re.compile(r"[ \t\n\f\r]+")
_SCROLL_STEP: Final[int] = 600
_URL_SCHEMES: Final[frozenset[str]] = frozenset({"http", "https"})

type ToolResult = dict[str, object]
type ScrollDirection = Literal["up", "down", "left", "right"]
type TabAction = Literal["list", "activate", "close"]


@dataclass(slots=True)
class _State:
    """Per-bot tool state for one running browser."""

    browser: BotBrowser
    active: str | None = None
    refs: RefMap | None = None
    dialogs_handled: set[str] = field(default_factory=set[str])
    # Origins where ``browser.evaluate`` ran: page scripts there may read typed input (D7).
    scripted: set[str] = field(default_factory=set[str])
    # Origins where a secret was filled: page scripts must not run there either (D7).
    secret_filled: set[str] = field(default_factory=set[str])
    # Origins the user typed on during ``browser.assist``: no page scripts there either (D7).
    assisted: set[str] = field(default_factory=set[str])


_states: dict[str, _State] = {}
_locks: dict[str, asyncio.Lock] = {}


def _failure(error: BrowserError) -> ToolResult:
    return {"error": error.code, "message": error.message}


async def _guard(body: Callable[[], Awaitable[ToolResult]]) -> ToolResult:
    """Run one tool body; typed failures become ``{"error", "message"}``."""
    try:
        return await body()
    except BrowserError as exc:
        return _failure(exc)
    except PageError as exc:
        return _failure(BrowserError("not_found", redact_string(str(exc))))
    except (ElementError, CDPError) as exc:
        return _failure(BrowserError("invalid_params", redact_string(str(exc))))
    except (RuntimeError, TimeoutError) as exc:
        logger.warning("browser tool failed: {error}", error=str(exc))
        return _failure(
            BrowserError("chrome_start_failed", "the browser stopped responding; try again")
        )


# One page operation per bot at a time: parallel tool calls must not race the D7
# scripted/secret origin bookkeeping or navigate between an approval and its script.
_operations: dict[str, asyncio.Lock] = {}


async def _run(bot_id: str, body: Callable[[], Awaitable[ToolResult]]) -> ToolResult:
    async with _operations.setdefault(bot_id, asyncio.Lock()):

        async def checked() -> ToolResult:
            await require_browser_enabled(bot_id)
            return await body()

        return await _guard(checked)


async def _state(bot_id: str) -> _State:
    """The bot's browser state, launching Chrome on first use."""
    lock = _locks.setdefault(bot_id, asyncio.Lock())
    async with lock:
        browser = running(bot_id)
        if browser is None:
            settings = await asyncio.to_thread(Settings.load)
            chrome = resolve_chrome_executable(settings)
            if chrome is None:
                raise BrowserError(
                    "chrome_not_found", "no Chrome or Chromium found; set browser.chrome_path"
                )
            headless = resolve_headless(
                settings.browser.headless, platform=sys.platform, environ=dict(os.environ)
            )
            browser = await launch(
                bot_id,
                chrome_path=chrome,
                headless=headless,
                transport=settings.browser.transport,
            )
            await record_profile(bot_id, browser.profile)
        state = _states.get(bot_id)
        if state is None or state.browser is not browser:
            state = _State(browser)
            _states[bot_id] = state
        return state


async def _active_page(state: _State) -> Page:
    """The tab the bot works in; the first tab when the active one is gone."""
    targets = [as_str(item.get("targetId")) for item in await state.browser.session.page_targets()]
    if state.active not in targets:
        state.refs = None
        if targets:
            state.active = targets[0]
        else:
            opened = await state.browser.session.open_tab("about:blank")
            state.active = str(opened["target_id"])
    page = await state.browser.page_for(state.active or "")
    if state.active not in state.dialogs_handled:
        # A JavaScript dialog blocks the page; dismiss it so the tools keep working.
        await page.enable_dialog_auto_handler(accept=False)
        state.dialogs_handled.add(state.active or "")
    return page


def _origin(url: str) -> str:
    parts = urlsplit(url)
    scheme = parts.scheme.lower()
    host = (parts.hostname or "").lower()
    port = parts.port
    default = (scheme == "http" and port == 80) or (scheme == "https" and port == 443)
    authority = host if port is None or default else f"{host}:{port}"
    return f"{scheme}://{authority}"


async def _assist_origin(bot_id: str) -> str | None:
    """The origin of the tab the user drives during an assist; never starts Chrome."""
    if running(bot_id) is None:
        return None
    try:
        return _origin(await (await _active_page(await _state(bot_id))).url())
    except (BrowserError, PageError, CDPError, RuntimeError, ConnectionError, TimeoutError):
        return None


async def require_browser_enabled(bot_id: str) -> None:
    """Read the bot switch and host profile now: a running tool must fail closed."""
    from sevn.domain.bots import BotService
    from sevn.domain.errors import DomainError

    try:
        bot = await BotService().get(bot_id)
    except DomainError as exc:
        raise BrowserError("not_found", "bot not found") from exc
    if not browser_allowed(bot):
        raise BrowserError("disabled", "browser tools are off for this bot or this host profile")


async def view_session(bot_id: str) -> CDPSession | None:
    """The page session of the bot's active tab, or ``None`` when its browser is not running.

    The live view (D5) and user input during an assist (D6) use it; it never launches Chrome.
    """
    await require_browser_enabled(bot_id)
    if running(bot_id) is None:
        return None
    state = await _state(bot_id)
    return (await _active_page(state)).session


def _secret_handle(secret: str) -> str:
    handle = secret.strip()
    if not handle.startswith("secret://"):
        raise BrowserError(
            "invalid_params", "secret must be a secret:// handle; never pass the value itself"
        )
    return handle


async def _secret_value(handle: str, deps: TurnDeps) -> str:
    """Resolve ``handle`` host-side for this bot and agent. The value stays in this process."""
    try:
        value = await resolve_ref(handle, bot_id=deps.bot_id, agent_id=deps.agent_id or None)
    except ProtocolError as exc:
        if exc.code == "not_found":
            raise BrowserError("not_found", f"no secret {handle}; ask the user to add it") from None
        raise BrowserError("invalid_params", "invalid secret handle") from None
    except SecretsBackendError as exc:
        raise BrowserError("not_found", f"the secret store is unavailable ({exc.code})") from None
    for variant in _page_variants(value):
        register(handle, variant)
    return value


def _page_variants(value: str) -> set[str]:
    """``value`` as a page may show it: a one-line field replaces or drops newlines, and
    HTML collapses spaces (but keeps non-breaking ones, which ``str.split`` would not).

    Redaction matches exact values, so these forms must be registered too. Short ones are
    left out: they would redact ordinary text.
    """
    lines = value.replace("\r\n", "\n").replace("\r", "\n")
    shown: set[str] = set()
    for form in (value, lines, lines.replace("\n", " "), lines.replace("\n", "")):
        collapsed = _HTML_SPACE.sub(" ", form)
        shown |= {form, form.strip(), collapsed, collapsed.strip(), " ".join(form.split())}
    return {item for item in shown if item != value and len(item) >= _VARIANT_MIN}


def _checked_url(url: str) -> str:
    cleaned = url.strip()
    if cleaned == "about:blank":
        return cleaned
    parts = urlsplit(cleaned)
    if parts.scheme not in _URL_SCHEMES or not parts.netloc:
        raise BrowserError("invalid_params", "an http or https URL is required")
    return cleaned


async def _where(page: Page, target_id: str) -> ToolResult:
    return {"target_id": target_id, "url": await page.url(), "title": await page.title()}


async def _element(state: _State, ref: str) -> tuple[Page, ElementHandle]:
    """The node behind ``ref``, or ``stale_ref`` when the page moved on."""
    stale = BrowserError(
        "stale_ref",
        f"ref {ref!r} is not on the current page; take a fresh browser.snapshot",
    )
    page = await _active_page(state)
    refs = state.refs
    if refs is None or refs.target_id != state.active or ref not in refs.by_ref:
        raise stale
    if await page.loader_id() != refs.loader_id:
        state.refs = None
        raise stale
    backend_id = refs.by_ref[ref]
    try:
        await page.session.send("DOM.describeNode", {"backendNodeId": backend_id})
    except CDPError as exc:
        raise stale from exc
    return page, ElementHandle(page.session, backend_node_id=backend_id)


def _web_origin(origin: str) -> str:
    if origin == "://" or not origin.startswith(("http://", "https://")):
        raise BrowserError("invalid_params", "the page origin is unavailable")
    return origin


async def _fill_secret_origin(state: _State, ref: str) -> str:
    """Validate ``ref`` and return the active page origin for a secret fill."""
    page, _element_handle = await _element(state, ref)
    origin = _web_origin(_origin(await page.url()))
    if origin in state.scripted:
        raise BrowserError(
            "origin_scripted",
            "browser.evaluate ran on this site, so its scripts could read the secret; "
            "ask the user with browser.assist instead",
        )
    return origin


async def fill_secret_origin(bot_id: str, ref: str, secret: str) -> str:
    """Capture the page origin before a Pydantic AI approval card is built."""
    async with _operations.setdefault(bot_id, asyncio.Lock()):
        await require_browser_enabled(bot_id)
        _secret_handle(secret)
        state = await _state(bot_id)
        return await _fill_secret_origin(state, ref)


_expected_fill_origin: ContextVar[str | None] = ContextVar(
    "sevn_expected_fill_origin", default=None
)


@contextmanager
def expected_fill_origin(origin: str) -> Generator[None]:
    """Require the resumed fill to stay on the origin shown on its approval card."""
    token = _expected_fill_origin.set(origin)
    try:
        yield
    finally:
        _expected_fill_origin.reset(token)


async def approved_fill_secret_origin(tool_call_id: str) -> str | None:
    """The origin recorded on a resolved ``browser.fill_secret`` approval."""
    if not tool_call_id:
        return None
    from sqlalchemy import select

    from sevn.store.models import PendingRequest

    async with open_session() as session:
        rows = list(
            await session.scalars(
                select(PendingRequest)
                .where(PendingRequest.tool_call_id == tool_call_id)
                .where(PendingRequest.kind == "approval")
                .order_by(PendingRequest.created_at.desc())
                .limit(1)
            )
        )
    if not rows:
        return None
    origin = rows[0].payload.get("origin")
    return origin if isinstance(origin, str) and origin else None


async def _revalidated_element(state: _State, ref: str, origin: str) -> tuple[Page, ElementHandle]:
    """Re-resolve ``ref`` after an approval wait and require the approved origin."""
    page, element = await _element(state, ref)
    current = _web_origin(_origin(await page.url()))
    if current != origin:
        state.refs = None
        raise BrowserError(
            "stale_ref",
            f"ref {ref!r} moved to another origin while approval was pending; "
            "take a fresh browser.snapshot",
        )
    if current in state.scripted:
        raise BrowserError(
            "origin_scripted",
            "browser.evaluate ran on this site, so its scripts could read the secret; "
            "ask the user with browser.assist instead",
        )
    return page, element


def _redacted(value: object) -> object:
    if isinstance(value, str):
        return redact_browser_credential_paths(redact_string(value))
    if isinstance(value, list):
        return [_redacted(item) for item in cast("list[object]", value)]
    if isinstance(value, dict):
        mapping = cast("dict[object, object]", value)
        return {str(key): _redacted(item) for key, item in mapping.items()}
    return value


def _capped(value: object) -> tuple[object, bool]:
    text = json.dumps(value, ensure_ascii=False, default=str)
    if len(text) <= EVALUATE_LIMIT:
        return value, False
    source = value if isinstance(value, str) else text
    return source[:EVALUATE_LIMIT], True


async def _approval_policy(bot_id: str) -> str:
    async with open_session() as session:
        row = await session.get(BotRow, bot_id)
        if row is None:
            raise BrowserError("not_found", "bot not found")
        return row.approval_policy


async def _ask_approval(agent_id: str, name: str, args: dict[str, object]) -> str:
    """Record a standalone waiting approval card for one browser tool call."""
    return await record_pending_approval(agent_id, name, args, risk="high")


def browser_toolset(deps: TurnDeps) -> dict[str, object]:
    """The browser tools for one turn."""
    bot_id = deps.bot_id

    async def open_tab(url: str) -> ToolResult:
        """Open ``url`` in a new tab of this bot's browser and make it the active tab."""

        async def body() -> ToolResult:
            destination = _checked_url(url)
            state = await _state(bot_id)
            targets = await state.browser.session.page_targets()
            reusable = [
                as_str(item.get("targetId"))
                for item in targets
                if as_str(item.get("url")) == "about:blank"
            ]
            if state.active is None and len(targets) == 1 and reusable:
                target_id = reusable[0]
            else:
                target_id = str((await state.browser.session.open_tab("about:blank"))["target_id"])
            state.active = target_id
            state.refs = None
            page = await _active_page(state)
            await page.goto(destination)
            return await _where(page, target_id)

        return await _run(bot_id, body)

    async def navigate(url: str) -> ToolResult:
        """Load ``url`` in the active tab and wait for the page to finish loading."""

        async def body() -> ToolResult:
            destination = _checked_url(url)
            state = await _state(bot_id)
            page = await _active_page(state)
            state.refs = None
            await page.goto(destination)
            return await _where(page, state.active or "")

        return await _run(bot_id, body)

    async def snapshot() -> ToolResult:
        """An accessibility outline of the active tab with element refs like ``e12``.

        Take a fresh snapshot after every navigation: refs from an older page fail
        with ``stale_ref``.
        """

        async def body() -> ToolResult:
            state = await _state(bot_id)
            page = await _active_page(state)
            target_id = state.active or ""
            loader_id = await page.loader_id()
            refs = state.refs
            if refs is None or refs.target_id != target_id or refs.loader_id != loader_id:
                refs = RefMap(target_id=target_id, loader_id=loader_id)
                state.refs = refs
            taken = await take(page.session, refs)
            where = await _where(page, target_id)
            return {**where, "snapshot": taken.text, "truncated": taken.truncated}

        return await _run(bot_id, body)

    async def click(ref: str) -> ToolResult:
        """Click the element ``ref`` from the latest snapshot."""

        async def body() -> ToolResult:
            state = await _state(bot_id)
            _page, element = await _element(state, ref)
            await element.click()
            return {"ok": True}

        return await _run(bot_id, body)

    async def type_text(ref: str, text: str) -> ToolResult:
        """Type ``text`` into the element ``ref`` (it is focused first)."""

        async def body() -> ToolResult:
            state = await _state(bot_id)
            _page, element = await _element(state, ref)
            await element.type(text)
            return {"ok": True}

        return await _run(bot_id, body)

    async def press(key: str, ref: str | None = None) -> ToolResult:
        """Press one key (Enter, Tab, Escape, arrows, PageDown, …) on the focused element.

        Pass ``ref`` to focus that element first.
        """

        async def body() -> ToolResult:
            if key not in KEYS:
                raise BrowserError("invalid_params", f"unsupported key; use one of {sorted(KEYS)}")
            state = await _state(bot_id)
            if ref is not None:
                page, element = await _element(state, ref)
                await element.focus()
            else:
                page = await _active_page(state)
            await dispatch_key(page.session, key)
            return {"ok": True}

        return await _run(bot_id, body)

    async def scroll(direction: ScrollDirection = "down", amount: int = _SCROLL_STEP) -> ToolResult:
        """Scroll the active tab by ``amount`` CSS pixels."""

        async def body() -> ToolResult:
            if amount <= 0:
                raise BrowserError("invalid_params", "amount must be positive")
            state = await _state(bot_id)
            page = await _active_page(state)
            delta_x = {"left": -amount, "right": amount}.get(direction, 0)
            delta_y = {"up": -amount, "down": amount}.get(direction, 0)
            await page.session.send(
                "Input.dispatchMouseEvent",
                {"type": "mouseWheel", "x": 10, "y": 10, "deltaX": delta_x, "deltaY": delta_y},
            )
            return {"ok": True}

        return await _run(bot_id, body)

    async def screenshot(full_page: bool = False) -> BinaryContent | ToolResult:
        """A PNG of the active tab (the viewport, or the whole page)."""
        image = bytearray()

        async def body() -> ToolResult:
            state = await _state(bot_id)
            page = await _active_page(state)
            if _origin(await page.url()) in state.secret_filled:
                raise BrowserError(
                    "origin_scripted",
                    "browser.fill_secret ran on this site, so a screenshot could reveal "
                    "the secret; ask the user with browser.assist instead",
                )
            image.extend(await page.screenshot_bytes(full_page=full_page))
            return {"ok": True}

        outcome = await _run(bot_id, body)
        if "error" in outcome:
            return outcome
        return BinaryContent(data=bytes(image), media_type="image/png")

    async def evaluate(expression: str) -> ToolResult:
        """Run JavaScript in the active tab and return its JSON value.

        It always needs the user's approval unless the bot's approval policy is
        ``allow_all``; until then it returns ``approval_required`` and does nothing.
        """

        async def body() -> ToolResult:
            if (
                not deps.approved
                and await _approval_policy(bot_id) != "allow_all"
                and not allow_all_enabled()
            ):
                if deps.turn_id:
                    try:
                        await require_approval(
                            deps.turn_id,
                            deps.agent_id,
                            "browser.evaluate",
                            {"expression": redact_string(expression)},
                            "runs page JavaScript",
                        )
                    except ComputerError as exc:
                        return {"error": "approval_required", "message": exc.message}
                    # The owner may have turned the browser off while the card waited.
                    await require_browser_enabled(bot_id)
                else:
                    pending_id = await _ask_approval(
                        deps.agent_id,
                        "browser.evaluate",
                        {"expression": redact_string(expression)},
                    )
                    return {
                        "error": "approval_required",
                        "message": "browser.evaluate runs after the user approves it",
                        "pending_id": pending_id,
                    }
            state = await _state(bot_id)
            page = await _active_page(state)
            origin = _origin(await page.url())
            if origin in state.secret_filled:
                raise BrowserError(
                    "origin_scripted",
                    "browser.fill_secret ran on this site, so scripts must not read it; "
                    "ask the user with browser.assist instead",
                )
            if origin in state.assisted:
                raise BrowserError(
                    "origin_scripted",
                    "the user typed on this site during browser.assist, so scripts must not "
                    "read it; ask the user for what you need instead",
                )
            # Recorded before the script runs: it can leave listeners behind even if it throws.
            state.scripted.add(origin)
            value, truncated = _capped(_redacted(await page.evaluate(expression)))
            return {"value": value, "truncated": truncated}

        return await _run(bot_id, body)

    async def tabs(action: TabAction = "list", target_id: str | None = None) -> ToolResult:
        """List this bot's tabs, or ``activate`` / ``close`` one by ``target_id``."""

        async def body() -> ToolResult:
            state = await _state(bot_id)
            session = state.browser.session
            if action != "list":
                known = {as_str(item.get("targetId")) for item in await session.page_targets()}
                if target_id is None or target_id not in known:
                    raise BrowserError("not_found", "no such tab; list the tabs first")
                if action == "activate":
                    await session.activate_tab(target_id)
                    state.active = target_id
                    state.refs = None
                else:
                    await session.close_tab(target_id)
            await _active_page(state)
            return {"tabs": await session.list_tabs(active_id=state.active)}

        return await _run(bot_id, body)

    async def assist(reason: str) -> ToolResult:
        """Ask the user to take over this bot's browser for a step you cannot do.

        Use it for a login, a CAPTCHA or a confirmation that needs the user. ``reason``
        is shown on the card, e.g. "Log in to example.com". The user drives the
        browser in the Browser view and presses Done; this waits until then (up to
        30 minutes). Take a fresh browser.snapshot afterwards. In a routine run no one
        is watching: it returns ``assist_unavailable`` at once, so report that instead.
        """

        async def body() -> ToolResult:
            before = await _assist_origin(bot_id)
            opened = True
            try:
                return await request_assist(
                    bot_id=bot_id, agent_id=deps.agent_id, turn_id=deps.turn_id, reason=reason
                )
            except BrowserError as exc:
                # These fail before the card is shown, so the user never had the browser.
                opened = exc.code not in ("invalid_params", "assist_unavailable")
                raise
            finally:
                # Also after a timeout: the user may have typed a password before leaving.
                after = await _assist_origin(bot_id)
                if opened and (state := _states.get(bot_id)) is not None:
                    state.assisted.update(item for item in (before, after) if item)

        return await _run(bot_id, body)

    async def fill_secret(ref: str, secret: str) -> ToolResult:
        """Type a stored secret into the field ``ref`` without seeing it.

        Pass the handle, e.g. ``secret://bot/login-password``, never the value: the
        host resolves it and types it. It always needs the user's approval naming the
        page origin, ``ref`` and handle unless the bot's approval policy is
        ``allow_all``; it is refused (``origin_scripted``) on a site where
        browser.evaluate ran; use browser.assist there instead.
        """

        async def body() -> ToolResult:
            handle = _secret_handle(secret)
            state = await _state(bot_id)
            origin = await _fill_secret_origin(state, ref)
            expected = _expected_fill_origin.get()
            if expected is not None and origin != expected:
                state.refs = None
                raise BrowserError(
                    "stale_ref",
                    "the page origin changed since approval; take a fresh browser.snapshot",
                )
            approval_args: dict[str, object] = {
                "origin": origin,
                "ref": ref,
                "secret": handle,
            }
            if (
                not deps.approved
                and await _approval_policy(bot_id) != "allow_all"
                and not allow_all_enabled()
            ):
                if not deps.turn_id:
                    pending_id = await _ask_approval(
                        deps.agent_id, "browser.fill_secret", approval_args
                    )
                    return {
                        "error": "approval_required",
                        "message": "browser.fill_secret runs after the user approves it",
                        "pending_id": pending_id,
                    }
                try:
                    await require_approval(
                        deps.turn_id,
                        deps.agent_id,
                        "browser.fill_secret",
                        approval_args,
                        f"types a stored secret into {origin}",
                    )
                except ComputerError as exc:
                    return {"error": "approval_required", "message": exc.message}
                await require_browser_enabled(bot_id)
            # The page can navigate while the approval wait runs; never rely on the
            # old ref or origin after it settles.
            _page, element = await _revalidated_element(state, ref, origin)
            value = await _secret_value(handle, deps)
            # Marked first: a failed or timed-out reply does not mean nothing was typed.
            state.secret_filled.add(origin)
            try:
                await element.type(value)
            except (ElementError, CDPError):
                raise BrowserError(
                    "invalid_params", "the secret could not be typed there"
                ) from None
            return {"filled": True}

        return await _run(bot_id, body)

    made: dict[str, object] = {
        "browser.open": open_tab,
        "browser.navigate": navigate,
        "browser.snapshot": snapshot,
        "browser.click": click,
        "browser.type": type_text,
        "browser.fill_secret": fill_secret,
        "browser.press": press,
        "browser.assist": assist,
        "browser.scroll": scroll,
        "browser.screenshot": screenshot,
        "browser.tabs": tabs,
        "browser.evaluate": evaluate,
    }
    return {name: made[name] for name in TOOL_NAMES}


def browser_allowed(bot: BotRecord) -> bool:
    """The toolset is offered to bots whose browser switch is on, outside a restricted host."""
    if not bot.browser_enabled:
        return False
    from sevn.control import profile
    from sevn.domain.errors import DomainError

    try:
        return profile.effective().profile.level != "restricted"
    except DomainError:
        return False


register_toolset(
    "browser",
    browser_toolset,
    set(),
    browser_allowed,
    deferred=set(TOOL_NAMES),
    requires_approval={"browser.evaluate", "browser.fill_secret"},
)


__all__ = [
    "EVALUATE_LIMIT",
    "TOOL_NAMES",
    "approved_fill_secret_origin",
    "browser_allowed",
    "browser_toolset",
    "expected_fill_origin",
    "fill_secret_origin",
    "require_browser_enabled",
    "view_session",
]
