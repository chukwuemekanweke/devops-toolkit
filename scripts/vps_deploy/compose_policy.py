"""Host-side Docker Compose policy.

Application repositories own Compose files, but those files are executed by a
root-equivalent Docker daemon, so the host rejects constructs that escape the
stack boundary before any container change.
"""

from __future__ import annotations

import posixpath
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any, NoReturn, Protocol

from strict_yaml import StrictYamlError, load_yaml_strict
from toolkit_common import WHITESPACE, is_record, to_text

from .contract import fail, printable

RUNTIME_SECRET_TARGET = "/run/secrets/app"
GENERATION_LABEL = "io.github.devops-toolkit.runtime-secrets.generation"
_FORBIDDEN_SECURITY_OPTIONS = re.compile(r"unconfined|label[:=]disable|systempaths", re.IGNORECASE)
_PINNED_IMAGE = re.compile(r".*@sha256:[0-9a-f]{64}", re.DOTALL)


class ReleaseImage(Protocol):
    @property
    def reference(self) -> str: ...


class SecretBinding(Protocol):
    @property
    def bind_source(self) -> str: ...


class RegistryPolicy(Protocol):
    """The parts of the host stack registry that the Compose policy consults."""

    @property
    def public_ports(self) -> list[int]: ...
    @property
    def allowed_bind_sources(self) -> list[str]: ...
    @property
    def allowed_external_networks(self) -> list[str]: ...
    @property
    def allowed_external_volumes(self) -> list[str]: ...
    @property
    def allowed_capabilities(self) -> list[str]: ...


@dataclass(frozen=True)
class PolicyContext:
    component_services: Mapping[str, ReleaseImage]
    secret_services: Mapping[str, SecretBinding]
    migration_service: str
    registry: RegistryPolicy


def _reject(message: str) -> NoReturn:
    fail("compose-policy", message)


