"""Compares each reusable workflow's interface with docs/workflow-contracts.md."""

from __future__ import annotations

import os
import re
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any

from toolkit_common import dump_json, is_record, to_text

from .validation_error import ValidationError

_PERMISSION = re.compile(r"`([a-z-]+): (read|write)`")
_MINIMUM_PERMISSION = re.compile(r"minimum:\s*`([a-z-]+): (read|write)`", re.IGNORECASE)


@dataclass(frozen=True)
class ContractInput:
    name: str
    type: str
    required: bool
    default_value: str


@dataclass(frozen=True)
class WorkflowContract:
    inputs: dict[str, ContractInput]
    secrets: dict[str, bool]
    outputs: set[str]
    documented_permissions: set[str]
    minimum_permissions: set[str]


class WorkflowContractValidator:
    def validate(self, workflow_path: str, workflow: dict[str, Any], contract_document: str) -> None:
        call = _mapping(_mapping(workflow.get("on")).get("workflow_call"))
        if not call:
            return
        file_name = os.path.basename(workflow_path)
        contract = self.parse_contract(contract_document, file_name)
        _validate_inputs(file_name, _mapping(call.get("inputs")), contract)
        _validate_secrets(file_name, _mapping(call.get("secrets")), contract)
        _ensure_same_names(file_name, "outputs", contract.outputs, _mapping(call.get("outputs")))
        _validate_permissions(file_name, workflow, contract)

    def parse_contract(self, document: str, file_name: str) -> WorkflowContract:
        lines = document.replace("\r\n", "\n").split("\n")
        section = _section(lines, f"## `{file_name}`", "## `")
        if section is None:
            raise ValidationError(f"{file_name}: no authoritative section in docs/workflow-contracts.md")
        inputs = [
            ContractInput(_cell(row, 0, "input name"), _cell(row, 1, "input type"), _is_required(_cell(row, 2, "input required flag")),
                          row[3] if len(row) > 3 else "")
            for row in _table(section, "Inputs")
        ]
        permissions = "\n".join(_subsection(section, "Permissions"))
        return WorkflowContract(
            inputs={item.name: item for item in inputs},
            secrets={
                _cell(row, 0, "secret name"): _is_required(_cell(row, 1, "secret required flag")) for row in _table(section, "Secrets")
            },
            outputs={_cell(row, 0, "output name") for row in _table(section, "Outputs")},
            documented_permissions={":".join(match) for match in _PERMISSION.findall(permissions)},
            minimum_permissions={":".join(match) for match in _MINIMUM_PERMISSION.findall(permissions)},
        )


def _validate_inputs(file_name: str, actual: dict[str, Any], contract: WorkflowContract) -> None:
    _ensure_same_names(file_name, "inputs", contract.inputs, actual)
    for name, expected in contract.inputs.items():
        definition = actual[name]
        if not is_record(definition):
            raise ValidationError(f"{file_name}: input '{name}' must be a mapping")
        if definition.get("type") != expected.type or bool(definition.get("required", False)) != expected.required:
            raise ValidationError(f"{file_name}: input '{name}' type/required metadata differs from docs")
        if expected.required or not _is_literal_default(expected.default_value):
            continue
        if _render_default(definition.get("default")) != expected.default_value.removeprefix('"').removesuffix('"'):
            raise ValidationError(f"{file_name}: input '{name}' default differs from docs")


def _validate_secrets(file_name: str, actual: dict[str, Any], contract: WorkflowContract) -> None:
    _ensure_same_names(file_name, "secrets", contract.secrets, actual)
    for name, required in contract.secrets.items():
        definition = actual[name]
        if not is_record(definition):
            raise ValidationError(f"{file_name}: secret '{name}' must be a mapping")
        if bool(definition.get("required", False)) != required:
            raise ValidationError(f"{file_name}: secret '{name}' required flag differs from docs")


def _validate_permissions(file_name: str, workflow: dict[str, Any], contract: WorkflowContract) -> None:
    scopes = [workflow.get("permissions")]
    scopes += [job.get("permissions") for job in _mapping(workflow.get("jobs")).values() if is_record(job)]
    actual = {f"{scope}:{level}" for permissions in scopes for scope, level in _mapping(permissions).items() if isinstance(level, str)}
    if not actual <= contract.documented_permissions:
        raise ValidationError(f"{file_name}: declared permissions differ from the documented contract")
    if not contract.minimum_permissions <= actual:
        raise ValidationError(f"{file_name}: documented minimum permissions are not declared")


def _mapping(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _section(lines: list[str], heading: str, next_prefix: str) -> list[str] | None:
    start = next((index for index, line in enumerate(lines) if line.strip() == heading), None)
    if start is None:
        return None
    body = lines[start + 1:]
    end = next((index for index, line in enumerate(body) if line.startswith(next_prefix)), len(body))
    return body[:end]


def _subsection(section: list[str], heading: str) -> list[str]:
    body = _section(section, f"### {heading}", "### ")
    if body is None:
        raise ValidationError(f"missing {heading} section in documented workflow contract")
    return body


def _table(section: list[str], heading: str) -> list[list[str]]:
    rows = [[_clean_cell(cell) for cell in line[1:-1].split("|")] for line in _subsection(section, heading) if line.startswith("|")]
    return [row for row in rows if row[0] not in ("Name", "---")]


def _clean_cell(value: str) -> str:
    cleaned = value.strip()
    return cleaned[1:-1] if len(cleaned) > 1 and cleaned.startswith("`") and cleaned.endswith("`") else cleaned


def _cell(row: list[str], index: int, label: str) -> str:
    if index >= len(row):
        raise ValidationError(f"documented contract row is missing {label}")
    return row[index]


def _is_required(value: str) -> bool:
    return value.lower() == "yes"


def _is_literal_default(value: str) -> bool:
    return value != "—" and not value.lower().startswith("current ")


def _render_default(value: Any) -> str:
    return dump_json(value) if isinstance(value, (dict, list)) else to_text(value)


def _ensure_same_names(file_name: str, label: str, documented: Iterable[str], actual: Iterable[str]) -> None:
    if set(documented) != set(actual):
        raise ValidationError(f"{file_name}: workflow_call {label} differ from the documented contract")
