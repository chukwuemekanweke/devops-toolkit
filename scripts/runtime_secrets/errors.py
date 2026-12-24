"""Stable exit codes and the reportable error type of the runtime-secrets helper."""

from __future__ import annotations

from enum import IntEnum
from typing import NoReturn


class ExitCode(IntEnum):
    OK = 0
    USAGE = 2
    CONFIG = 10
    AUTH = 20
    PROVIDER = 21
    VALIDATION = 30
    FILESYSTEM = 40
    CONFLICT = 41


class RuntimeSecretsError(Exception):
    """An expected failure. The message never contains a secret value."""

    def __init__(self, category: str, message: str, exit_code: ExitCode) -> None:
        super().__init__(message)
        self.category = category
        self.exit_code = exit_code


def fail(category: str, message: str, exit_code: ExitCode) -> NoReturn:
    raise RuntimeSecretsError(category, message, exit_code)
