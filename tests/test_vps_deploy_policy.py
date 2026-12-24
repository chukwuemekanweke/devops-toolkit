from __future__ import annotations

import json
from typing import Any

import pytest

from helpers.vps_deploy_fixtures import commit, digest, manifest_object
from vps_deploy.compose_policy import (
    GENERATION_LABEL, PolicyContext, generations_override, images_override, is_loopback, is_root_user, prescan_compose_files,
    select_health_services, select_long_running_services, validate_merged_config,
)
from vps_deploy.contract import Component, DeployError, validate_release_manifest
from vps_deploy.registry import RegisteredSecret, SecretService, StackRegistry, assert_provenance, resolve_secret_services, validate_registry

WEBAPI = Component("webapi", "docker.io/example/backend-webapi", digest("a"))
MIGRATOR = Component("migrator", "docker.io/example/backend-migrator", digest("b"))
SECRET_SOURCE = "/run/runtime-secrets/example-backend/prd/webapi/current"
MIGRATOR_SOURCE = "/run/runtime-secrets/example-backend/prd/database-migrator/current"


def registry(**overrides: Any) -> StackRegistry:
    return validate_registry({
        "version": 1,
        "stackName": "example-backend-production",
        "environment": "production",
        "deploymentPath": "/srv/example-backend/production",
        "allowedSourceRepositories": ["example/backend"],
        "allowedImageRepositories": ["docker.io/example/"],
        "runtimeSecrets": {
            "services": {"webapi": {"instance": "exb-prd-api"}, "database-migrator": {"instance": "exb-prd-mig", "startAtBoot": False}},
        },
        "publicPorts": [443],
        "allowedBindSources": ["/etc/example-backend/"],
        "allowedExternalNetworks": ["edge-proxy"],
        **overrides,
    })


def secret_mount(source: str = SECRET_SOURCE, **overrides: Any) -> dict[str, Any]:
    return {"type": "bind", "source": source, "target": "/run/secrets/app", "read_only": True, "bind": {"create_host_path": False}, **overrides}


def bind(source: str, *, read_only: bool = True) -> dict[str, Any]:
    return {"volumes": [{"type": "bind", "source": source, "target": "/mounted", "read_only": read_only}]}


def config(services: dict[str, dict[str, Any]] | None = None, **extra: Any) -> dict[str, Any]:
    hardened = {"user": "10001", "restart": "no", "security_opt": ["no-new-privileges:true"]}
    base: dict[str, dict[str, Any]] = {
        "webapi": {
            **hardened, "image": WEBAPI.reference,
            "volumes": [secret_mount(), {"type": "volume", "source": "data", "target": "/data"}],
            "ports": [{"target": 8080, "published": "18080", "host_ip": "127.0.0.1"}],
            "depends_on": {"postgres": {"condition": "service_healthy"}},
        },
        "database-migrator": {**hardened, "image": MIGRATOR.reference, "volumes": [secret_mount(MIGRATOR_SOURCE)]},
        "postgres": {
            "image": f"postgres:17.2@{digest('c')}", "volumes": [{"type": "volume", "source": "pg", "target": "/var/lib/postgresql/data"}],
        },
    }
    for name, value in (services or {}).items():
        base[name] = {**base.get(name, {}), **value}
    return {"services": base, "volumes": {"data": {"name": "x_data"}, "pg": {"name": "x_pg"}}, **extra}


def context(secret_services: dict[str, SecretService] | None = None) -> PolicyContext:
    bound = {"webapi": SecretService("exb-prd-api", SECRET_SOURCE), "database-migrator": SecretService("exb-prd-mig", MIGRATOR_SOURCE)}
    return PolicyContext(
        component_services={"webapi": WEBAPI, "database-migrator": MIGRATOR},
        secret_services=bound if secret_services is None else secret_services,
        migration_service="database-migrator",
        registry=registry(),
    )


def test_accepts_an_isolated_digest_pinned_secret_mounting_stack() -> None:
    validate_merged_config(config(), context())


