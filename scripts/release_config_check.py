#!/usr/bin/env python3
"""GitHub Actions runner helper for release-config-check.yml.

It validates the caller's release configuration with the same code that
docker-publish.yml and vps-deploy.yml (runner and host) run later, so
misconfiguration fails on a pull request instead of at publish or deploy time.
It needs no credentials, registry, or VPS: the release manifest it checks
against uses deterministic placeholder digests, and Compose is rendered from the
caller's files plus a checked-in, non-secret stand-in for the host's stack.env.

Workflow inputs arrive as environment variables and are never evaluated as shell.
"""

from __future__ import annotations

import os
import re
import sys
import tempfile
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any, Protocol

sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))

from docker_publish import PreparedRelease, aggregate_release, create_component_result, validate_prepare_inputs  # noqa: E402
from toolkit_common import WHITESPACE, configure_stdio, dump_json, is_record, parse_json_strict, to_text, write_text  # noqa: E402
from vps_deploy.compose_policy import (  # noqa: E402
    RUNTIME_SECRET_TARGET, PolicyContext, images_override, prescan_compose_files, select_health_services, select_long_running_services,
    validate_merged_config,
)
from vps_deploy.config import validate_repository_file_path, validate_repository_json_path  # noqa: E402
from vps_deploy.contract import (  # noqa: E402
    Component, Release, fail, printable, sha256, validate_release_manifest, validate_request_against_manifest,
)
from vps_deploy.docker import DockerCompose, Project  # noqa: E402
from vps_deploy.health import assert_health_check_hosts  # noqa: E402
from vps_deploy.registry import SecretService, StackRegistry, assert_provenance, validate_registry  # noqa: E402
from vps_deploy_runner import prepare_bundle, read_workspace_file  # noqa: E402

_REGISTRY_BYTES = 64 * 1024
_COMPOSE_ENV_BYTES = 64 * 1024
# DEVOPS-007 fixes every instance's output directory to <root>/<application>/<environment>/<service>.
_SECRET_SOURCE = re.compile(r"/run/runtime-secrets/([a-z][a-z0-9-]{0,62})/([a-z][a-z0-9-]{0,62})/([a-z][a-z0-9-]{0,62})/current")
# Passed through to the deployment request unchanged when the workflow sets them.
_IDENTITY_INPUTS = (
    "ENVIRONMENT", "STACK_NAME", "CALLER_REPOSITORY", "CALLER_SHA", "CALLER_WORKFLOW_REF", "RUN_ID", "RUN_ATTEMPT", "ACTOR", "EVENT_NAME",
    "SERVER_URL", "TOOLKIT_REPOSITORY", "TOOLKIT_SHA",
)


class ComposeRenderer(Protocol):
    def config(self, project: Project, *, all_profiles: bool = False) -> Any: ...


@dataclass(frozen=True)
class DeploymentSummary:
    environment: str
    stack_name: str
    remote_deployment_path: str
    compose_files: list[str]
    component_services: list[tuple[str, str]]
    migration_service: str
    long_running_services: list[str]
    health_services: list[str]
    health_checks: list[str]
    secret_services: list[str]
    compose_env_file: str
    registry_checked: bool


@dataclass(frozen=True)
class ConfigurationSummary:
    images: list[dict[str, Any]]
    deployment: DeploymentSummary | None = None


def placeholder_digest(component: str) -> str:
    """A well-formed digest that cannot collide with a real image build."""
    return f"sha256:{sha256(f'devops-toolkit release-config-check placeholder {component}')}"


def _services(config: Any) -> dict[str, Any]:
    services = config.get("services") if is_record(config) else None
    return services if is_record(services) else {}


def derive_secret_services(config: Any, registry: StackRegistry) -> dict[str, SecretService]:
    """Stand in for the host's runtime-secret instances.

    The host derives each secret-bearing service's bind source from its
    runtime-secret instance, which a pull request cannot see. Check the rendered
    source against the fixed DEVOPS-007 layout instead (own service, one
    application/environment for the whole stack) and hand that source to the host
    policy for every remaining rule.
    """
    services = _services(config)
    resolved: dict[str, SecretService] = {}
    identity: tuple[str, str] | None = None
    for service, entry in registry.secret_services.items():
        definition = services.get(service)
        if not is_record(definition):
            fail("compose", f"registered secret-bearing service '{service}' is not defined by the Compose configuration")
        volumes = definition.get("volumes")
        mounts = [
            mount for mount in (volumes if isinstance(volumes, list) else [])
            if is_record(mount) and mount.get("target") == RUNTIME_SECRET_TARGET
        ]
        if len(mounts) != 1:
            fail("compose", f"service '{service}' must mount exactly its own runtime-secret generation at {RUNTIME_SECRET_TARGET}")
        source = to_text(mounts[0].get("source"))
        match = _SECRET_SOURCE.fullmatch(source)
        if match is None or match.group(3) != service:
            fail(
                "compose",
                f"service '{service}' mounts {RUNTIME_SECRET_TARGET} from '{printable(source)}'; "
                f"expected /run/runtime-secrets/<application>/<environment>/{service}/current",
            )
        current = (match.group(1), match.group(2))
        if identity not in (None, current):
            fail("compose", "all runtime-secret mounts of one stack must share an application and environment")
        identity = current
        resolved[service] = SecretService(entry.instance, source)
    return resolved


