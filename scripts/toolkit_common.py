"""Shared primitives for the toolkit helpers.

Standard library only: this module is installed on hosts next to both the
runtime-secrets and vps-deploy helpers. It keeps the wire format (compact UTF-8
JSON, millisecond UTC timestamps, lowercase booleans) identical wherever a value
is produced, because manifests are compared byte for byte.
"""

from __future__ import annotations

import json
import os
import re
import sys
from datetime import datetime, timezone
from typing import Any, TypeGuard

# Trimmed around input lines and JSON documents. str.strip() without arguments
# would also remove control characters (U+001C-U+001F, U+0085) that validators
# must see, and would keep a byte-order mark.
WHITESPACE = " \t\n\v\f\r\u00a0\u1680\u2028\u2029\u202f\u205f\u3000\ufeff" + "".join(map(chr, range(0x2000, 0x200B)))

_MAX_JSON_DEPTH = 128
_MAX_SAFE_INTEGER = 2**53 - 1


class StrictJsonError(ValueError):
    """The text is not acceptable JSON. The message is safe to report."""


class DuplicateKeyError(StrictJsonError):
    def __init__(self, label: str, key: str) -> None:
        super().__init__(f"{label} contains duplicate property '{key}'")
        self.key = key


def parse_json_strict(text: str, label: str = "JSON", *, max_depth: int = _MAX_JSON_DEPTH) -> Any:
    """Parse JSON, rejecting duplicate keys, NaN/Infinity, lone surrogates and deep nesting."""

    def unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        result: dict[str, Any] = {}
        for key, value in pairs:
            if key in result:
                raise DuplicateKeyError(label, key)
            result[key] = value
        return result

    def number(literal: str) -> int | float:
        value = float(literal)
        if value in (float("inf"), float("-inf")):
            raise StrictJsonError(f"{label} is malformed: number out of range")
        return int(value) if value.is_integer() and abs(value) <= _MAX_SAFE_INTEGER else value

    def constant(literal: str) -> Any:
        raise StrictJsonError(f"{label} is malformed: invalid value '{literal}'")

    try:
        value = json.loads(text.strip(WHITESPACE), object_pairs_hook=unique_object, parse_float=number, parse_constant=constant)
    except StrictJsonError:
        raise
    except json.JSONDecodeError as error:
        raise StrictJsonError(f"{label} is malformed near character {error.pos}: {error.msg}") from None
    except RecursionError:
        raise StrictJsonError(f"{label} is nested too deeply") from None
    except ValueError:
        raise StrictJsonError(f"{label} is malformed: invalid number") from None
    _check_tree(value, label, max_depth)
    return value


def _check_tree(root: Any, label: str, max_depth: int) -> None:
    pending: list[tuple[Any, int]] = [(root, 0)]
    while pending:
        node, depth = pending.pop()
        if depth > max_depth:
            raise StrictJsonError(f"{label} is nested too deeply")
        if isinstance(node, dict):
            pending.extend((key, depth + 1) for key in node)
            pending.extend((item, depth + 1) for item in node.values())
        elif isinstance(node, list):
            pending.extend((item, depth + 1) for item in node)
        elif isinstance(node, str) and any("\ud800" <= char <= "\udfff" for char in node):
            raise StrictJsonError(f"{label} is malformed: invalid string")


def dump_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


def stable_json(value: Any) -> str:
    """Canonical form: compact, UTF-8, keys sorted at every level."""
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False, sort_keys=True)


def is_record(value: Any) -> TypeGuard[dict[str, Any]]:
    return isinstance(value, dict)


def is_integer(value: Any) -> bool:
    """bool is an int subclass in Python; JSON true must never pass as 1."""
    return isinstance(value, int) and not isinstance(value, bool)


def is_version(value: Any, expected: int) -> bool:
    return is_integer(value) and value == expected


def to_text(value: Any) -> str:
    """Render a scalar the way it appears in JSON and workflow outputs."""
    if value is None:
        return ""
    if isinstance(value, bool):
        return "true" if value else "false"
    return str(value)


def split_lines(value: Any) -> list[str]:
    lines = (line.strip(WHITESPACE) for line in to_text(value).replace("\r\n", "\n").split("\n"))
    return [line for line in lines if line]


def utf8_length(text: str) -> int:
    return len(text.encode("utf-8", "surrogatepass"))


def has_duplicates(values: list[Any]) -> bool:
    return len(set(values)) != len(values)


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def iso_timestamp(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def compact_timestamp(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def parse_timestamp(text: str) -> datetime:
    """Parse an ISO 8601 timestamp; raises ValueError when it is not a real date."""
    moment = datetime.fromisoformat(text)
    return moment if moment.tzinfo else moment.replace(tzinfo=timezone.utc)


# --- files: always bytes underneath, so newlines are never translated ---------


def read_text(path: str | os.PathLike[str]) -> str:
    with open(path, "rb") as handle:
        return handle.read().decode("utf-8", "replace")


def write_text(path: str | os.PathLike[str], text: str, *, append: bool = False, exclusive: bool = False, mode: int = 0o666) -> None:
    flags = os.O_WRONLY | os.O_CREAT | getattr(os, "O_BINARY", 0)
    flags |= os.O_EXCL if exclusive else (os.O_APPEND if append else os.O_TRUNC)
    with os.fdopen(os.open(path, flags, mode), "wb") as handle:
        handle.write(text.encode("utf-8"))


# --- paths --------------------------------------------------------------------


def is_absolute_path(value: str) -> bool:
    """True for POSIX, Windows drive, and native absolute paths on every platform."""
    return value.startswith("/") or re.match(r"[A-Za-z]:", value) is not None or os.path.isabs(value)


def is_within(root: str, candidate: str) -> bool:
    try:
        return os.path.commonpath([root, candidate]) == os.path.commonpath([root])
    except ValueError:  # different Windows drives
        return False


def posix_relative(root: str, path: str) -> str:
    return os.path.relpath(path, root).replace(os.sep, "/")


def configure_stdio() -> None:
    """Never let an unencodable character in a diagnostic abort a helper."""
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is not None:
            reconfigure(errors="backslashreplace", line_buffering=True)
