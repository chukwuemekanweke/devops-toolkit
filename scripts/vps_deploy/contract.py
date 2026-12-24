"""Shared deployment-request and release-manifest validation for vps-deploy.

Used by the GitHub Actions runner helper and re-applied by the host helper: the
host never trusts validation performed on the runner.
"""

from __future__ import annotations

import hashlib
import ipaddress
import re
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from typing import Any, NoReturn
from urllib.parse import quote

from toolkit_common import (
    WHITESPACE, dump_json, has_duplicates, is_integer, is_record, is_version, parse_json_strict, parse_timestamp, split_lines, stable_json,
    to_text, utf8_length,
)

MANIFEST_BYTES = 256 * 1024
COMPOSE_FILE_BYTES = 256 * 1024
MAX_COMPOSE_FILES = 10
ENVELOPE_BYTES = 4 * 1024 * 1024
MAX_HEALTH_CHECKS = 20
MAX_HEALTH_SERVICES = 100
MIGRATION_TIMEOUT = (1, 7200)
HEALTH_TIMEOUT = (10, 3600)

# Always applied with fullmatch(): unlike `$`, it does not accept a trailing newline.
STACK_NAME = re.compile(r"[a-z0-9][a-z0-9_-]{0,62}")
ENVIRONMENT = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")
SERVICE = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,62}")
COMPONENT = re.compile(r"[a-z0-9][a-z0-9._-]{0,127}")
DEPLOYMENT_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}")
REMOTE_PATH = re.compile(r"(?:/[A-Za-z0-9][A-Za-z0-9._-]{0,63}){2,16}")
COMPOSE_SEGMENT = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}")
SOURCE_REPOSITORY = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+")
COMMIT = re.compile(r"[0-9a-fA-F]{40}")
DIGEST = re.compile(r"sha256:[0-9a-f]{64}")
DOCKER_HUB_REPOSITORY = re.compile(
    r"docker\.io/[a-z0-9]+(?:[._-][a-z0-9]+)*/[a-z0-9]+(?:[._-][a-z0-9]+)*(?:/[a-z0-9]+(?:[._-][a-z0-9]+)*)*"
)
ARTIFACT_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,199}")
CHECK_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9 ._-]{0,63}")
DATE_TIME = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]{1,9})?(?:Z|[+-][0-9]{2}:[0-9]{2})")
GENERATION = re.compile(r"gen-[0-9]{8}T[0-9]{6}Z-[a-f0-9]{8}")
CONTROL_CHARACTERS = re.compile(r"[\x00-\x1f\x7f]")

_ACTOR = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]{0,38}(?:\[bot\])?")
_EVENT_NAME = re.compile(r"[a-z_]{1,64}")


class DeployError(Exception):
    """An expected failure whose category and message are safe to report."""

    def __init__(self, category: str, message: str) -> None:
        super().__init__(message)
        self.category = category
        self.message = message


def fail(category: str, message: str) -> NoReturn:
    raise DeployError(category, message)


def _invalid(message: str) -> NoReturn:
    raise DeployError("validation", message)


def matches(pattern: re.Pattern[str], value: Any) -> bool:
    return isinstance(value, str) and pattern.fullmatch(value) is not None


def printable(value: Any) -> str:
    """Render an untrusted value safely inside an error message."""
    text = value if isinstance(value, str) else dump_json(value)
    return CONTROL_CHARACTERS.sub("?", text)[:80]


def sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def first_unknown(value: Iterable[str], allowed: Iterable[str]) -> str | None:
    permitted = set(allowed)
    return next((key for key in value if key not in permitted), None)


def validate_deployment_id(value: Any) -> str:
    if not matches(DEPLOYMENT_ID, value):
        _invalid("deployment-id has an invalid format")
    return str(value)


def validate_stack_name(value: Any) -> str:
    if not matches(STACK_NAME, value):
        _invalid("stack-name must be a lowercase Compose project name of 1-63 characters ([a-z0-9][a-z0-9_-]*)")
    return str(value)


def validate_environment(value: Any) -> str:
    if not matches(ENVIRONMENT, value):
        _invalid("environment must be 1-64 characters from [A-Za-z0-9._-] starting with a letter or digit")
    return str(value)


def validate_service_name(value: Any, label: str = "service") -> str:
    if not matches(SERVICE, value):
        _invalid(f"{label} '{printable(value)}' is not a valid Compose service name")
    return str(value)


