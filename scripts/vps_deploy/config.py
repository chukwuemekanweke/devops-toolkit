"""Application-owned deployment configuration file (vps-deploy-config.schema.json v1).

The file is an alternative to the inline topology inputs of vps-deploy.yml so
that vps-deploy.yml and release-config-check.yml read one source of truth. It is
translated into the exact inline input strings and then validated by the same
parsers, so a setting behaves identically wherever it is declared. Identity
inputs (environment, stack-name) and transport (ssh-port) stay inline: GitHub
evaluates environment and concurrency before any step runs.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Any, NoReturn

from toolkit_common import WHITESPACE, dump_json, is_integer, is_record, is_version, parse_json_strict, to_text, utf8_length

from .contract import CONTROL_CHARACTERS, ReadConfig, fail, first_unknown, printable

DEPLOY_CONFIG_BYTES = 64 * 1024

_FIELDS = (
    "version", "composeFiles", "remoteDeploymentPath", "componentServiceMap", "migrationService", "migrationTimeoutSeconds",
    "healthServices", "healthChecks", "healthTimeoutSeconds", "rollbackOnHealthFailure",
)

# Inline vps-deploy inputs replaced by the file, with their workflow defaults.
FILE_OWNED_INPUTS: Mapping[str, str] = {
    "COMPOSE_FILES": "",
    "REMOTE_DEPLOYMENT_PATH": "",
    "COMPONENT_SERVICE_MAP": "{}",
    "MIGRATION_SERVICE": "",
    "MIGRATION_TIMEOUT_SECONDS": "600",
    "HEALTH_SERVICES": "",
    "HEALTH_CHECKS": "[]",
    "HEALTH_TIMEOUT_SECONDS": "300",
    "ROLLBACK_ON_HEALTH_FAILURE": "true",
}

_PATH_SEGMENT = re.compile(r"[A-Za-z0-9._-]{1,128}")


def _invalid(message: str) -> NoReturn:
    fail("validation", f"deployment configuration: {message}")


def validate_repository_file_path(value: Any, label: str) -> str:
    """A repository-relative path using '/', without '.'/'..' segments; dot directories such as `.github/` are allowed."""
    if not isinstance(value, str) or not 1 <= len(value) <= 256 or value.startswith("/") or "\\" in value or CONTROL_CHARACTERS.search(value):
        fail("validation", f"{label} '{printable(value)}' must be a repository-relative path using '/'")
    if any(not _PATH_SEGMENT.fullmatch(segment) or segment in (".", "..") for segment in value.split("/")):
        fail("validation", f"{label} '{printable(value)}' contains an unsafe path segment")
    return value


def validate_repository_json_path(value: Any, label: str) -> str:
    path = validate_repository_file_path(value, label)
    if not path.endswith(".json"):
        fail("validation", f"{label} '{printable(path)}' must use a .json extension")
    return path


def _lines(value: Any, label: str) -> str:
    if not isinstance(value, list):
        _invalid(f"{label} must be an array of strings")
    for index, item in enumerate(value):
        if not isinstance(item, str) or not item.strip(WHITESPACE) or CONTROL_CHARACTERS.search(item):
            _invalid(f"{label}[{index}] must be a non-empty single-line string")
    return "\n".join(value)


def deployment_settings_from_config(text: Any) -> dict[str, str]:
    """Translate a configuration document into vps-deploy inline input strings."""
    if not isinstance(text, str) or not text.strip(WHITESPACE):
        _invalid("file is empty")
    if utf8_length(text) > DEPLOY_CONFIG_BYTES:
        _invalid(f"file exceeds {DEPLOY_CONFIG_BYTES // 1024} KiB")
    try:
        value = parse_json_strict(text, "deployment configuration")
    except ValueError as error:
        _invalid(str(error))
    if not is_record(value):
        _invalid("root must be an object")
    unknown = first_unknown(value, _FIELDS)
    if unknown is not None:
        _invalid(f"unknown field '{printable(unknown)}'")
    if not is_version(value.get("version"), 1):
        _invalid("version must be 1")
    if not isinstance(value.get("composeFiles"), list) or not value["composeFiles"]:
        _invalid("composeFiles must list at least one Compose file")

    def typed(key: str, default: Any, expected: type, description: str) -> Any:
        item = value.get(key, default)
        if not isinstance(item, expected):
            _invalid(f"{key} must be {description}")
        return item

    def integer(key: str, default: str) -> str:
        if key not in value:
            return default
        if not is_integer(value[key]):
            _invalid(f"{key} must be an integer")
        return str(value[key])

    return {
        "COMPOSE_FILES": _lines(value["composeFiles"], "composeFiles"),
        "REMOTE_DEPLOYMENT_PATH": typed("remoteDeploymentPath", None, str, "a string"),
        "COMPONENT_SERVICE_MAP": dump_json(typed("componentServiceMap", {}, dict, "an object")),
        "MIGRATION_SERVICE": typed("migrationService", "", str, "a string"),
        "MIGRATION_TIMEOUT_SECONDS": integer("migrationTimeoutSeconds", FILE_OWNED_INPUTS["MIGRATION_TIMEOUT_SECONDS"]),
        "HEALTH_SERVICES": _lines(value.get("healthServices", []), "healthServices"),
        "HEALTH_CHECKS": dump_json(typed("healthChecks", [], list, "an array")),
        "HEALTH_TIMEOUT_SECONDS": integer("healthTimeoutSeconds", FILE_OWNED_INPUTS["HEALTH_TIMEOUT_SECONDS"]),
        "ROLLBACK_ON_HEALTH_FAILURE": to_text(typed("rollbackOnHealthFailure", True, bool, "a boolean")),
    }


def apply_deploy_config(env: Mapping[str, str], read_config: ReadConfig) -> Mapping[str, str]:
    """Return the effective input environment.

    Without DEPLOY_CONFIG_PATH the inline inputs are used unchanged. With it,
    every file-owned inline input must still hold its workflow default, so a
    setting can never be declared in two places.
    """
    path = env.get("DEPLOY_CONFIG_PATH", "").strip(WHITESPACE)
    if not path:
        return env
    validate_repository_json_path(path, "deploy-config-path")
    for name, default in FILE_OWNED_INPUTS.items():
        if env.get(name, default).strip(WHITESPACE) != default:
            input_name = name.lower().replace("_", "-")
            fail("validation", f"{input_name} cannot be combined with deploy-config-path; declare it in the deployment configuration file")
    return {**env, **deployment_settings_from_config(read_config(path))}
