from __future__ import annotations

import os
import re
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[2]
SCRIPTS = ROOT / "scripts"

_SECRET_REFERENCE = re.compile(r"\bsecrets\s*(?:\.|\[)")


def contains(actual: Any, expected: Any) -> bool:
    """Whether `actual` holds everything in `expected`; nested dictionaries match partially, everything else exactly."""
    if isinstance(expected, dict) and isinstance(actual, dict):
        return all(key in actual and contains(actual[key], value) for key, value in expected.items())
    return type(actual) is type(expected) and bool(actual == expected)


def strings(node: Any, location: str = "$") -> Iterator[tuple[str, str]]:
    """Every string in a parsed YAML node (keys and values, any depth) with its location."""
    if isinstance(node, str):
        yield location, node
    elif isinstance(node, list):
        for index, item in enumerate(node):
            yield from strings(item, f"{location}[{index}]")
    elif isinstance(node, dict):
        for key, value in node.items():
            yield f"{location}.{key}#key", key
            yield from strings(value, f"{location}.{key}")


def secret_references(node: Any) -> list[str]:
    return [location for location, value in strings(node) if _SECRET_REFERENCE.search(value)]


def write_file(root: str | os.PathLike[str], relative: str, content: str = "") -> Path:
    path = Path(root, *relative.split("/"))
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content.encode())
    return path


def symlink_or_skip(target: Path, link: Path) -> None:
    """Unprivileged Windows users cannot create symbolic links; Linux must always run these checks."""
    link.parent.mkdir(parents=True, exist_ok=True)
    try:
        link.symlink_to(target, target_is_directory=target.is_dir())
    except OSError:
        if os.name != "nt":
            raise
        pytest.skip("symbolic links need elevated privileges on Windows")


def helper_environment(**values: str) -> dict[str, str]:
    """A minimal process environment; Windows cannot start Python without SYSTEMROOT."""
    inherited = {name: os.environ[name] for name in ("PATH", "SYSTEMROOT", "TEMP", "TMP") if name in os.environ}
    return {**inherited, **values}