def validate_remote_deployment_path(value: Any) -> str:
    if not matches(REMOTE_PATH, value):
        _invalid(
            "remote-deployment-path must be an absolute normalized path with at least two segments of [A-Za-z0-9._-] and no '.' or '..' segments"
        )
    return str(value)


def parse_boolean_input(value: Any, label: str) -> bool:
    if value is True or value == "true":
        return True
    if value is False or value == "false":
        return False
    _invalid(f"{label} must be true or false")


def parse_integer_input(value: Any, label: str, bounds: tuple[int, int]) -> int:
    minimum, maximum = bounds
    text = to_text(value).strip(WHITESPACE)
    if not re.fullmatch(r"[0-9]{1,15}", text) or not minimum <= int(text) <= maximum:
        _invalid(f"{label} must be an integer from {minimum} to {maximum}")
    return int(text)


def validate_compose_file_path(value: Any) -> str:
    if not isinstance(value, str) or not 1 <= len(value) <= 256 or value.startswith("/") or "\\" in value or "\0" in value:
        _invalid(f"compose file '{printable(value)}' must be a repository-relative path using '/'")
    if not all(matches(COMPOSE_SEGMENT, segment) for segment in value.split("/")):
        _invalid(f"compose file '{printable(value)}' contains an unsafe path segment")
    if not value.endswith((".yml", ".yaml")):
        _invalid(f"compose file '{printable(value)}' must use a .yml or .yaml extension")
    return value


def parse_compose_file_list(value: Any) -> list[str]:
    entries = split_lines(value)
    if not entries:
        _invalid("compose-files must list at least one repository-relative Compose file")
    if len(entries) > MAX_COMPOSE_FILES:
        _invalid(f"compose-files may list at most {MAX_COMPOSE_FILES} files")
    for entry in entries:
        validate_compose_file_path(entry)
    if has_duplicates(entries):
        _invalid("compose-files contains a duplicate path")
    return entries


def parse_service_list(value: Any, label: str) -> list[str]:
    entries = split_lines(value)
    if len(entries) > MAX_HEALTH_SERVICES:
        _invalid(f"{label} may list at most {MAX_HEALTH_SERVICES} services")
    for entry in entries:
        validate_service_name(entry, label)
    if has_duplicates(entries):
        _invalid(f"{label} contains a duplicate service")
    return entries


def _parse_json_input(value: Any, label: str, empty: str) -> Any:
    """Accept JSON text (workflow input) or an already parsed value (host request)."""
    if value is None:
        text = empty
    elif isinstance(value, str):
        text = value if value.strip(WHITESPACE) else empty
    else:
        text = dump_json(value)
    if utf8_length(text) > 64 * 1024:
        _invalid(f"{label} exceeds 64 KiB")
    try:
        return parse_json_strict(text, label)
    except ValueError as error:
        _invalid(str(error))


def parse_component_service_map(value: Any) -> dict[str, str]:
    parsed = _parse_json_input(value, "component-service-map", "{}")
    if not is_record(parsed):
        _invalid("component-service-map must be a JSON object")
    result: dict[str, str] = {}
    for key in sorted(parsed):
        if not matches(COMPONENT, key):
            _invalid(f"component-service-map key '{printable(key)}' is not a valid component name")
        result[key] = validate_service_name(parsed[key], f"component-service-map value for '{key}'")
    return result


def parse_health_checks(value: Any) -> list[dict[str, Any]]:
    parsed = _parse_json_input(value, "health-checks", "[]")
    if not isinstance(parsed, list):
        _invalid("health-checks must be a JSON array")
    if len(parsed) > MAX_HEALTH_CHECKS:
        _invalid(f"health-checks may contain at most {MAX_HEALTH_CHECKS} checks")
    names: set[str] = set()
    result: list[dict[str, Any]] = []
    for index, entry in enumerate(parsed):
        label = f"health-checks[{index}]"
        if not is_record(entry):
            _invalid(f"{label} must be an object")
        unknown = first_unknown(entry, ("name", "url", "expectedStatus"))
        if unknown is not None:
            _invalid(f"{label} contains unknown property '{printable(unknown)}'")
        name: Any = entry.get("name")
        if not matches(CHECK_NAME, name):
            _invalid(f"{label}.name must be 1-64 characters from [A-Za-z0-9 ._-]")
        if name in names:
            _invalid(f"health-checks contains duplicate name '{name}'")
        names.add(name)
        result.append({
            "name": name,
            "url": normalize_health_url(entry.get("url"), label),
            "expectedStatus": _parse_expected_status(entry.get("expectedStatus", 200), label),
        })
    return result