def _render_compose(
    compose: ComposeRenderer, request: Mapping[str, Any], component_services: Mapping[str, Component], env_text: str | None,
) -> tuple[Any, Any]:
    """Render with every profile and with the default profiles, in the host's staged release layout."""
    with tempfile.TemporaryDirectory(prefix="release-config-check-", dir=os.environ.get("RUNNER_TEMP") or None) as directory:
        files: list[str] = []
        for index, file in enumerate(request["composeFiles"], start=1):
            path = os.path.join(directory, f"compose-{index}{'.yaml' if file['path'].endswith('.yaml') else '.yml'}")
            write_text(path, file["content"], exclusive=True)
            files.append(path)
        override = os.path.join(directory, "images.override.json")
        write_text(override, f"{dump_json(images_override(component_services))}\n", exclusive=True)
        env_file = None
        if env_text is not None:
            os.mkdir(os.path.join(directory, "host"))
            env_file = os.path.join(directory, "host", "stack.env")
            write_text(env_file, env_text, exclusive=True)
        project = Project(request["stackName"], directory, [*files, override], env_file)
        return compose.config(project, all_profiles=True), compose.config(project)


def _placeholder_release(prepared: PreparedRelease) -> str:
    platforms = ",".join(prepared.normalized["platforms"])
    return aggregate_release(
        normalized=prepared.normalized,
        results=[
            create_component_result(
                component=image["component"], image=image["image"], digest=placeholder_digest(image["component"]), tag=prepared.tag,
                platforms=platforms, scan_enabled=False, sbom_enabled=False, provenance_enabled=False,
            )
            for image in prepared.normalized["images"]
        ],
        deployment_id=prepared.deployment_id,
        source_repository=prepared.source_repository,
        source_commit=prepared.source_commit,
        build_reference=prepared.build_reference,
    ).manifest_json


def _check_registry(workspace: str, path: str, request: Mapping[str, Any], release: Release) -> StackRegistry:
    validate_repository_json_path(path, "stack-registry-path")
    text = read_workspace_file(workspace, path, _REGISTRY_BYTES, "stack registry")
    try:
        document = parse_json_strict(text, "host stack registry")
    except ValueError as error:
        fail("configuration", f"host stack registry: {error}")
    registry = validate_registry(document, expected_stack=request["stackName"])
    if request["environment"] != registry.environment:
        fail("validation", "environment does not match the host stack registry")
    if request["remoteDeploymentPath"] != registry.deployment_path:
        fail("validation", "remote-deployment-path does not match the host stack registry")
    assert_provenance(registry, release)
    assert_health_check_hosts(request["healthChecks"], registry.health_check_hosts)
    return registry


