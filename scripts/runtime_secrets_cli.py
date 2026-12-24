#!/usr/bin/env python3
"""Host CLI for DEVOPS-007 runtime-secret generations. Standard library only."""

from __future__ import annotations

import os
import sys
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any, NoReturn

sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))

from runtime_secrets.config import load_contracts, validate_payload  # noqa: E402
from runtime_secrets.errors import ExitCode, RuntimeSecretsError, fail  # noqa: E402
from runtime_secrets.provider import retrieve_doppler  # noqa: E402
from runtime_secrets.store import GenerationStore  # noqa: E402
from toolkit_common import dump_json  # noqa: E402

_COMMANDS = ("render", "activate", "discard", "restore", "prune", "status")


@dataclass
class Arguments:
    command: str
    instance_path: str = ""
    credential_path: str | None = None
    generation_root: str = "/run/runtime-secrets"
    eligible: list[str] = field(default_factory=list)


def _usage() -> NoReturn:
    fail(
        "usage",
        "Usage: runtime_secrets_cli.py <render|activate|discard|restore|prune|status> --instance <absolute-path> [--credential <path>] "
        "[--eligible <generation>]",
        ExitCode.USAGE,
    )


def parse_arguments(argv: list[str]) -> Arguments:
    if not argv or argv[0] not in _COMMANDS or len(argv) % 2 == 0:
        _usage()
    arguments = Arguments(argv[0])
    credentials = os.environ.get("CREDENTIALS_DIRECTORY")
    if credentials:
        arguments.credential_path = os.path.abspath(os.path.join(credentials, "doppler-token"))
    for option, value in zip(argv[1::2], argv[2::2], strict=True):
        if option == "--instance":
            arguments.instance_path = os.path.abspath(value)
        elif option == "--credential":
            arguments.credential_path = os.path.abspath(value)
        elif option == "--generation-root":
            arguments.generation_root = os.path.abspath(value)
        elif option == "--eligible":
            arguments.eligible.append(value)
        else:
            _usage()
    if not arguments.instance_path:
        _usage()
    if arguments.command == "render" and not arguments.credential_path:
        fail("authentication", "No systemd credential is configured", ExitCode.AUTH)
    if arguments.command != "prune" and arguments.eligible:
        _usage()
    if arguments.command == "prune" and not arguments.eligible:
        fail("usage", "prune requires at least one --eligible generation", ExitCode.USAGE)
    return arguments


def run(argv: list[str]) -> dict[str, Any]:
    arguments = parse_arguments(argv)
    instance, rules = load_contracts(arguments.instance_path, generation_root=arguments.generation_root)
    store = GenerationStore(instance)
    if arguments.command == "render":
        return store.render(validate_payload(retrieve_doppler(instance, arguments.credential_path), instance, rules))
    if arguments.command == "prune":
        return store.prune(arguments.eligible)
    operations: dict[str, Callable[[], dict[str, Any]]] = {
        "activate": store.activate, "discard": store.discard, "restore": store.restore, "status": store.status,
    }
    return operations[arguments.command]()


def main(argv: list[str]) -> int:
    try:
        print(dump_json({"ok": True, **run(argv)}))
        return ExitCode.OK
    except RuntimeSecretsError as error:
        category, message, code = error.category, str(error), error.exit_code
    except Exception:  # noqa: BLE001 - never print a traceback that could quote a value
        category, message, code = "internal", "Runtime secrets operation failed", ExitCode.FILESYSTEM
    print(dump_json({"ok": False, "category": category, "message": message}), file=sys.stderr)
    return code


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
