"""Strict JSON parsing with the helper's stable error categories."""

from __future__ import annotations

from typing import Any

from toolkit_common import WHITESPACE, DuplicateKeyError, StrictJsonError, parse_json_strict, read_text, utf8_length

from .errors import ExitCode, RuntimeSecretsError, fail

_DEFAULT_LIMIT = 1024 * 1024


def parse_strict_json(text: str, label: str, max_bytes: int = _DEFAULT_LIMIT) -> Any:
    if utf8_length(text) > max_bytes:
        fail("validation", f"{label} exceeds the {max_bytes}-byte limit", ExitCode.VALIDATION)
    if text.strip(WHITESPACE) != text.strip(" \t\r\n"):  # a byte-order mark or Unicode space is not JSON whitespace
        fail("validation", f"{label} is not valid JSON", ExitCode.VALIDATION)
    try:
        return parse_json_strict(text, label, max_depth=64)
    except DuplicateKeyError as error:
        message = f"{label} has duplicate key '{error.key}'"
    except StrictJsonError as error:
        # Parser messages carry positions and reasons only, never document content.
        message = f"{label} is not valid JSON" if "malformed" in str(error) else str(error)
    # Raised outside the handlers so no parser exception holding the document is chained.
    raise RuntimeSecretsError("validation", message, ExitCode.VALIDATION)


def read_strict_json(path: str, label: str) -> Any:
    try:
        text = read_text(path)
    except OSError as error:
        raise RuntimeSecretsError("configuration", f"Cannot read {label}", ExitCode.CONFIG) from error
    return parse_strict_json(text, label)
