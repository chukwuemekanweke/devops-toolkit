"""Integration with the DEVOPS-007 host runtime-secret helper through its documented interface.

vps-deploy never contacts Doppler and never reads secret values; it triggers
lifecycle operations and reads sanitized generation ids.
"""

from __future__ import annotations

import json
import os
import re
import sys
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any, Protocol

from toolkit_common import is_record

from .contract import GENERATION, fail, matches
from .docker import CommandResult, RunCommand, run_command
from .registry import INSTANCE

_CATEGORIES = {2: "usage", 10: "configuration", 20: "authentication", 21: "provider", 30: "validation", 40: "filesystem", 41: "conflict"}
DEFAULT_HELPER = "/opt/runtime-secrets/scripts/runtime_secrets_cli.py"


@dataclass(frozen=True)
class OperationResult:
    ok: bool
    category: str = ""


@dataclass(frozen=True)
class SecretStatus:
    current: str | None = None
    previous: str | None = None
    pending: str | None = None
    generations: list[str] = field(default_factory=list)


class RuntimeSecrets(Protocol):
    def status(self, identifier: str) -> SecretStatus: ...
    def render(self, identifier: str) -> OperationResult: ...
    def activate(self, identifier: str) -> OperationResult: ...
    def discard(self, identifier: str) -> OperationResult: ...
    def restore(self, identifier: str) -> OperationResult: ...
    def prune(self, identifier: str, generations: Sequence[str]) -> OperationResult: ...


def _check_instance(identifier: str) -> None:
    if not matches(INSTANCE, identifier):
        fail("secrets", "invalid runtime-secret instance identifier")


def _parse_status(text: str) -> SecretStatus:
    try:
        value: Any = json.loads(text.strip().split("\n")[-1])
    except ValueError:
        fail("secrets", "runtime-secrets status produced unreadable output")
    if not is_record(value):
        fail("secrets", "runtime-secrets status produced unreadable output")

    def pointer(name: str) -> str | None:
        item = value.get(name)
        if item is None:
            return None
        if not matches(GENERATION, item):
            fail("secrets", f"runtime-secrets status returned an invalid {name} pointer")
        return str(item)

    generations = value.get("generations")
    listed = [item for item in generations if matches(GENERATION, item)] if isinstance(generations, list) else []
    return SecretStatus(pointer("current"), pointer("previous"), pointer("pending"), listed)


class _HelperRuntimeSecrets:
    """Status and prune through the documented CLI; subclasses choose the identity and lifecycle transport."""

    def __init__(self, run: RunCommand, instance_directory: str) -> None:
        self._run = run
        self._instance_directory = instance_directory

    def _command(self, identifier: str) -> list[str]:
        raise NotImplementedError

    def _operation(self, operation: str, identifier: str) -> OperationResult:
        raise NotImplementedError

    def _cli(self, identifier: str, args: Sequence[str]) -> CommandResult:
        _check_instance(identifier)
        command, *prefix = self._command(identifier)
        instance = os.path.join(self._instance_directory, f"{identifier}.json")
        return self._run(command, [*prefix, *args, "--instance", instance], timeout_seconds=120)

    def status(self, identifier: str) -> SecretStatus:
        result = self._cli(identifier, ["status"])
        if not result.ok:
            fail("secrets", f"runtime-secrets status failed for instance '{identifier}' ({_CATEGORIES.get(result.code, 'error')})")
        return _parse_status(result.stdout)

    def render(self, identifier: str) -> OperationResult:
        return self._operation("render", identifier)

    def activate(self, identifier: str) -> OperationResult:
        return self._operation("activate", identifier)

    def discard(self, identifier: str) -> OperationResult:
        return self._operation("discard", identifier)

    def restore(self, identifier: str) -> OperationResult:
        return self._operation("restore", identifier)

    def prune(self, identifier: str, generations: Sequence[str]) -> OperationResult:
        if not generations:
            return OperationResult(True)
        if not all(matches(GENERATION, item) for item in generations):
            fail("secrets", "invalid generation for prune")
        result = self._cli(identifier, ["prune", *(argument for item in generations for argument in ("--eligible", item))])
        return OperationResult(True) if result.ok else OperationResult(False, _CATEGORIES.get(result.code, "error"))


class SystemdRuntimeSecrets(_HelperRuntimeSecrets):
    """Production adapter.

    render/activate/discard/restore go through the hardened DEVOPS-007 systemd
    units (this runs as root from the constrained deploy helper); status/prune
    use the documented CLI as the instance's render identity.
    """

    def __init__(
        self, *, run: RunCommand = run_command, python: str = "/usr/bin/python3", helper: str = DEFAULT_HELPER,
        instance_directory: str = "/etc/runtime-secrets/instances",
    ) -> None:
        super().__init__(run, instance_directory)
        self._python = python
        self._helper = helper

    def _command(self, identifier: str) -> list[str]:
        return ["/usr/sbin/runuser", "-u", f"rsec-{identifier}", "--", self._python, "-I", self._helper]

    def _operation(self, operation: str, identifier: str) -> OperationResult:
        _check_instance(identifier)
        unit = f"runtime-secrets-{operation}@{identifier}.service"
        result = self._run("/usr/bin/systemctl", ["start", unit], timeout_seconds=600)
        if result.ok:
            return OperationResult(True)
        show = self._run("/usr/bin/systemctl", ["show", "--property=ExecMainStatus", "--value", unit], timeout_seconds=30)
        status = re.match(r"\s*([0-9]{1,3})", show.stdout)
        fallback = "timeout" if result.timed_out else "unit-failed"
        return OperationResult(False, _CATEGORIES.get(int(status.group(1)), fallback) if status else fallback)


class CliRuntimeSecrets(_HelperRuntimeSecrets):
    """Direct-CLI adapter for hosts or harnesses without the systemd units.

    It runs the same DEVOPS-007 helper code as the current user with an explicit
    credential directory. It is used by the privileged Linux integration harness.
    """

    def __init__(
        self, *, helper: str, credential_directory: str, run: RunCommand = run_command, python: str = sys.executable,
        instance_directory: str = "/etc/runtime-secrets/instances",
    ) -> None:
        super().__init__(run, instance_directory)
        self._python = python
        self._helper = helper
        self._credential_directory = credential_directory

    def _command(self, identifier: str) -> list[str]:
        return [self._python, "-I", self._helper]

    def _operation(self, operation: str, identifier: str) -> OperationResult:
        args = [operation]
        if operation == "render":
            args += ["--credential", os.path.join(self._credential_directory, f"{identifier}.token")]
        result = self._cli(identifier, args)
        return OperationResult(True) if result.ok else OperationResult(False, _CATEGORIES.get(result.code, "error"))
