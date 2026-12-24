"""Root-owned host stack registry.

The registry is the host administrator's authorization for what a stack-bound
deploy identity may change. Workflow inputs must agree with it; they can never
widen it.
"""

from __future__ import annotations

import os
import posixpath
import re
import stat
import sys
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any, NoReturn

from runtime_secrets.config import load_contracts
from runtime_secrets.errors import RuntimeSecretsError
from toolkit_common import has_duplicates, is_integer, is_record, is_version, parse_json_strict, read_text

from .contract import (
    SOURCE_REPOSITORY, DeployError, Release, fail, first_unknown, matches, printable, validate_environment, validate_remote_deployment_path,
    validate_service_name, validate_stack_name,
)

DEFAULT_REGISTRY_DIRECTORY = "/etc/vps-deploy/stacks"
DEFAULT_INSTANCE_DIRECTORY = "/etc/runtime-secrets/instances"
INSTANCE = re.compile(r"[a-z][a-z0-9-]{0,26}")

_FIELDS = (
    "version", "stackName", "environment", "deploymentPath", "allowedSourceRepositories", "allowedImageRepositories",
    "runtimeSecrets", "publicPorts", "allowedBindSources", "allowedExternalNetworks", "allowedExternalVolumes",
    "allowedCapabilities", "healthCheckHosts", "lockTimeoutSeconds",
)
_RESERVED_PREFIXES = (
    "/bin", "/boot", "/dev", "/etc", "/lib", "/lib64", "/proc", "/root", "/run", "/sbin", "/sys", "/usr", "/var/run",
    "/var/lib/docker", "/var/lib/containerd",
)
# Bind prefixes must be at least two segments deep and must not overlap these.
_PROTECTED_BIND_ROOTS = (
    "/proc", "/sys", "/dev", "/boot", "/root", "/home", "/run", "/var/run", "/var/lib/docker", "/var/lib/containerd",
    "/etc/vps-deploy", "/etc/runtime-secrets", "/etc/credstore", "/etc/credstore.encrypted", "/etc/ssh", "/etc/sudoers",
    "/etc/sudoers.d", "/etc/shadow", "/etc/gshadow", "/etc/passwd", "/etc/group", "/etc/docker", "/etc/systemd",
    "/usr/bin", "/usr/sbin", "/usr/lib",
)
_PROHIBITED_CAPABILITIES = (
    "ALL", "SYS_ADMIN", "SYS_MODULE", "SYS_PTRACE", "SYS_RAWIO", "DAC_READ_SEARCH", "SYS_BOOT", "MAC_ADMIN", "MAC_OVERRIDE", "BPF", "PERFMON",
)
_IMAGE_PREFIX = re.compile(r"docker\.io/[a-z0-9]+(?:[._-][a-z0-9]+)*/(?:[a-z0-9]+(?:[._-][a-z0-9]+)*(?:/[a-z0-9]+(?:[._-][a-z0-9]+)*)*/?)?")
_RESOURCE_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}")


@dataclass(frozen=True)
class RegisteredSecret:
    instance: str
    start_at_boot: bool = True


@dataclass(frozen=True)
class SecretService:
    """A registered secret bound to its DEVOPS-007 instance."""

    instance: str
    bind_source: str


@dataclass(frozen=True)
class StackRegistry:
    stack_name: str
    environment: str
    deployment_path: str
    allowed_source_repositories: list[str]
    allowed_image_repositories: list[str]
    public_ports: list[int]
    allowed_bind_sources: list[str]
    allowed_external_networks: list[str]
    allowed_external_volumes: list[str]
    allowed_capabilities: list[str]
    health_check_hosts: list[str]
    lock_timeout_seconds: int
    secret_services: dict[str, RegisteredSecret]


def _invalid(message: str) -> NoReturn:
    fail("configuration", f"host stack registry: {message}")


def _overlaps(path: str, prefix: str) -> bool:
    return path == prefix or path.startswith(f"{prefix}/") or prefix.startswith(f"{path}/")


def _string_list(value: Mapping[str, Any], key: str, check: Callable[[str], str]) -> list[str]:
    items = value.get(key, [])
    if not isinstance(items, list) or len(items) > 100:
        _invalid(f"{key} must be an array of at most 100 entries")
    if not all(isinstance(item, str) for item in items):
        _invalid(f"{key} entries must be strings")
    result = [check(item) for item in items]
    if has_duplicates(result):
        _invalid(f"{key} contains duplicates")
    return result


def _check_source_repository(item: str) -> str:
    if not matches(SOURCE_REPOSITORY, item):
        _invalid(f"allowedSourceRepositories entry '{printable(item)}' must be owner/repository")
    return item.lower()


def _check_image_repository(item: str) -> str:
    if not matches(_IMAGE_PREFIX, item):
        _invalid(f"allowedImageRepositories entry '{printable(item)}' must be a docker.io repository or namespace prefix ending with '/'")
    return item