def check_release_configuration(env: Mapping[str, str], workspace: str, *, compose: ComposeRenderer | None = None) -> ConfigurationSummary:
    """Validate the image configuration and, when deploy-config-path is set, the
    deployment request, the rendered Compose model, and the optional repository
    copy of the host stack registry. Raises on the first problem."""

    def setting(name: str) -> str:
        return env.get(name, "").strip(WHITESPACE)

    deploy_config_path = setting("DEPLOY_CONFIG_PATH")
    registry_path = setting("STACK_REGISTRY_PATH")
    compose_env_path = setting("COMPOSE_ENV_FILE")
    if not deploy_config_path and (registry_path or compose_env_path or setting("ENVIRONMENT") or setting("STACK_NAME")):
        raise ValueError("environment, stack-name, stack-registry-path, and compose-env-file require deploy-config-path")

    run_url = f"{env.get('SERVER_URL', 'https://github.com')}/{env.get('CALLER_REPOSITORY', '')}/actions/runs/{env.get('RUN_ID', '')}"
    prepare_inputs = {
        "DEPLOYMENT_ID": env.get("CALLER_SHA", ""), "DEFAULT_BUILD_REFERENCE": run_url, "ARTIFACT_RETENTION_DAYS": "1",
        **{name: env[name] for name in ("IMAGE_CONFIG_PATH", "PACKAGE_AUTH_COMPONENTS", "CALLER_REPOSITORY", "CALLER_SHA") if name in env},
    }
    prepared = validate_prepare_inputs(prepare_inputs, workspace)
    configured = prepared.normalized["images"]
    images = [{key: image[key] for key in ("component", "image", "dockerfile", "packageAuth")} for image in configured]
    if not deploy_config_path:
        return ConfigurationSummary(images)

    bundle = prepare_bundle({
        **{name: env[name] for name in _IDENTITY_INPUTS if name in env},
        "DEPLOYMENT_ID": prepared.deployment_id,
        "MANIFEST_JSON": _placeholder_release(prepared),
        "DEPLOY_CONFIG_PATH": deploy_config_path,
        "CALLER_WORKSPACE": workspace,
    })
    request = bundle["request"]
    release = validate_release_manifest(
        bundle["manifest"], deployment_id=request["deploymentId"], source_repository=request["workflow"]["repository"],
    )
    component_services = validate_request_against_manifest(request, release)
    registry = _check_registry(workspace, registry_path, request, release) if registry_path else None

    # Compose: the host's pre-parse, then a render with every profile and the digest override.
    env_text = None
    if compose_env_path:
        validate_repository_file_path(compose_env_path, "compose-env-file")
        env_text = read_workspace_file(workspace, compose_env_path, _COMPOSE_ENV_BYTES, "compose env file")
    prescan_compose_files(request["composeFiles"])
    renderer = compose or DockerCompose(temporary_root=tempfile.gettempdir())
    rendered, defaults = _render_compose(renderer, request, component_services, env_text)
    names = _services(rendered)
    for service in component_services:
        if service not in names:
            fail("compose", f"release component service '{service}' is not defined by the Compose configuration")
    migration_service = request["migrationService"]
    if migration_service and migration_service not in names:
        fail("compose", f"migration-service '{migration_service}' is not defined by the Compose configuration")
    long_running = select_long_running_services(defaults, migration_service)
    health_services = select_health_services(request["healthServices"], long_running)
    secret_services: dict[str, SecretService] = {}
    if registry:
        secret_services = derive_secret_services(rendered, registry)
        validate_merged_config(rendered, PolicyContext(component_services, secret_services, migration_service, registry))

    return ConfigurationSummary(images, DeploymentSummary(
        environment=request["environment"],
        stack_name=request["stackName"],
        remote_deployment_path=request["remoteDeploymentPath"],
        compose_files=[file["path"] for file in request["composeFiles"]],
        component_services=[
            (image["component"], request["componentServiceMap"].get(image["component"], image["component"])) for image in configured
        ],
        migration_service=migration_service,
        long_running_services=long_running,
        health_services=health_services,
        health_checks=[check["name"] for check in request["healthChecks"]],
        secret_services=list(secret_services),
        compose_env_file=compose_env_path,
        registry_checked=registry is not None,
    ))


def configuration_summary(summary: ConfigurationSummary) -> str:
    """Markdown job summary. Every value was validated against a restrictive pattern."""

    def listed(values: Iterable[str]) -> str:
        return ", ".join(f"`{value}`" for value in values) or "—"

    lines = ["### Release configuration check passed", "", "| Component | Image | Dockerfile | Package auth |", "| --- | --- | --- | --- |"]
    lines += [
        f"| {image['component']} | `{image['image']}` | `{image['dockerfile']}` | {'yes' if image['packageAuth'] else 'no'} |"
        for image in summary.images
    ]
    deployment = summary.deployment
    if deployment:
        rendering = f"rendered with `{deployment.compose_env_file}`" if deployment.compose_env_file else "rendered without an env file"
        services = ", ".join(
            f"`{service}`" if component == service else f"`{component}` → `{service}`" for component, service in deployment.component_services
        )
        lines += [
            "",
            f"Deployment of stack `{deployment.stack_name}` to `{deployment.environment}` at `{deployment.remote_deployment_path}`:",
            "",
            f"- Compose files: {listed(deployment.compose_files)} ({rendering})",
            f"- Release services: {services}",
            f"- Migration service: {f'`{deployment.migration_service}`' if deployment.migration_service else 'none'}",
            f"- Long-running services: {listed(deployment.long_running_services)}",
            f"- Health services: {listed(deployment.health_services)}",
            f"- Health checks: {listed(deployment.health_checks)}",
            "- Host stack registry copy: checked, including the Compose policy; "
            f"runtime-secret mounts: {listed(deployment.secret_services)}"
            if deployment.registry_checked
            else "- Host stack registry copy: not provided, so the Compose policy was not checked",
        ]
    lines += [
        "",
        "No image was built or pushed and nothing was deployed. The host re-validates everything at deploy time against its own registry, "
        "stack.env, and runtime-secret instances.",
        "",
    ]
    return "\n".join(lines)


def main(env: Mapping[str, str]) -> int:
    configure_stdio()
    try:
        workspace = env.get("CALLER_WORKSPACE") or env.get("GITHUB_WORKSPACE") or os.getcwd()
        summary = check_release_configuration(env, workspace)
        if env.get("GITHUB_STEP_SUMMARY"):
            write_text(env["GITHUB_STEP_SUMMARY"], configuration_summary(summary), append=True)
    except Exception as error:  # noqa: BLE001 - report one line, never a traceback
        print(f"release-config-check: {error}", file=sys.stderr)
        return 1
    stack = f", stack {summary.deployment.stack_name}" if summary.deployment else ""
    print(f"Release configuration is valid: {len(summary.images)} image(s){stack}.")
    return 0


if __name__ == "__main__":
    sys.exit(main(dict(os.environ)))