_HOST_NAME = re.compile(r"(?:[A-Za-z0-9_](?:[A-Za-z0-9_-]{0,61}[A-Za-z0-9_])?\.)*[A-Za-z0-9_](?:[A-Za-z0-9_-]{0,61}[A-Za-z0-9_])?\.?")


def normalize_health_url(value: Any, label: str) -> str:
    """Return one canonical spelling of an http(s) URL.

    The host is later compared with the registry allowlist and then connected
    to, so ambiguous spellings (short, octal or hexadecimal IPv4, percent-encoded
    or non-ASCII hosts, backslashes) are rejected instead of being interpreted.
    """
    if not isinstance(value, str) or not 8 <= len(value) <= 2048 or CONTROL_CHARACTERS.search(value) or re.search(r"\s|\ufeff", value):
        _invalid(f"{label}.url must be an absolute http(s) URL without whitespace")
    parts = re.fullmatch(r"([A-Za-z][A-Za-z0-9+.-]*):(.*)", value)
    if parts is None:
        _invalid(f"{label}.url is not a valid URL")
    scheme = parts.group(1).lower()
    if scheme not in ("http", "https"):
        _invalid(f"{label}.url must use http or https")
    location = re.fullmatch(r"//([^/?#]*)([^?#]*)(\?[^#]*)?(#.*)?", parts.group(2))
    if location is None or "\\" in value:
        _invalid(f"{label}.url is not a valid URL")
    authority, path, query, fragment = (item or "" for item in location.groups())
    if "@" in authority:
        _invalid(f"{label}.url must not contain credentials")
    endpoint = re.fullmatch(r"(\[[0-9A-Fa-f:.]+\]|[^:\[\]]*)(?::([0-9]{0,5}))?", authority)
    if endpoint is None:
        _invalid(f"{label}.url is not a valid URL")
    host, port = endpoint.group(1).lower(), endpoint.group(2) or ""
    if not host:
        _invalid(f"{label}.url must include a host")
    if port and int(port) > 65535:
        _invalid(f"{label}.url is not a valid URL")
    try:
        if host.startswith("["):
            host = f"[{ipaddress.IPv6Address(host[1:-1]).compressed}]"
        elif re.fullmatch(r"[0-9]+|0x[0-9a-f]*", host.rstrip(".").rsplit(".", 1)[-1]):
            host = str(ipaddress.IPv4Address(host))
        elif len(host) > 253 or not _HOST_NAME.fullmatch(host):
            raise ValueError(host)
    except ValueError:
        _invalid(f"{label}.url is not a valid URL")
    if port and int(port) != {"http": 80, "https": 443}[scheme]:
        host = f"{host}:{int(port)}"
    encoded = quote(_remove_dot_segments(path or "/"), safe="/%:@!$&'()*+,;=~-._|^[]") + quote(query + fragment, safe="/%:@!$&'()*+,;=~-._|^[]?#`{}")
    return f"{scheme}://{host}{encoded}"


def _remove_dot_segments(path: str) -> str:
    result: list[str] = []
    segments = path.split("/")[1:]
    for index, segment in enumerate(segments):
        plain = segment.lower().replace("%2e", ".")
        if plain not in (".", ".."):
            result.append(segment)
            continue
        if plain == ".." and result:
            result.pop()
        if index == len(segments) - 1:
            result.append("")
    return "/" + "/".join(result)


def _parse_expected_status(value: Any, label: str) -> list[int]:
    values = value if isinstance(value, list) else [value]
    if not 1 <= len(values) <= 10:
        _invalid(f"{label}.expectedStatus must be a status code or an array of 1-10 status codes")
    if not all(is_integer(item) and 100 <= item <= 599 for item in values):
        _invalid(f"{label}.expectedStatus values must be integers from 100 to 599")
    if has_duplicates(values):
        _invalid(f"{label}.expectedStatus contains a duplicate code")
    return sorted(values)