def _check_capability(item: str) -> str:
    normalized = item.upper().removeprefix("CAP_")
    if not re.fullmatch(r"[A-Z_]{2,32}", normalized) or normalized in _PROHIBITED_CAPABILITIES:
        _invalid(f"allowedCapabilities entry '{printable(item)}' is not permitted")
    return normalized


def _check_health_host(item: str) -> str:
    if not re.fullmatch(r"[A-Za-z0-9.:-]{1,253}", item):
        _invalid(f"healthCheckHosts entry '{printable(item)}' is invalid")
    return item.lower()


def _check_resource_name(label: str) -> Callable[[str], str]:
    def check(item: str) -> str:
        if not matches(_RESOURCE_NAME, item):
            _invalid(f"{label} entry '{printable(item)}' is invalid")
        return item

    return check


def _check_bind_source(deployment_path: str) -> Callable[[str], str]:
    def check(item: str) -> str:
        bare = item[:-1]
        if not item.startswith("/") or not item.endswith("/") or item == "/" or item.startswith("//") or ".." in item or posixpath.normpath(bare) != bare:
            _invalid(f"allowedBindSources entry '{printable(item)}' must be a normalized absolute directory ending with '/'")
        if len(bare.split("/")) < 3 or any(_overlaps(bare, prefix) for prefix in _PROTECTED_BIND_ROOTS):
            _invalid(f"allowedBindSources entry '{printable(item)}' exposes a protected host location")
        if _overlaps(bare, deployment_path):
            _invalid(f"allowedBindSources entry '{printable(item)}' overlaps the deployment state directory")
        return item

    return check


def _parse_secret_services(value: Any) -> dict[str, RegisteredSecret]:
    if not is_record(value) or list(value) != ["services"] or not is_record(value["services"]):
        _invalid("runtimeSecrets must be an object containing only 'services'")
    result: dict[str, RegisteredSecret] = {}
    for service, entry in value["services"].items():
        try:
            validate_service_name(service, "runtimeSecrets service")
        except DeployError as error:
            _invalid(error.message)
        if not is_record(entry) or first_unknown(entry, ("instance", "startAtBoot")) is not None:
            _invalid(f"runtimeSecrets.services.{service} must contain instance and optional startAtBoot")
        if not matches(INSTANCE, entry.get("instance")):
            _invalid(f"runtimeSecrets.services.{service}.instance must match {INSTANCE.pattern}")
        start_at_boot = entry.get("startAtBoot", True)
        if not isinstance(start_at_boot, bool):
            _invalid(f"runtimeSecrets.services.{service}.startAtBoot must be a boolean")
        result[service] = RegisteredSecret(entry["instance"], start_at_boot)
    if has_duplicates([entry.instance for entry in result.values()]):
        _invalid("runtimeSecrets instances must be unique")
    return result


def validate_registry(value: Any, *, expected_stack: str | None = None) -> StackRegistry:
    if not is_record(value):
        _invalid("root must be an object")
    unknown = first_unknown(value, _FIELDS)
    if unknown is not None:
        _invalid(f"unknown field '{printable(unknown)}'")
    if not is_version(value.get("version"), 1):
        _invalid("version must be 1")
    try:
        stack_name = validate_stack_name(value.get("stackName"))
        environment = validate_environment(value.get("environment"))
        deployment_path = validate_remote_deployment_path(value.get("deploymentPath"))
    except DeployError as error:
        _invalid(error.message)
    if expected_stack is not None and stack_name != expected_stack:
        _invalid("stackName does not match the registry file name")
    if any(_overlaps(deployment_path, prefix) for prefix in _RESERVED_PREFIXES):
        _invalid("deploymentPath overlaps a reserved system directory")
    source_repositories = _string_list(value, "allowedSourceRepositories", _check_source_repository)
    if not source_repositories:
        _invalid("allowedSourceRepositories must list at least one repository")
    image_repositories = _string_list(value, "allowedImageRepositories", _check_image_repository)
    if not image_repositories:
        _invalid("allowedImageRepositories must list at least one docker.io namespace or repository")
    public_ports = value.get("publicPorts", [])
    if not isinstance(public_ports, list) or not all(is_integer(port) and 1 <= port <= 65535 for port in public_ports):
        _invalid("publicPorts must be an array of port numbers")
    lock_timeout = value.get("lockTimeoutSeconds", 1800)
    if not is_integer(lock_timeout) or not 1 <= lock_timeout <= 7200:
        _invalid("lockTimeoutSeconds must be an integer from 1 to 7200")
    return StackRegistry(
        stack_name=stack_name,
        environment=environment,
        deployment_path=deployment_path,
        allowed_source_repositories=source_repositories,
        allowed_image_repositories=image_repositories,
        public_ports=list(public_ports),
        allowed_bind_sources=_string_list(value, "allowedBindSources", _check_bind_source(deployment_path)),
        allowed_external_networks=_string_list(value, "allowedExternalNetworks", _check_resource_name("allowedExternalNetworks")),
        allowed_external_volumes=_string_list(value, "allowedExternalVolumes", _check_resource_name("allowedExternalVolumes")),
        allowed_capabilities=_string_list(value, "allowedCapabilities", _check_capability),
        health_check_hosts=(
            _string_list(value, "healthCheckHosts", _check_health_host) if "healthCheckHosts" in value else ["127.0.0.1", "::1", "localhost"]
        ),
        lock_timeout_seconds=lock_timeout,
        secret_services=_parse_secret_services(value["runtimeSecrets"]) if "runtimeSecrets" in value else {},
    )


