from __future__ import annotations

import json
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

import pytest
import yaml

from helpers.support import SCRIPTS, helper_environment, write_file
from helpers.vps_deploy_fixtures import commit, repository
from release_config_check import ConfigurationSummary, check_release_configuration, configuration_summary, placeholder_digest
from vps_deploy.contract import DeployError
from vps_deploy.docker import DockerCompose, Project

IMAGES = {
    "schemaVersion": 1,
    "images": [
        {"component": "webapi", "image": "docker.io/example/backend-webapi", "dockerfile": "src/WebAPI/Dockerfile"},
        {"component": "migrator", "image": "docker.io/example/backend-migrator", "dockerfile": "src/Migrator/Dockerfile"},
    ],
}
DEPLOY_CONFIG = {
    "version": 1,
    "composeFiles": ["deploy/compose.production.yml"],
    "remoteDeploymentPath": "/srv/example-backend/production",
    "componentServiceMap": {"migrator": "database-migrator"},
    "migrationService": "database-migrator",
    "healthServices": ["webapi"],
    "healthChecks": [{"name": "webapi", "url": "http://127.0.0.1:8080/health"}],
}
REGISTRY = {
    "version": 1,
    "stackName": "example-backend-production",
    "environment": "production",
    "deploymentPath": "/srv/example-backend/production",
    "allowedSourceRepositories": [repository],
    "allowedImageRepositories": ["docker.io/example/"],
    "runtimeSecrets": {
        "services": {"webapi": {"instance": "exb-prd-api"}, "database-migrator": {"instance": "exb-prd-mig", "startAtBoot": False}},
    },
}
SECRET_PATH = "${RUNTIME_SECRETS_ROOT:-/run/runtime-secrets}/${RUNTIME_SECRETS_APPLICATION:?required}/${RUNTIME_SECRETS_ENVIRONMENT:?required}"


def secret_mount(service: str) -> str:
    return f"""
      - type: bind
        source: {SECRET_PATH}/{service}/current
        target: /run/secrets/app
        read_only: true
        bind:
          create_host_path: false"""


COMPOSE = f"""services:
  database-migrator:
    image: release-component
    profiles: ["migration"]
    restart: "no"
    security_opt: ["no-new-privileges:true"]
    volumes:{secret_mount("database-migrator")}
  webapi:
    image: release-component
    restart: "no"
    security_opt: ["no-new-privileges:true"]
    ports:
      - "127.0.0.1:8080:8080"
    volumes:{secret_mount("webapi")}
"""
STACK_ENV = "RUNTIME_SECRETS_APPLICATION=example-backend\nRUNTIME_SECRETS_ENVIRONMENT=prd\n"


def compose_with(old: str, new: str) -> dict[str, str]:
    assert COMPOSE.count(old) >= 1
    return {"compose": COMPOSE.replace(old, new, 1)}


def workspace(directory: Path, **files: Any) -> Path:
    for path in ("src/WebAPI/Dockerfile", "src/Migrator/Dockerfile"):
        write_file(directory, path, "FROM scratch\n")
    write_file(directory, "deploy/compose.production.yml", files.get("compose", COMPOSE))
    write_file(directory, "deploy/stack.env.example", STACK_ENV)
    write_file(directory, ".github/docker-images.json", json.dumps(files.get("images", IMAGES)))
    write_file(directory, ".github/vps-deploy.production.json", json.dumps({**DEPLOY_CONFIG, **files.get("deploy", {})}))
    write_file(directory, "deploy/vps-deploy-stack.production.json", json.dumps({**REGISTRY, **files.get("registry", {})}))
    return directory


def environment(**overrides: str) -> dict[str, str]:
    return {
        "IMAGE_CONFIG_PATH": ".github/docker-images.json", "PACKAGE_AUTH_COMPONENTS": "webapi\nmigrator",
        "DEPLOY_CONFIG_PATH": ".github/vps-deploy.production.json", "ENVIRONMENT": "production", "STACK_NAME": "example-backend-production",
        "STACK_REGISTRY_PATH": "deploy/vps-deploy-stack.production.json", "COMPOSE_ENV_FILE": "deploy/stack.env.example",
        "CALLER_REPOSITORY": repository, "CALLER_SHA": commit, "CALLER_WORKFLOW_REF": f"{repository}/.github/workflows/ci.yml@refs/pull/7/merge",
        "RUN_ID": "42", "RUN_ATTEMPT": "1", "ACTOR": "octocat", "EVENT_NAME": "pull_request", "SERVER_URL": "https://github.com",
        "TOOLKIT_REPOSITORY": "example/devops-toolkit", "TOOLKIT_SHA": commit,
        **overrides,
    }


