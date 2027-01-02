"""Eval harness errors."""

from __future__ import annotations

from typing import Literal

type DatasetErrorCode = Literal["invalid_dataset", "secret_in_dataset"]


class EvalsError(Exception):
    """The eval suite could not run."""

    def __init__(self, message: str) -> None:
        self.message = message
        super().__init__(message)


class DatasetError(EvalsError):
    """An agent dataset was refused at load (plan 0095 D1).

    The message names the file. It never carries a dataset value, so a refused
    secret is not repeated.
    """

    def __init__(self, code: DatasetErrorCode, message: str) -> None:
        self.code: DatasetErrorCode = code
        super().__init__(message)