def _section(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def prescan_compose_files(files: Iterable[Mapping[str, str]]) -> None:
    """Parse each application Compose file before Docker Compose reads it.

    Compose evaluates include/env_file/extends-file references as the host user,
    so they are rejected outright: only the transferred files define the stack.
    Merge keys are applied first, so a reference cannot hide behind an anchor.
    """
    for file in files:
        path = file["path"]
        try:
            value = load_yaml_strict(file["content"])
        except StrictYamlError as error:
            _reject(f"{path}: invalid YAML ({printable(str(error))})")
        if not is_record(value):
            _reject(f"{path}: Compose document root must be a mapping")
        if "include" in value:
            _reject(f"{path}: top-level 'include' is not permitted; list every Compose file in compose-files")
        for name, service in _section(value.get("services")).items():
            if not is_record(service):
                continue
            if "env_file" in service:
                _reject(f"{path}: service '{printable(name)}' uses env_file; non-secret values belong in the Compose file or the host stack.env")
            if "file" in _section(service.get("extends")):
                _reject(f"{path}: service '{printable(name)}' extends another file")
        for section in ("configs", "secrets"):
            for name, entry in _section(value.get(section)).items():
                if "file" in _section(entry):
                    _reject(f"{path}: top-level {section}.{printable(name)} reads a host file; use inline content or a registry-approved bind")


def validate_merged_config(config: Any, context: PolicyContext) -> None:
    """Validate the fully merged and interpolated Compose model.

    The model is produced by `docker compose config --format json` with every
    profile enabled.
    """
    if not is_record(config) or not is_record(config.get("services")):
        _reject("merged Compose configuration has no services")
    services = config["services"]
    for service in context.component_services:
        if service not in services:
            _reject(f"release component service '{service}' is not defined by the Compose configuration")
    for service in context.secret_services:
        if service not in services:
            _reject(f"registered secret-bearing service '{service}' is not defined by the Compose configuration")
    if context.migration_service and context.migration_service not in services:
        _reject(f"migration-service '{context.migration_service}' is not defined by the Compose configuration")
    for name, definition in services.items():
        _validate_service(name, definition, context, services)
    _validate_networks(config.get("networks"), context.registry)
    _validate_volumes(config.get("volumes"), context.registry)
    for section in ("configs", "secrets"):
        for name, entry in _section(config.get(section)).items():
            if "file" in _section(entry):
                _reject(f"top-level {section}.{name} reads a host file")


def _validate_service(name: str, definition: Any, context: PolicyContext, names: Mapping[str, Any]) -> None:
    if not is_record(definition):
        _reject(f"service '{name}' has an invalid definition")
    label = f"service '{name}'"
    component = context.component_services.get(name)
    image = definition.get("image")
    if not isinstance(image, str) or not image:
        _reject(f"{label} must declare an image")
    if component is not None:
        if image != component.reference:
            _reject(f"{label} image does not resolve to the release digest")
    elif not _PINNED_IMAGE.fullmatch(image):
        _reject(f"{label} image must be pinned by sha256 digest; mutable tags are not deployment authority")
    if definition.get("privileged") is True:
        _reject(f"{label} must not be privileged")
    if "container_name" in definition:
        _reject(f"{label} must not set container_name; stacks are isolated by project name")
    for key in ("pid", "ipc", "uts", "userns_mode", "cgroup"):
        value = definition.get(key)
        if isinstance(value, str) and (value == "host" or value.startswith("container:")):
            _reject(f"{label} must not share the host or another container's {key} namespace")
    mode = definition.get("network_mode")
    if isinstance(mode, str):
        if mode == "host" or mode.startswith("container:"):
            _reject(f"{label} must not use network_mode {printable(mode)}")
        if mode.startswith("service:") and mode.removeprefix("service:") not in names:
            _reject(f"{label} network_mode references an unknown service")
    for key in ("volumes_from", "external_links", "devices", "device_cgroup_rules"):
        if key in definition and definition[key] != []:
            _reject(f"{label} must not use {key}")
    if "cgroup_parent" in definition:
        _reject(f"{label} must not set cgroup_parent")
    capabilities = definition.get("cap_add")
    for capability in capabilities if isinstance(capabilities, list) else []:
        normalized = to_text(capability).upper().removeprefix("CAP_")
        if normalized == "ALL" or normalized not in context.registry.allowed_capabilities:
            _reject(f"{label} adds capability {printable(capability)} that the host registry does not allow")
    options = definition.get("security_opt")
    security_options = [to_text(option) for option in options] if isinstance(options, list) else []
    if any(_FORBIDDEN_SECURITY_OPTIONS.search(option) for option in security_options):
        _reject(f"{label} disables a kernel security profile")
    _validate_ports(label, definition, context.registry)
    _validate_mounts(name, label, definition, context)
    restart = definition.get("restart")
    if name in context.secret_services:
        if "restart" in definition and restart != "no":
            _reject(f'{label} holds runtime secrets and must use restart: "no" so Docker cannot bypass fail-closed boot initialization')
        if not any(option in ("no-new-privileges", "no-new-privileges:true", "no-new-privileges=true") for option in security_options):
            _reject(f"{label} holds runtime secrets and must set security_opt no-new-privileges:true")
    if name == context.migration_service:
        if restart in ("always", "unless-stopped"):
            _reject(f"{label} is the one-shot migration service and must not use a restart-forever policy")
    elif context.migration_service and context.migration_service in _section(definition.get("depends_on")):
        _reject(
            f"{label} depends on migration-service '{context.migration_service}'; the deployment workflow orders migration before rollout, "
            "so long-running services must not start it"
        )


def _validate_ports(label: str, definition: Mapping[str, Any], registry: RegistryPolicy) -> None:
    if "ports" not in definition:
        return
    ports = definition["ports"]
    if not isinstance(ports, list):
        _reject(f"{label} has an invalid ports definition")
    for port in ports:
        if not is_record(port):
            _reject(f"{label} has an invalid port entry")
        published = to_text(port.get("published"))
        if not published:
            continue
        host_ip = port.get("host_ip")
        if isinstance(host_ip, str) and is_loopback(host_ip):
            continue
        if not re.fullmatch(r"[0-9]{1,5}", published) or int(published) not in registry.public_ports:
            _reject(
                f"{label} publishes port {printable(published)} on a non-loopback interface; "
                "bind to 127.0.0.1 or list it in the host registry publicPorts"
            )


def _validate_mounts(name: str, label: str, definition: Mapping[str, Any], context: PolicyContext) -> None:
    secret = context.secret_services.get(name)
    if "volumes" not in definition:
        if secret is not None:
            _reject(f"{label} must mount its runtime-secret generation at {RUNTIME_SECRET_TARGET}")
        return
    volumes = definition["volumes"]
    if not isinstance(volumes, list):
        _reject(f"{label} has an invalid volumes definition")
    secret_mounts = 0
    for mount in volumes:
        if not is_record(mount) or not isinstance(mount.get("type"), str):
            _reject(f"{label} has an invalid mount")
        kind, target = mount["type"], mount.get("target")
        own_secret = kind == "bind" and secret is not None and mount.get("source") == secret.bind_source
        if target == RUNTIME_SECRET_TARGET and not own_secret:
            _reject(f"{label} mounts {RUNTIME_SECRET_TARGET} from a source other than its own runtime-secret generation")
        if kind in ("volume", "tmpfs"):
            continue
        if kind != "bind":
            _reject(f"{label} uses unsupported mount type {printable(kind)}")
        source = _normalize_source(mount.get("source"))
        if not source.startswith("/"):
            _reject(f"{label} has a bind mount without an absolute source")
        if secret is not None and source == secret.bind_source:
            if target != RUNTIME_SECRET_TARGET:
                _reject(f"{label} must mount its runtime secrets at {RUNTIME_SECRET_TARGET}")
            if mount.get("read_only") is not True:
                _reject(f"{label} must mount runtime secrets read-only")
            if _section(mount.get("bind")).get("create_host_path") is not False:
                _reject(f"{label} must set bind.create_host_path: false for runtime secrets so a missing generation fails closed")
            secret_mounts += 1
            continue
        if source == "/run/runtime-secrets" or source.startswith("/run/runtime-secrets/"):
            _reject(f"{label} mounts runtime secrets that do not belong to it")
        if source.rsplit("/", 1)[-1] == "docker.sock" or source in ("/run/docker", "/var/run/docker"):
            _reject(f"{label} must not mount the Docker socket")
        if not any(source == prefix[:-1] or source.startswith(prefix) for prefix in context.registry.allowed_bind_sources):
            _reject(f"{label} bind-mounts host path {printable(source)} that the host registry does not allow")
        if mount.get("read_only") is not True:
            _reject(f"{label} must bind host path {printable(source)} read-only")
    if secret is not None and secret_mounts != 1:
        _reject(f"{label} must mount exactly its own runtime-secret generation at {RUNTIME_SECRET_TARGET}")


def _normalize_source(value: Any) -> str:
    if not isinstance(value, str) or not value:
        return ""
    # posixpath.normpath preserves a leading "//"; the kernel does not distinguish it.
    normalized = posixpath.normpath(value)
    return "/" + normalized.lstrip("/") if normalized.startswith("/") else normalized


def _validate_networks(networks: Any, registry: RegistryPolicy) -> None:
    for name, network in _section(networks).items():
        if not is_record(network):
            continue
        if network.get("external") is True:
            external = to_text(network.get("name") if network.get("name") is not None else name)
            if external not in registry.allowed_external_networks:
                _reject(f"external network '{printable(external)}' is not allowed by the host registry")
        elif network.get("driver", "bridge") != "bridge":
            _reject(f"network '{name}' must use the bridge driver")


def _validate_volumes(volumes: Any, registry: RegistryPolicy) -> None:
    for name, volume in _section(volumes).items():
        if not is_record(volume):
            continue
        if volume.get("external") is True:
            external = to_text(volume.get("name") if volume.get("name") is not None else name)
            if external not in registry.allowed_external_volumes:
                _reject(f"external volume '{printable(external)}' is not allowed by the host registry")
            continue
        if volume.get("driver", "local") != "local":
            _reject(f"volume '{name}' must use the local driver")
        if _section(volume.get("driver_opts")):
            _reject(f"volume '{name}' must not set driver_opts (host path binding is not permitted)")


def select_long_running_services(default_config: Any, migration_service: str) -> list[str]:
    """Long-running services are default-profile services other than the migration service."""
    if not is_record(default_config) or not is_record(default_config.get("services")):
        _reject("default-profile Compose configuration has no services")
    services = sorted(name for name in default_config["services"] if name != migration_service)
    if not services:
        _reject("the Compose configuration defines no long-running services")
    return services


def select_health_services(requested: list[str], long_running: list[str]) -> list[str]:
    for service in requested:
        if service not in long_running:
            _reject(f"health service '{service}' is not a long-running default-profile service")
    return list(requested or long_running)


def is_root_user(user: Any) -> bool:
    """Empty, `root`, or UID 0 in any spelling, with or without a group."""
    name = to_text(user).strip(WHITESPACE).split(":", 1)[0]
    return name in ("", "root") or re.fullmatch(r"\+?0+", name) is not None


def is_loopback(host: Any) -> bool:
    value = to_text(host).lower().removeprefix("[").removesuffix("]")
    return value in ("::1", "localhost") or re.fullmatch(r"127\.[0-9]{1,3}\.[0-9]{1,3}\.[0-9]{1,3}", value) is not None


def images_override(component_services: Mapping[str, ReleaseImage]) -> dict[str, Any]:
    return {"services": {service: {"image": component_services[service].reference} for service in sorted(component_services)}}


def generations_override(generations: Mapping[str, str]) -> dict[str, Any]:
    return {"services": {service: {"labels": {GENERATION_LABEL: generations[service]}} for service in sorted(generations)}}