class FakeCompose:
    """Minimal stand-in for `docker compose config --format json`: variable
    interpolation from the env file, file merging, long-syntax ports, and profile
    selection. The real CLI is exercised by the Linux-only tests below."""

    def __init__(self) -> None:
        self.projects: list[tuple[Project, bool, str | None]] = []

    def config(self, project: Project, *, all_profiles: bool = False) -> Any:
        env_text = Path(project.env_file).read_text("utf-8") if project.env_file else None
        self.projects.append((project, all_profiles, env_text))
        variables = dict(line.split("=", 1) for line in (env_text or "").splitlines() if "=" in line)

        def interpolate(match: re.Match[str]) -> str:
            name, kind, word = match.groups()
            if variables.get(name):
                return variables[name]
            if kind == "?":
                raise DeployError("compose", f"docker compose config rejected the configuration: required variable {name} is missing a value: {word}")
            return word or ""

        services: dict[str, dict[str, Any]] = {}
        for file in project.files:
            text = re.sub(r"\$\{([A-Z_]+)(?::([-?])([^}]*))?\}", interpolate, Path(file).read_text("utf-8"))
            for name, definition in yaml.safe_load(text).get("services", {}).items():
                services[name] = {**services.get(name, {}), **definition}
        for definition in services.values():
            ports = [str(port).split(":") for port in definition.get("ports", [])]
            if ports:
                definition["ports"] = [{"host_ip": host, "published": published, "target": int(target)} for host, published, target in ports]
        return {
            "name": project.name, "services": {name: value for name, value in services.items() if all_profiles or "profiles" not in value},
        }


def check(directory: Path, env: dict[str, str] | None = None, fake: FakeCompose | None = None, **files: Any) -> ConfigurationSummary:
    return check_release_configuration(env or environment(), str(workspace(directory, **files)), compose=fake or FakeCompose())


def test_validates_images_the_request_the_registry_copy_and_the_compose_policy_without_credentials(tmp_path: Path) -> None:
    summary = check(tmp_path)
    assert summary.images == [
        {
            "component": "webapi", "image": "docker.io/example/backend-webapi", "dockerfile": "src/WebAPI/Dockerfile", "packageAuth": True,
        },
        {
            "component": "migrator", "image": "docker.io/example/backend-migrator", "dockerfile": "src/Migrator/Dockerfile", "packageAuth": True,
        },
    ]
    deployment = summary.deployment
    assert deployment is not None
    assert (deployment.environment, deployment.stack_name) == ("production", "example-backend-production")
    assert deployment.compose_files == ["deploy/compose.production.yml"]
    assert deployment.component_services == [("webapi", "webapi"), ("migrator", "database-migrator")]
    assert deployment.migration_service == "database-migrator"
    assert deployment.long_running_services == deployment.health_services == deployment.health_checks == ["webapi"]
    assert deployment.secret_services == ["webapi", "database-migrator"]
    assert deployment.compose_env_file == "deploy/stack.env.example"
    assert deployment.registry_checked is True


def test_renders_like_the_host(tmp_path: Path) -> None:
    fake = FakeCompose()
    check(tmp_path, fake=fake)
    assert [all_profiles for _, all_profiles, _ in fake.projects] == [True, False]
    project, _, env_text = fake.projects[0]
    assert project.name == "example-backend-production"
    assert [Path(file).relative_to(project.directory).as_posix() for file in project.files] == ["compose-1.yml", "images.override.json"]
    assert env_text == STACK_ENV
    assert not Path(project.directory).exists()


def test_checks_only_the_image_configuration_when_no_deployment_configuration_is_given(tmp_path: Path) -> None:
    fake = FakeCompose()
    env = environment(DEPLOY_CONFIG_PATH="", ENVIRONMENT="", STACK_NAME="", STACK_REGISTRY_PATH="", COMPOSE_ENV_FILE="")
    summary = check(tmp_path, env, fake)
    assert summary.deployment is None
    assert fake.projects == []
    assert "Deployment of stack" not in configuration_summary(summary)


