"""Thread-safe map from secret values to redaction names."""

from __future__ import annotations

import threading
from collections.abc import Generator
from contextlib import contextmanager
from contextvars import ContextVar

_lock = threading.Lock()
_by_value: dict[str, str] = {}
_scoped: ContextVar[tuple[tuple[str, str], ...]] = ContextVar("scoped_secrets", default=())


def register(name: str, value: str) -> None:
    if not value:
        return
    with _lock:
        _by_value[value] = name


@contextmanager
def scoped_secret(name: str, value: str) -> Generator[None]:
    """Redact a just-received value for the duration of this request."""
    token = _scoped.set((*_scoped.get(), (value, name)) if value else _scoped.get())
    try:
        yield
    finally:
        _scoped.reset(token)


def registered_secrets() -> tuple[tuple[str, str], ...]:
    """Return ``(value, name)`` pairs, longest value first."""
    with _lock:
        pairs = tuple(_by_value.items())
    return tuple(sorted((*pairs, *_scoped.get()), key=lambda item: len(item[0]), reverse=True))
