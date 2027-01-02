"""Failures in the agent-generated surface lifecycle."""

from sevn.contracts.errors import ErrorCode


class SurfaceError(Exception):
    code: ErrorCode

    def __init__(self, code: ErrorCode, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