HARDENED_WEBAPI = '    restart: "no"\n    security_opt: ["no-new-privileges:true"]\n    ports:'


def test_renders_compose_but_skips_the_registry_dependent_policy_without_a_registry_copy(tmp_path: Path) -> None:
    summary = check(tmp_path, environment(STACK_REGISTRY_PATH=""), **compose_with(HARDENED_WEBAPI, "    privileged: true\n    ports:"))
    assert summary.deployment is not None
    assert (summary.deployment.registry_checked, summary.deployment.secret_services) == (False, [])
    assert summary.deployment.long_running_services == ["webapi"]
    assert "the Compose policy was not checked" in configuration_summary(summary)


def test_uses_well_formed_placeholder_digests_that_differ_per_component() -> None:
    assert re.fullmatch("sha256:[0-9a-f]{64}", placeholder_digest("webapi"))
    assert placeholder_digest("webapi") != placeholder_digest("migrator")


def test_summarizes_what_was_checked_and_states_that_nothing_was_published(tmp_path: Path) -> None:
    text = configuration_summary(check(tmp_path))
    for expected in (
        "| webapi | `docker.io/example/backend-webapi` | `src/WebAPI/Dockerfile` | yes |", "`migrator` → `database-migrator`",
        "(rendered with `deploy/stack.env.example`)",
        "including the Compose policy; runtime-secret mounts: `webapi`, `database-migrator`", "No image was built or pushed",
    ):
        assert expected in text


def single_image(**overrides: str) -> dict[str, Any]:
    image = {"component": "webapi", "image": "docker.io/example/webapi", "dockerfile": "src/WebAPI/Dockerfile", **overrides}
    return {"images": {"schemaVersion": 1, "images": [image]}}


WEBAPI = "  webapi:\n"


