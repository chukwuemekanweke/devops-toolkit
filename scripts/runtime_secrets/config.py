"""Instance configuration, key manifest and provider payload validation."""

from __future__ import annotations

import os
import re
import stat
import sys
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from types import MappingProxyType
from typing import Any

from toolkit_common import is_integer, is_record, is_version, is_within, utf8_length

from .errors import ExitCode, RuntimeSecretsError, fail
from .strict_json import read_strict_json

_IDENTITY = re.compile(r"[a-z][a-z0-9-]{0,62}")
SECRET_NAME = re.compile(r"(?![0-9])[A-Z0-9_]{1,200}")
_INSTANCE_FIELDS = (
    "version", "application", "environment", "service", "expectedDopplerProject",
    "expectedDopplerConfig", "outputDirectory", "serviceGroupId", "keyManifestPath",
    "maxPayloadBytes", "maxSecretBytes", "providerTimeoutSeconds", "providerRetries",
    "dopplerExecutable", "dopplerCliVersion",
)
_APPROVED_METADATA = ("DOPPLER_PROJECT", "DOPPLER_CONFIG", "DOPPLER_ENVIRONMENT")
_DOPPLER_EXECUTABLE = "/usr/local/bin/doppler"
_DOPPLER_VERSION = "3.77.0"

Instance = Mapping[str, Any]


@dataclass(frozen=True)
class SecretRule:
    name: str
    required: bool
    allow_empty: bool
    max_bytes: int | None = None


def load_contracts(
    instance_path: str, *, generation_root: str = "/run/runtime-secrets", manifest_root: str = "/etc/runtime-secrets/manifests",
) -> tuple[Instance, list[SecretRule]]:
    _assert_trusted_file(instance_path, "instance configuration")
    document = read_strict_json(instance_path, "instance configuration")
    instance = validate_instance(document, generation_root=generation_root, manifest_root=manifest_root)
    _assert_trusted_file(instance["keyManifestPath"], "key manifest")
    return instance, validate_manifest(read_strict_json(instance["keyManifestPath"], "key manifest"))


def validate_instance(
    value: Any, *, generation_root: str = "/run/runtime-secrets", manifest_root: str = "/etc/runtime-secrets/manifests",
) -> Instance:
    label = "instance configuration"
    document = _require_object(value, label)
    _reject_unknown(document, _INSTANCE_FIELDS, label)
    _require_version(document, label)
    for name in ("application", "environment", "service"):
        if not isinstance(document.get(name), str) or not _IDENTITY.fullmatch(document[name]):
            fail("configuration", f"{name} must match {_IDENTITY.pattern}", ExitCode.CONFIG)
    for name in ("expectedDopplerProject", "expectedDopplerConfig", "outputDirectory", "keyManifestPath"):
        if not isinstance(document.get(name), str) or not document[name] or "\0" in document[name]:
            fail("configuration", f"{name} must be a non-empty string", ExitCode.CONFIG)
    output_directory, manifest_path = document["outputDirectory"], document["keyManifestPath"]
    if not os.path.isabs(output_directory) or not os.path.isabs(manifest_path):
        fail("configuration", "outputDirectory and keyManifestPath must be absolute", ExitCode.CONFIG)
    if not _is_contained(manifest_root, manifest_path):
        fail("configuration", f"keyManifestPath must be contained by {os.path.abspath(manifest_root)}", ExitCode.CONFIG)
    expected_output = os.path.abspath(os.path.join(generation_root, document["application"], document["environment"], document["service"]))
    if os.path.abspath(output_directory) != expected_output:
        fail("configuration", f"outputDirectory must be {expected_output}", ExitCode.CONFIG)
    executable = document.get("dopplerExecutable", _DOPPLER_EXECUTABLE)
    version = document.get("dopplerCliVersion", _DOPPLER_VERSION)
    if executable != _DOPPLER_EXECUTABLE or version != _DOPPLER_VERSION:
        fail("configuration", f"Doppler executable and CLI version must match the pinned {_DOPPLER_VERSION} installation", ExitCode.CONFIG)

    def integer(name: str, minimum: int, maximum: int, default: int | None = None) -> int:
        return _bounded_integer(document.get(name, default), name, minimum, maximum)

    return MappingProxyType({
        **document,
        "outputDirectory": expected_output,
        "serviceGroupId": integer("serviceGroupId", 1, 2147483647),
        "maxPayloadBytes": integer("maxPayloadBytes", 1024, 16 * 1024 * 1024, 1024 * 1024),
        "maxSecretBytes": integer("maxSecretBytes", 1, 1024 * 1024, 64 * 1024),
        "providerTimeoutSeconds": integer("providerTimeoutSeconds", 1, 300, 30),
        "providerRetries": integer("providerRetries", 0, 5, 2),
        "dopplerExecutable": executable,
        "dopplerCliVersion": version,
    })