def validate_manifest_artifact_name(value: str) -> str:
    if value and not matches(ARTIFACT_NAME, value):
        _invalid("manifest-artifact must be a valid artifact name ([A-Za-z0-9._-], 1-200 characters)")
    return value


def select_manifest_source(manifest_json: str, manifest_artifact: str) -> str | None:
    """Return the artifact name to download, or None when the manifest is inline."""
    artifact = manifest_artifact.strip(WHITESPACE)
    if bool(manifest_json.strip(WHITESPACE)) == bool(artifact):
        _invalid("exactly one of manifest-json or manifest-artifact must be supplied")
    return validate_manifest_artifact_name(artifact) if artifact else None


@dataclass(frozen=True)
class Component:
    name: str
    image: str
    digest: str

    @property
    def reference(self) -> str:
        return f"{self.image}@{self.digest}"


@dataclass(frozen=True)
class Release:
    manifest: dict[str, Any]
    components: list[Component]
    canonical: str
    sha256: str


_MANIFEST_FIELDS = ("schema_version", "deployment_id", "source_repository", "source_commit", "build_reference", "created_at", "components")
_COMPONENT_FIELDS = ("name", "image", "digest")


def _is_timestamp(value: Any) -> bool:
    if not matches(DATE_TIME, value):
        return False
    try:
        parse_timestamp(value)
    except ValueError:
        return False
    return True


def validate_release_manifest(text: Any, *, deployment_id: str | None = None, source_repository: str | None = None) -> Release:
    """Validate a release manifest generated by docker-publish.yml.

    Schema 1.0 rejects unknown fields; a later 1.x minor may add optional fields,
    which are ignored after the supported core validates. Other majors are rejected.
    """
    if not isinstance(text, str) or not text.strip(WHITESPACE):
        _invalid("release manifest is empty")
    if utf8_length(text) > MANIFEST_BYTES:
        _invalid("release manifest exceeds 256 KiB")
    try:
        value = parse_json_strict(text, "release manifest")
    except ValueError as error:
        _invalid(str(error))
    if not is_record(value):
        _invalid("release manifest must be a JSON object")
    version = value.get("schema_version")
    if not isinstance(version, str) or not re.fullmatch(r"1\.(?:0|[1-9][0-9]{0,3})", version):
        _invalid("release manifest schema_version is unsupported; this toolkit reads 1.x")
    strict = version == "1.0"
    for key in _MANIFEST_FIELDS:
        if key not in value:
            _invalid(f"release manifest is missing '{key}'")
    unknown = first_unknown(value, _MANIFEST_FIELDS) if strict else None
    if unknown is not None:
        _invalid(f"release manifest contains unknown property '{printable(unknown)}'")
    if not matches(DEPLOYMENT_ID, value["deployment_id"]):
        _invalid("release manifest deployment_id has an invalid format")
    if deployment_id is not None and value["deployment_id"] != deployment_id:
        _invalid("release manifest deployment_id does not match the requested deployment-id")
    if not matches(SOURCE_REPOSITORY, value["source_repository"]):
        _invalid("release manifest source_repository is invalid")
    if source_repository is not None and value["source_repository"].lower() != source_repository.lower():
        _invalid("release manifest source_repository does not match the calling repository")
    if not matches(COMMIT, value["source_commit"]):
        _invalid("release manifest source_commit must be a full commit SHA")
    reference = value["build_reference"]
    if not isinstance(reference, str) or not 1 <= len(reference) <= 2048 or CONTROL_CHARACTERS.search(reference):
        _invalid("release manifest build_reference is invalid")
    if not _is_timestamp(value["created_at"]):
        _invalid("release manifest created_at must be an RFC 3339 date-time")
    entries = value["components"]
    if not isinstance(entries, list) or not 1 <= len(entries) <= 100:
        _invalid("release manifest components must contain 1-100 entries")
    names: set[str] = set()
    components: list[Component] = []
    for index, entry in enumerate(entries):
        label = f"release manifest components[{index}]"
        if not is_record(entry):
            _invalid(f"{label} must be an object")
        for key in _COMPONENT_FIELDS:
            if key not in entry:
                _invalid(f"{label} is missing '{key}'")
        unknown = first_unknown(entry, _COMPONENT_FIELDS) if strict else None
        if unknown is not None:
            _invalid(f"{label} contains unknown property '{printable(unknown)}'")
        name, image, digest = entry["name"], entry["image"], entry["digest"]
        if not matches(COMPONENT, name):
            _invalid(f"{label}.name is invalid")
        if name in names:
            _invalid(f"release manifest contains duplicate component '{name}'")
        names.add(name)
        if not matches(DOCKER_HUB_REPOSITORY, image) or len(image) > 255:
            _invalid(f"{name}: image must be an untagged docker.io repository")
        if not matches(DIGEST, digest):
            _invalid(f"{name}: digest must be sha256 followed by 64 lowercase hexadecimal characters")
        components.append(Component(name, image, digest))
    canonical = stable_json(value)
    return Release(manifest=value, components=components, canonical=canonical, sha256=sha256(canonical))