@pytest.mark.parametrize(("overrides", "files", "message"), [
    pytest.param({"DEPLOY_CONFIG_PATH": ""}, {}, "require deploy-config-path", id="deployment inputs without a configuration file"),
    pytest.param({"PACKAGE_AUTH_COMPONENTS": "worker"}, {}, "unknown component 'worker'", id="unknown package-auth component"),
    pytest.param({}, single_image(dockerfile="src/Missing/Dockerfile"), "dockerfile", id="missing Dockerfile"),
    pytest.param({}, single_image(image="docker.io/example/webapi:latest"), "untagged", id="tagged image"),
    pytest.param({"STACK_NAME": ""}, {}, "stack", id="missing stack name"),
    pytest.param({"ENVIRONMENT": ""}, {}, "environment", id="missing environment"),
    pytest.param({}, {"deploy": {"migrationService": "worker"}}, "release component", id="migration service is not a component"),
    pytest.param({}, {"deploy": {"componentServiceMap": {"jobs": "jobs"}}}, "unknown component 'jobs'", id="unknown mapped component"),
    pytest.param({}, {"deploy": {"stackName": "x"}}, "unknown field", id="unknown deployment configuration field"),
    pytest.param({}, {"registry": {"stackName": "other-stack"}}, "stackName does not match", id="registry for another stack"),
    pytest.param(
        {}, {"registry": {"environment": "staging"}}, "environment does not match the host stack registry", id="registry for another environment",
    ),
    pytest.param(
        {}, {"registry": {"deploymentPath": "/srv/other/production"}}, "remote-deployment-path does not match", id="another deployment path",
    ),
    pytest.param(
        {}, {"registry": {"allowedSourceRepositories": ["someone/else"]}}, "source_repository is not authorized", id="unauthorized source",
    ),
    pytest.param(
        {}, {"registry": {"allowedImageRepositories": ["docker.io/other/"]}}, "image repository is not authorized", id="unauthorized namespace",
    ),
    pytest.param(
        {}, {"deploy": {"healthChecks": [{"name": "webapi", "url": "http://10.0.0.5:8080/health"}]}}, "does not allow",
        id="health check host the registry does not allow",
    ),
    pytest.param({}, {"registry": {"version": 2}}, "version must be 1", id="invalid registry document"),
    pytest.param({"STACK_REGISTRY_PATH": "../stack.json"}, {}, "stack-registry-path", id="registry path outside the repository"),
    pytest.param({"COMPOSE_ENV_FILE": "../stack.env"}, {}, "compose-env-file", id="env file outside the repository"),
    pytest.param(
        {"COMPOSE_ENV_FILE": "deploy/missing.env"}, {}, r"compose env file 'deploy/missing\.env' does not exist", id="missing env file",
    ),
    pytest.param({"COMPOSE_ENV_FILE": ""}, {}, "required variable", id="host values the env file lacks"),
    pytest.param({}, {"compose": f"include: [other.yml]\n{COMPOSE}"}, "include", id="Compose include"),
    pytest.param({}, compose_with(WEBAPI, f"{WEBAPI}    env_file: app.env\n"), "env_file", id="service env_file"),
    # The digest override itself defines every release service, as on the host, so a
    # renamed service surfaces through the registry's secret-mount rule.
    pytest.param(
        {}, compose_with(WEBAPI, "  api:\n"), "service 'webapi' must mount exactly its own runtime-secret generation", id="renamed service",
    ),
    pytest.param(
        {}, {"deploy": {"healthServices": ["worker"]}}, "health service 'worker' is not a long-running", id="health service is not long-running",
    ),
    pytest.param({}, compose_with(WEBAPI, f"{WEBAPI}    privileged: true\n"), "must not be privileged", id="privileged service"),
    pytest.param({}, compose_with("127.0.0.1:8080:8080", "0.0.0.0:8080:8080"), "non-loopback", id="public port"),
    pytest.param({}, {"compose": f"{COMPOSE}  redis:\n    image: redis:7\n"}, "pinned by sha256", id="mutable infrastructure image"),
    pytest.param(
        {},
        compose_with(WEBAPI, f"{WEBAPI}    depends_on:\n      database-migrator:\n        condition: service_completed_successfully\n"),
        "depends on migration-service", id="long-running service that starts the migrator",
    ),
    pytest.param(
        {}, compose_with(HARDENED_WEBAPI, HARDENED_WEBAPI.replace('"no"', "unless-stopped")), 'restart: "no"', id="secret service restart policy",
    ),
    pytest.param(
        {}, compose_with("/webapi/current", "/consumer/current"),
        "expected /run/runtime-secrets/<application>/<environment>/webapi/current", id="another service's generation",
    ),
    pytest.param(
        {}, compose_with(f"{SECRET_PATH}/webapi", "/run/runtime-secrets/other-app/prd/webapi"), "share an application and environment",
        id="secret mounts from different applications",
    ),
    pytest.param(
        {}, compose_with(f"    volumes:{secret_mount('webapi')}", ""), "must mount exactly its own runtime-secret generation",
        id="registered secret service without its mount",
    ),
])
def test_rejects_invalid_release_configuration(tmp_path: Path, overrides: dict[str, str], files: dict[str, Any], message: str) -> None:
    with pytest.raises((DeployError, ValueError), match=message):
        check(tmp_path, environment(**overrides), **files)


# --- real Docker Compose CLI ---


def _compose_available() -> bool:
    if sys.platform != "linux" or shutil.which("docker") is None:
        return False
    return subprocess.run(["docker", "compose", "version"], capture_output=True, check=False).returncode == 0


needs_compose = pytest.mark.skipif(not _compose_available(), reason="needs Linux with the Docker Compose CLI")


@needs_compose
def test_renders_and_policy_checks_the_fixture_exactly_as_the_host_would(tmp_path: Path) -> None:
    compose = DockerCompose(temporary_root=tempfile.gettempdir())
    summary = check_release_configuration(environment(), str(workspace(tmp_path)), compose=compose)
    assert summary.deployment is not None
    assert summary.deployment.long_running_services == ["webapi"]
    assert summary.deployment.secret_services == ["webapi", "database-migrator"]


@needs_compose
def test_reports_a_compose_interpolation_failure_from_the_cli(tmp_path: Path) -> None:
    result = subprocess.run(
        [sys.executable, "-I", str(SCRIPTS / "release_config_check.py")], capture_output=True, encoding="utf-8", check=False, timeout=60,
        env=helper_environment(**environment(COMPOSE_ENV_FILE=""), CALLER_WORKSPACE=str(workspace(tmp_path))),
    )
    assert result.returncode == 1
    assert "docker compose config rejected the configuration" in result.stderr