def validate_manifest(value: Any) -> list[SecretRule]:
    document = _require_object(value, "key manifest")
    _reject_unknown(document, ("version", "secrets"), "key manifest")
    _require_version(document, "key manifest")
    entries = document.get("secrets")
    if not isinstance(entries, list) or not entries:
        fail("configuration", "key manifest secrets must be a non-empty array", ExitCode.CONFIG)
    names: set[str] = set()
    rules: list[SecretRule] = []
    for index, entry in enumerate(entries):
        item = _require_object(entry, f"secrets[{index}]")
        _reject_unknown(item, ("name", "required", "allowEmpty", "maxBytes"), f"secrets[{index}]")
        name = item.get("name")
        if not isinstance(name, str) or not SECRET_NAME.fullmatch(name) or name.startswith("DOPPLER_"):
            fail("configuration", f"secrets[{index}].name is not a safe Doppler Classic name", ExitCode.CONFIG)
        if name in names:
            fail("configuration", f"duplicate manifest key '{name}'", ExitCode.CONFIG)
        names.add(name)
        if not isinstance(item.get("required"), bool) or not isinstance(item.get("allowEmpty"), bool):
            fail("configuration", f"{name}: required and allowEmpty must be booleans", ExitCode.CONFIG)
        max_bytes = _bounded_integer(item["maxBytes"], f"{name}.maxBytes", 1, 1024 * 1024) if "maxBytes" in item else None
        rules.append(SecretRule(name, item["required"], item["allowEmpty"], max_bytes))
    return rules


def validate_payload(value: Any, instance: Instance, rules: Iterable[SecretRule]) -> dict[str, str]:
    """Return the approved secrets. Error messages name keys, never values."""
    payload = _require_object(value, "Doppler payload", ExitCode.VALIDATION)
    for key, item in payload.items():
        if not isinstance(item, str):
            fail("validation", f"Doppler payload key '{key}' is not a string", ExitCode.VALIDATION)
    if payload.get("DOPPLER_PROJECT") != instance["expectedDopplerProject"]:
        fail("scope", "Doppler project does not match the instance configuration", ExitCode.VALIDATION)
    if payload.get("DOPPLER_CONFIG") != instance["expectedDopplerConfig"]:
        fail("scope", "Doppler config does not match the instance configuration", ExitCode.VALIDATION)
    for key in payload:
        if key.startswith("DOPPLER_") and key not in _APPROVED_METADATA:
            fail("validation", f"Unexpected reserved Doppler metadata key '{key}'", ExitCode.VALIDATION)
    allowed = {rule.name: rule for rule in rules}
    result: dict[str, str] = {}
    for key, secret in payload.items():
        if key in _APPROVED_METADATA:
            continue
        rule = allowed.get(key)
        if rule is None:
            fail("validation", f"Doppler payload contains unapproved key '{key}'", ExitCode.VALIDATION)
        size = utf8_length(secret)
        if size == 0 and not rule.allow_empty:
            fail("validation", f"Secret '{key}' may not be empty", ExitCode.VALIDATION)
        if size > (instance["maxSecretBytes"] if rule.max_bytes is None else rule.max_bytes):
            fail("validation", f"Secret '{key}' exceeds its byte limit", ExitCode.VALIDATION)
        result[key] = secret
    for rule in allowed.values():
        if rule.required and rule.name not in result:
            fail("validation", f"Required secret '{rule.name}' is missing", ExitCode.VALIDATION)
    return result


def _require_object(value: Any, label: str, exit_code: ExitCode = ExitCode.CONFIG) -> dict[str, Any]:
    if not is_record(value):
        fail("configuration", f"{label} must be an object", exit_code)
    return dict(value)


def _reject_unknown(document: Mapping[str, Any], allowed: Iterable[str], label: str) -> None:
    unknown = [key for key in document if key not in allowed]
    if unknown:
        fail("configuration", f"{label} has unknown field(s): {', '.join(unknown)}", ExitCode.CONFIG)


def _require_version(document: Mapping[str, Any], label: str) -> None:
    if not is_version(document.get("version"), 1):
        fail("configuration", f"{label} version must be 1", ExitCode.CONFIG)


def _bounded_integer(value: Any, label: str, minimum: int, maximum: int) -> int:
    if not is_integer(value) or not minimum <= value <= maximum:
        fail("configuration", f"{label} must be an integer from {minimum} to {maximum}", ExitCode.CONFIG)
    return int(value)


def _is_contained(root: str, child: str) -> bool:
    absolute_root, absolute_child = os.path.abspath(root), os.path.abspath(child)
    return absolute_root != absolute_child and is_within(absolute_root, absolute_child)


def _assert_trusted_file(path: str, label: str) -> None:
    try:
        info = os.lstat(path)
    except OSError as error:
        raise RuntimeSecretsError("configuration", f"Cannot inspect {label}", ExitCode.CONFIG) from error
    if not stat.S_ISREG(info.st_mode):
        fail("configuration", f"{label} must be a regular non-symlink file", ExitCode.CONFIG)
    if sys.platform != "win32" and (info.st_uid != 0 or info.st_mode & 0o022):
        fail("configuration", f"{label} must be root-owned and not group/world writable", ExitCode.CONFIG)