def assert_trusted_file(path: str, label: str, *, require_root: bool = sys.platform != "win32") -> None:
    try:
        info = os.lstat(path)
    except OSError as error:
        raise DeployError("configuration", f"{label} is not installed") from error
    if not stat.S_ISREG(info.st_mode):
        fail("configuration", f"{label} must be a regular non-symlink file")
    if require_root and (info.st_uid != 0 or info.st_mode & 0o022):
        fail("configuration", f"{label} must be root-owned and not group/world writable")


def load_registry(stack_name: str, *, directory: str = DEFAULT_REGISTRY_DIRECTORY, require_root: bool = sys.platform != "win32") -> StackRegistry:
    """Load a stack registry and prove it does not overlap another registered stack."""
    validate_stack_name(stack_name)

    def load(name: str, label: str) -> StackRegistry:
        path = os.path.join(directory, f"{name}.json")
        assert_trusted_file(path, label, require_root=require_root)
        try:
            document = parse_json_strict(read_text(path), "host stack registry")
        except ValueError as error:
            _invalid(str(error))
        return validate_registry(document, expected_stack=name)

    registry = load(stack_name, f"host stack registry for '{stack_name}'")
    instances = {entry.instance for entry in registry.secret_services.values()}
    for file_name in sorted(os.listdir(directory)):
        name = file_name.removesuffix(".json")
        if name == file_name or name == stack_name:
            continue
        try:
            other = load(name, f"host stack registry '{file_name}'")
        except DeployError as error:
            raise DeployError(
                "configuration",
                f"another host stack registry ({printable(file_name)}) is invalid; refusing to deploy until the host configuration is consistent",
            ) from error
        if _overlaps(other.deployment_path, registry.deployment_path):
            fail("configuration", f"deploymentPath overlaps registered stack '{other.stack_name}'")
        for entry in other.secret_services.values():
            if entry.instance in instances:
                fail("configuration", f"runtime-secret instance '{entry.instance}' is also registered by stack '{other.stack_name}'")
    return registry


LoadInstance = Callable[[str], Mapping[str, Any]]


def resolve_secret_services(registry: StackRegistry, load_instance: LoadInstance) -> dict[str, SecretService]:
    """Resolve each registered secret-bearing service to its DEVOPS-007 instance and verify identity agreement.

    The bind source is derived from the instance's validated output directory,
    never from caller input.
    """
    resolved: dict[str, SecretService] = {}
    identities: set[tuple[str, str]] = set()
    for service, entry in registry.secret_services.items():
        instance = load_instance(entry.instance)
        if instance["service"] != service:
            fail("configuration", f"runtime-secret instance '{entry.instance}' belongs to service '{instance['service']}', not '{service}'")
        identities.add((instance["application"], instance["environment"]))
        if len(identities) > 1:
            fail("configuration", "all runtime-secret instances of one stack must share an application and environment")
        resolved[service] = SecretService(entry.instance, f"{instance['outputDirectory']}/current")
    return resolved


def load_runtime_secret_instance(identifier: str, *, directory: str = DEFAULT_INSTANCE_DIRECTORY) -> Mapping[str, Any]:
    """Default instance loader reusing the DEVOPS-007 trusted-configuration validation."""
    if not matches(INSTANCE, identifier):
        fail("configuration", "invalid runtime-secret instance identifier")
    try:
        instance, _ = load_contracts(os.path.join(directory, f"{identifier}.json"))
    except RuntimeSecretsError as error:
        raise DeployError("configuration", f"runtime-secret instance '{identifier}' is not usable: {printable(str(error))}") from error
    return instance


def assert_provenance(registry: StackRegistry, release: Release) -> None:
    if release.manifest["source_repository"].lower() not in registry.allowed_source_repositories:
        fail("validation", "release manifest source_repository is not authorized for this stack by the host registry")
    for component in release.components:
        if not any(
            component.image.startswith(prefix) if prefix.endswith("/") else component.image == prefix
            for prefix in registry.allowed_image_repositories
        ):
            fail("validation", f"{component.name}: image repository is not authorized for this stack by the host registry")