@pytest.mark.parametrize(("service", "overrides", "message"), [
    pytest.param("webapi", {"image": "docker.io/example/backend-webapi:latest"}, "release digest", id="mutable component image"),
    pytest.param("postgres", {"image": "postgres:17"}, "pinned by sha256", id="mutable infrastructure image"),
    pytest.param("postgres", {"privileged": True}, "privileged", id="privileged container"),
    pytest.param("postgres", {"network_mode": "host"}, "network_mode", id="host network"),
    pytest.param("postgres", {"pid": "host"}, "namespace", id="host pid"),
    pytest.param("postgres", {"network_mode": "container:other-stack-db-1"}, "network_mode", id="other container network"),
    pytest.param("postgres", {"container_name": "db"}, "container_name", id="container_name"),
    pytest.param("postgres", bind("/var/run/docker.sock"), "Docker socket|does not allow", id="docker socket"),
    pytest.param("postgres", bind("/"), "does not allow", id="host root bind"),
    pytest.param("postgres", bind("/etc/example-backend/../shadow"), "does not allow|normalized", id="traversal out of an allowed bind"),
    pytest.param("postgres", bind("/etc/example-backend/pg.conf", read_only=False), "read-only", id="writable allowed bind"),
    pytest.param("postgres", {"volumes": [secret_mount()]}, "other than its own|do not belong", id="another service's secrets"),
    pytest.param(
        "webapi", {"volumes": [secret_mount("/run/runtime-secrets/other/prd/webapi/current")]}, "other than its own", id="another stack's secrets",
    ),
    pytest.param("webapi", {"volumes": [secret_mount(read_only=False)]}, "read-only", id="writable secret mount"),
    pytest.param("webapi", {"volumes": [secret_mount(bind={})]}, "create_host_path", id="host path creation"),
    pytest.param("webapi", {"volumes": []}, "exactly its own", id="missing secret mount"),
    pytest.param("webapi", {"restart": "unless-stopped"}, 'restart: "no"', id="secret service restart policy"),
    pytest.param("webapi", {"security_opt": []}, "no-new-privileges", id="secret service without no-new-privileges"),
    pytest.param("webapi", {"ports": [{"target": 8080, "published": "8080"}]}, "non-loopback", id="public port"),
    pytest.param("postgres", {"cap_add": ["SYS_ADMIN"]}, "capability", id="capability"),
    pytest.param("postgres", {"security_opt": ["seccomp=unconfined"]}, "security profile", id="seccomp disabled"),
    pytest.param("postgres", {"devices": ["/dev/sda:/dev/sda"]}, "devices", id="devices"),
    pytest.param("postgres", {"volumes_from": ["other"]}, "volumes_from", id="volumes_from"),
    pytest.param(
        "webapi", {"depends_on": {"database-migrator": {"condition": "service_completed_successfully"}}}, "depends on migration-service",
        id="dependency on migration",
    ),
    pytest.param("database-migrator", {"restart": "always"}, 'restart-forever|restart: "no"', id="looping migrator"),
])
def test_rejects_unsafe_services(service: str, overrides: dict[str, Any], message: str) -> None:
    with pytest.raises(DeployError, match=message):
        validate_merged_config(config({service: overrides}), context())


def test_rejects_a_restart_forever_migrator_that_holds_no_runtime_secrets() -> None:
    overrides = {"database-migrator": {"restart": "unless-stopped", "volumes": []}}
    with pytest.raises(DeployError, match="restart-forever"):
        validate_merged_config(config(overrides), context({"webapi": SecretService("exb-prd-api", SECRET_SOURCE)}))


def test_allows_registry_approved_ports_binds_and_external_networks_only() -> None:
    validate_merged_config(config({"webapi": {"ports": [{"target": 8443, "published": "443"}]}}), context())
    validate_merged_config(config({"postgres": bind("/etc/example-backend/init")}), context())
    validate_merged_config(config(networks={"edge": {"name": "edge-proxy", "external": True}}), context())
    with pytest.raises(DeployError, match="external network"):
        validate_merged_config(config(networks={"edge": {"name": "other-stack_default", "external": True}}), context())
    with pytest.raises(DeployError, match="external volume"):
        validate_merged_config(config(volumes={"stolen": {"name": "other_pg", "external": True}}), context())
    with pytest.raises(DeployError, match="driver_opts"):
        validate_merged_config(config(volumes={"hostdir": {"driver_opts": {"type": "none", "o": "bind", "device": "/"}}}), context())


def test_requires_every_component_secret_and_migration_service_to_exist() -> None:
    model = config()
    del model["services"]["webapi"]
    with pytest.raises(DeployError, match="webapi"):
        validate_merged_config(model, context())


def prescan(content: str) -> None:
    prescan_compose_files([{"path": "a.yml", "content": content}])


@pytest.mark.parametrize(("content", "message"), [
    ("include:\n  - /etc/other.yml\n", "include"),
    ("services:\n  x:\n    env_file: /root/.ssh/id_rsa\n", "env_file"),
    ("services:\n  x:\n    extends:\n      file: ../../other.yml\n      service: y\n", "extends"),
    ("configs:\n  c:\n    file: /etc/shadow\n", "host file"),
    ("services:\n  x: {}\n  x: {}\n", "invalid YAML"),
    ("- list\n", "mapping"),
    # Compose resolves merge keys, so a host file reference must not hide behind an anchor.
    ("x-a: &a\n  env_file: /etc/shadow\nservices:\n  x:\n    <<: *a\n", "env_file"),
    ("x-a: &a\n  include: [/etc/other.yml]\n<<: *a\n", "include"),
])
def test_prescan_rejects_host_file_references_and_ambiguous_yaml(content: str, message: str) -> None:
    with pytest.raises(DeployError, match=message):
        prescan(content)