def resolve_component_services(components: Iterable[Component], component_service_map: Mapping[str, str]) -> dict[str, Component]:
    """Resolve the effective service -> component mapping for a validated manifest."""
    components = list(components)
    names = {component.name for component in components}
    for key in component_service_map:
        if key not in names:
            _invalid(f"component-service-map references unknown component '{key}'")
    services: dict[str, Component] = {}
    for component in components:
        service = component_service_map.get(component.name, component.name)
        validate_service_name(service, f"service for component '{component.name}'")
        if service in services:
            _invalid(f"components '{services[service].name}' and '{component.name}' both map to service '{service}'")
        services[service] = component
    return services


_WORKFLOW_FIELDS: dict[str, tuple[re.Pattern[str] | None, int]] = {
    "repository": (SOURCE_REPOSITORY, 200),
    "ref": (None, 512),
    "sha": (COMMIT, 40),
    "runId": (re.compile(r"[0-9]{1,20}"), 20),
    "runAttempt": (re.compile(r"[0-9]{1,6}"), 6),
    "actor": (_ACTOR, 64),
    "eventName": (_EVENT_NAME, 64),
    "toolkitRepository": (SOURCE_REPOSITORY, 200),
    "toolkitSha": (COMMIT, 40),
    "runUrl": (re.compile(r"https://\S+"), 2048),
}


def _validate_workflow_identity(value: Any) -> dict[str, str]:
    if not is_record(value):
        _invalid("request.workflow must be an object")
    unknown = first_unknown(value, _WORKFLOW_FIELDS)
    if unknown is not None:
        _invalid(f"request.workflow contains unknown property '{printable(unknown)}'")
    result: dict[str, str] = {}
    for key, (pattern, limit) in _WORKFLOW_FIELDS.items():
        item = value.get(key)
        if (
            not isinstance(item, str) or not 1 <= len(item) <= limit or CONTROL_CHARACTERS.search(item)
            or (pattern is not None and not pattern.fullmatch(item))
        ):
            _invalid(f"request.workflow.{key} is invalid")
        result[key] = item.lower() if key in ("sha", "toolkitSha") else item
    return result


_REQUEST_FIELDS = (
    "version", "environment", "deploymentId", "stackName", "remoteDeploymentPath", "composeFiles", "componentServiceMap",
    "migrationService", "migrationTimeoutSeconds", "healthServices", "healthChecks", "healthTimeoutSeconds",
    "rollbackOnHealthFailure", "workflow",
)


def _validate_compose_files(value: Any) -> list[dict[str, str]]:
    if not isinstance(value, list) or not 1 <= len(value) <= MAX_COMPOSE_FILES:
        _invalid(f"compose-files must contain 1-{MAX_COMPOSE_FILES} files")
    seen: set[str] = set()
    result: list[dict[str, str]] = []
    for index, file in enumerate(value):
        if not is_record(file) or first_unknown(file, ("path", "content")) is not None:
            _invalid(f"composeFiles[{index}] must contain only path and content")
        path = validate_compose_file_path(file.get("path"))
        if path in seen:
            _invalid("compose-files contains a duplicate path")
        seen.add(path)
        content = file.get("content")
        if not isinstance(content, str) or not content:
            _invalid(f"compose file '{path}' is empty")
        if utf8_length(content) > COMPOSE_FILE_BYTES:
            _invalid(f"compose file '{path}' exceeds 256 KiB")
        if "\0" in content:
            _invalid(f"compose file '{path}' contains NUL characters")
        result.append({"path": path, "content": content})
    return result


