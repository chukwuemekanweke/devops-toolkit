#!/usr/bin/env python3
"""Validate the repository's YAML, schemas, workflow contracts, and security policy.

Usage: python scripts/validate_repository.py [path inside the repository]
Requires the development dependencies in requirements/dev.txt.
"""

from __future__ import annotations

import os
import sys

_SCRIPTS = os.path.dirname(os.path.realpath(__file__))
sys.path[:0] = [_SCRIPTS, os.path.join(os.path.dirname(_SCRIPTS), "src")]

from validation.repository_validator import RepositoryValidator, find_repository_root  # noqa: E402


def main(argv: list[str]) -> int:
    try:
        errors = RepositoryValidator().validate(find_repository_root(argv[0] if argv else os.getcwd()))
    except Exception as error:  # noqa: BLE001
        print(f"Repository validation failed: {error}", file=sys.stderr)
        return 1
    if errors:
        print("Repository validation failed:", *(f"- {error}" for error in errors), sep="\n", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