def test_prescan_accepts_plain_services() -> None:
    prescan("services:\n  x:\n    image: a\n")


def test_selects_long_running_and_health_services() -> None:
    long_running = select_long_running_services({"services": {"webapi": {}, "postgres": {}, "database-migrator": {}}}, "database-migrator")
    assert long_running == ["postgres", "webapi"]
    assert select_health_services([], long_running) == long_running
    with pytest.raises(DeployError, match="long-running"):
        select_health_services(["database-migrator"], long_running)


def test_generates_overrides() -> None:
    assert images_override({"webapi": WEBAPI}) == {"services": {"webapi": {"image": WEBAPI.reference}}}
    generation = "gen-20261122T000000Z-aaaaaaaa"
    assert generations_override({"webapi": generation}) == {"services": {"webapi": {"labels": {GENERATION_LABEL: generation}}}}


@pytest.mark.parametrize(("user", "root"), [
    ("", True), (None, True), ("0:0", True), ("root", True), (0, True), ("00", True), ("10001:10001", False), (10001, False), ("app", False),
])
def test_detects_root_users(user: Any, root: bool) -> None:
    assert is_root_user(user) is root


@pytest.mark.parametrize(("host", "loopback"), [("127.0.0.1", True), ("[::1]", True), ("::1", True), ("0.0.0.0", False), ("", False)])
def test_detects_loopback_addresses(host: str, loopback: bool) -> None:
    assert is_loopback(host) is loopback


# --- host stack registry ---


def test_normalizes_a_valid_registry() -> None:
    value = registry()
    assert value.secret_services["database-migrator"] == RegisteredSecret("exb-prd-mig", start_at_boot=False)
    assert "127.0.0.1" in value.health_check_hosts


@pytest.mark.parametrize(("overrides", "message"), [
    pytest.param({"deploymentPath": "/etc/app/prod"}, "reserved", id="system deployment path"),
    pytest.param({"deploymentPath": "/run/runtime-secrets/app"}, "reserved", id="runtime secret deployment path"),
    pytest.param({"allowedBindSources": ["/srv/"]}, "protected", id="shallow bind source"),
    pytest.param({"allowedBindSources": ["/etc/ssh/"]}, "protected", id="ssh bind source"),
    pytest.param({"allowedBindSources": ["/var/lib/docker/volumes/"]}, "protected", id="docker bind source"),
    pytest.param({"allowedBindSources": ["/srv/example-backend/production/"]}, "overlaps", id="state bind source"),
    pytest.param({"allowedCapabilities": ["SYS_ADMIN"]}, "not permitted", id="dangerous capability"),
    pytest.param({"allowedImageRepositories": ["ghcr.io/example/"]}, r"docker\.io", id="foreign image registry"),
    pytest.param({"runtimeSecrets": {"services": {"a": {"instance": "x"}, "b": {"instance": "x"}}}}, "unique", id="duplicate instances"),
    pytest.param({"command": "id"}, "unknown field", id="unknown field"),
    pytest.param({"version": True}, "version must be 1", id="boolean version"),
    pytest.param({"publicPorts": [True]}, "port numbers", id="boolean port"),
])
def test_rejects_invalid_registries(overrides: dict[str, Any], message: str) -> None:
    with pytest.raises(DeployError, match=message):
        registry(**overrides)


def test_enforces_source_repository_and_image_namespace_provenance() -> None:
    release = validate_release_manifest(json.dumps(manifest_object()), deployment_id=commit)
    assert_provenance(registry(), release)
    with pytest.raises(DeployError, match="source_repository"):
        assert_provenance(registry(allowedSourceRepositories=["example/frontend"]), release)
    with pytest.raises(DeployError, match="image repository"):
        assert_provenance(registry(allowedImageRepositories=["docker.io/other/"]), release)


def test_binds_each_secret_service_to_its_own_instance() -> None:
    instances: dict[str, dict[str, Any]] = {
        identifier: {
            "service": service, "application": "example-backend", "environment": "prd",
            "outputDirectory": f"/run/runtime-secrets/example-backend/prd/{service}",
        }
        for identifier, service in (("exb-prd-api", "webapi"), ("exb-prd-mig", "database-migrator"))
    }
    assert resolve_secret_services(registry(), instances.__getitem__)["webapi"].bind_source == SECRET_SOURCE
    instances["exb-prd-mig"]["service"] = "webapi"
    with pytest.raises(DeployError, match="belongs to service"):
        resolve_secret_services(registry(), instances.__getitem__)