def validate_deployment_request(value: Any) -> dict[str, Any]:
    """Validate a structured deployment request.

    The runner builds it from workflow inputs; the host re-validates the
    identical structure from untrusted stdin.
    """
    if not is_record(value):
        _invalid("deployment request must be an object")
    unknown = first_unknown(value, _REQUEST_FIELDS)
    if unknown is not None:
        _invalid(f"deployment request contains unknown property '{printable(unknown)}'")
    if not is_version(value.get("version"), 1):
        _invalid("deployment request version must be 1")
    deployment_id = validate_deployment_id(value.get("deploymentId"))
    compose_files = _validate_compose_files(value.get("composeFiles"))
    migration = value.get("migrationService")
    migration_service = "" if migration == "" else validate_service_name(migration, "migration-service")
    requested = value.get("healthServices")
    if not isinstance(requested, list) or not all(isinstance(item, str) for item in requested):
        _invalid("health-services must be a list")
    health_services = parse_service_list("\n".join(requested), "health-services")
    if migration_service and migration_service in health_services:
        _invalid("health-services must not include the one-shot migration-service")
    return {
        "version": 1,
        "environment": validate_environment(value.get("environment")),
        "deploymentId": deployment_id,
        "stackName": validate_stack_name(value.get("stackName")),
        "remoteDeploymentPath": validate_remote_deployment_path(value.get("remoteDeploymentPath")),
        "composeFiles": compose_files,
        "componentServiceMap": parse_component_service_map(value.get("componentServiceMap")),
        "migrationService": migration_service,
        "migrationTimeoutSeconds": parse_integer_input(value.get("migrationTimeoutSeconds"), "migration-timeout-seconds", MIGRATION_TIMEOUT),
        "healthServices": health_services,
        "healthChecks": parse_health_checks(value.get("healthChecks")),
        "healthTimeoutSeconds": parse_integer_input(value.get("healthTimeoutSeconds"), "health-timeout-seconds", HEALTH_TIMEOUT),
        "rollbackOnHealthFailure": parse_boolean_input(value.get("rollbackOnHealthFailure"), "rollback-on-health-failure"),
        "workflow": _validate_workflow_identity(value.get("workflow")),
    }


def validate_request_against_manifest(request: Mapping[str, Any], release: Release) -> dict[str, Component]:
    """Validate that request-level cross references agree with the manifest."""
    services = resolve_component_services(release.components, request["componentServiceMap"])
    if request["migrationService"] and request["migrationService"] not in services:
        _invalid("migration-service must be the Compose service of a release component so the release's migration image is used")
    return services


# Public deployment outcomes (workflow output `deployment-outcome`). Derived only
# from fields every version-1 host result carries, so a runner newer than the
# installed host helper still classifies correctly.
DEPLOYMENT_OUTCOMES = (
    "succeeded", "failed-before-rollout", "restored-after-failure", "restoration-failed",
    "failed-restoration-disabled", "failed-no-previous-release", "unknown",
)
_OUTCOME_BY_RESTORATION = {
    "not-required": "failed-before-rollout",
    "restored": "restored-after-failure",
    "failed": "restoration-failed",
    "disabled": "failed-restoration-disabled",
    "no-previous-release": "failed-no-previous-release",
}


def classify_deployment_outcome(result: Any) -> str:
    if not is_record(result):
        return "unknown"
    if result.get("status") == "succeeded":
        return "succeeded"
    restoration = result.get("restoration")
    outcome = restoration.get("outcome") if is_record(restoration) else None
    return _OUTCOME_BY_RESTORATION.get(outcome, "unknown") if isinstance(outcome, str) else "unknown"


# Public migration statuses (workflow output `migration-status`).
MIGRATION_STATUSES = ("not-configured", "not-run", "not-started", "failed", "timed-out", "succeeded", "unknown")


def classify_migration_status(migration: Any, failed_phase: Any) -> str:
    if not is_record(migration):
        return "unknown"
    if migration.get("configured") is not True:
        return "not-configured"
    status = migration.get("status")
    if isinstance(status, str) and status in MIGRATION_STATUSES:
        return status
    # Results from host helpers that predate `migration.status`.
    if migration.get("timedOut") is True:
        return "timed-out"
    exit_code = migration.get("exitCode")
    if is_integer(exit_code):
        return "succeeded" if exit_code == 0 else "failed"
    return "failed" if failed_phase == "migration" else "not-run"


ReadConfig = Callable[[str], str]
