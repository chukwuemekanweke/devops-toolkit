from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from helpers.support import ROOT, contains, symlink_or_skip, write_file
from helpers.vps_deploy_fixtures import commit, manifest_object, repository
from vps_deploy.config import FILE_OWNED_INPUTS, apply_deploy_config, deployment_settings_from_config, validate_repository_json_path
from vps_deploy.contract import DeployError
from vps_deploy_runner import prepare_bundle, validate_inputs

CONFIG_PATH = ".github/vps-deploy.production.json"


def config(**overrides: Any) -> str:
    value = {
        "version": 1,
        "composeFiles": ["deploy/compose.yml"],
        "remoteDeploymentPath": "/srv/example-backend/production",
        "componentServiceMap": {"migrator": "database-migrator"},
        "migrationService": "database-migrator",
        "migrationTimeoutSeconds": 900,
        "healthServices": ["webapi"],
        "healthChecks": [{"name": "api", "url": "http://127.0.0.1:8080/health", "expectedStatus": [200, 204]}],
        "healthTimeoutSeconds": 120,
        "rollbackOnHealthFailure": False,
        **overrides,
    }
    return json.dumps(value)


def workspace(root: Path, text: str | None = None) -> Path:
    write_file(root, "deploy/compose.yml", "services:\n  webapi:\n    image: placeholder\n")
    write_file(root, CONFIG_PATH, config() if text is None else text)
    return root


def environment(directory: Path, **overrides: str) -> dict[str, str]:
    """Identity, transport, manifest, and run inputs only: every topology input is left unset."""
    return {
        "ENVIRONMENT": "production", "DEPLOYMENT_ID": commit, "STACK_NAME": "example-backend-production",
        "MANIFEST_JSON": json.dumps(manifest_object()), "MANIFEST_ARTIFACT": "", "SSH_PORT": "22", "DEPLOY_CONFIG_PATH": CONFIG_PATH,
        "CALLER_WORKSPACE": str(directory), "CALLER_REPOSITORY": repository, "CALLER_SHA": commit,
        "CALLER_WORKFLOW_REF": "example/backend/.github/workflows/ci.yml@refs/heads/main",
        "RUN_ID": "42", "RUN_ATTEMPT": "1", "ACTOR": "octocat", "EVENT_NAME": "push", "SERVER_URL": "https://github.com",
        "TOOLKIT_REPOSITORY": "example/devops-toolkit", "TOOLKIT_SHA": commit,
        **overrides,
    }


SETTINGS = {
    "COMPOSE_FILES": "deploy/compose.yml",
    "REMOTE_DEPLOYMENT_PATH": "/srv/example-backend/production",
    "COMPONENT_SERVICE_MAP": '{"migrator":"database-migrator"}',
    "MIGRATION_SERVICE": "database-migrator",
    "MIGRATION_TIMEOUT_SECONDS": "900",
    "HEALTH_SERVICES": "webapi",
    "HEALTH_CHECKS": '[{"name":"api","url":"http://127.0.0.1:8080/health","expectedStatus":[200,204]}]',
    "HEALTH_TIMEOUT_SECONDS": "120",
    "ROLLBACK_ON_HEALTH_FAILURE": "false",
}


def test_translates_every_field_into_the_inline_input_it_replaces() -> None:
    assert deployment_settings_from_config(config()) == SETTINGS


def test_gives_omitted_optional_fields_the_inline_input_defaults() -> None:
    minimal = deployment_settings_from_config(json.dumps({"version": 1, "composeFiles": ["a.yml"], "remoteDeploymentPath": "/srv/a/b"}))
    assert minimal == {**FILE_OWNED_INPUTS, "COMPOSE_FILES": "a.yml", "REMOTE_DEPLOYMENT_PATH": "/srv/a/b"}


def test_validates_the_file_with_the_same_rules_as_the_inline_inputs(tmp_path: Path) -> None:
    env = environment(workspace(tmp_path))
    inputs = validate_inputs(env)
    assert inputs.compose_files == ["deploy/compose.yml"]
    assert inputs.remote_deployment_path == "/srv/example-backend/production"
    assert inputs.component_service_map == {"migrator": "database-migrator"}
    assert (inputs.migration_service, inputs.migration_timeout_seconds) == ("database-migrator", 900)
    assert (inputs.health_services, inputs.health_timeout_seconds) == (["webapi"], 120)
    assert inputs.rollback_on_health_failure is False
    assert inputs.health_checks == [{"name": "api", "url": "http://127.0.0.1:8080/health", "expectedStatus": [200, 204]}]
    assert "webapi" in prepare_bundle(env)["request"]["composeFiles"][0]["content"]


def test_produces_the_same_deployment_request_as_the_equivalent_inline_inputs(tmp_path: Path) -> None:
    env = environment(workspace(tmp_path))
    inline = {**env, **deployment_settings_from_config(config()), "DEPLOY_CONFIG_PATH": ""}
    assert prepare_bundle(env)["request"] == prepare_bundle(inline)["request"]


def test_matches_each_example_callers_previous_inline_deployment_inputs() -> None:
    def example(name: str) -> dict[str, str]:
        return deployment_settings_from_config((ROOT / "examples" / name / "vps-deploy-config.json").read_text("utf-8"))

    assert contains(example("dotnet"), {
        "COMPOSE_FILES": "deploy/compose.production.yml", "REMOTE_DEPLOYMENT_PATH": "/srv/example-backend/production",
        "COMPONENT_SERVICE_MAP": '{"migrator":"database-migrator"}', "MIGRATION_SERVICE": "database-migrator",
        "MIGRATION_TIMEOUT_SECONDS": "900", "HEALTH_TIMEOUT_SECONDS": "300", "ROLLBACK_ON_HEALTH_FAILURE": "true",
    })
    nextjs = example("nextjs")
    assert contains(nextjs, {
        "COMPOSE_FILES": "deploy/compose.production.yml", "REMOTE_DEPLOYMENT_PATH": "/srv/example-frontend/production", "MIGRATION_SERVICE": "",
    })
    assert len(json.loads(nextjs["HEALTH_CHECKS"])) == 3


@pytest.mark.parametrize("name", list(SETTINGS))
def test_rejects_a_setting_declared_both_inline_and_in_the_file(tmp_path: Path, name: str) -> None:
    with pytest.raises(DeployError, match="cannot be combined with deploy-config-path"):
        validate_inputs(environment(workspace(tmp_path), **{name: SETTINGS[name]}))


def test_accepts_inline_inputs_left_at_their_workflow_defaults(tmp_path: Path) -> None:
    validate_inputs(environment(workspace(tmp_path), **FILE_OWNED_INPUTS))


@pytest.mark.parametrize(("text", "message"), [
    pytest.param("{", "malformed", id="malformed JSON"),
    pytest.param('{"version":1,"version":1}', "duplicate", id="duplicate key"),
    pytest.param("[]", "root must be an object", id="array root"),
    pytest.param(config(stackName="x"), "unknown field 'stackName'", id="unknown field"),
    pytest.param(config(version=2), "version must be 1", id="unsupported version"),
    pytest.param('{"version":1,"remoteDeploymentPath":"/srv/a/b"}', "composeFiles", id="missing composeFiles"),
    pytest.param(config(composeFiles=[]), "composeFiles", id="empty composeFiles"),
    pytest.param(config(composeFiles=["deploy/compose.yml\nother.yml"]), "single-line", id="newline smuggled into a list"),
    pytest.param(config(composeFiles="deploy/compose.yml"), "composeFiles must list", id="string composeFiles"),
    pytest.param(config(healthServices="webapi"), "array of strings", id="string healthServices"),
    pytest.param(config(remoteDeploymentPath=7), "remoteDeploymentPath", id="numeric path"),
    pytest.param(config(componentServiceMap="{}"), "componentServiceMap", id="string map"),
    pytest.param(config(migrationTimeoutSeconds=1.5), "integer", id="fractional timeout"),
    pytest.param(config(migrationTimeoutSeconds=True), "integer", id="boolean timeout"),
    pytest.param(config(rollbackOnHealthFailure="true"), "boolean", id="string boolean"),
    pytest.param(config(healthChecks="[]"), "healthChecks", id="string health checks"),
])
def test_rejects_malformed_configuration_files(text: str, message: str) -> None:
    with pytest.raises(DeployError, match=message):
        deployment_settings_from_config(text)


@pytest.mark.parametrize(("overrides", "message"), [
    ({"composeFiles": ["../escape.yml"]}, "unsafe path segment"),
    ({"remoteDeploymentPath": "/srv"}, "remote-deployment-path"),
    ({"migrationTimeoutSeconds": 99999}, "migration-timeout-seconds"),
    ({"healthChecks": [{"name": "x", "url": "ftp://h/"}]}, "http or https"),
    ({"migrationService": "worker"}, "release component"),
])
def test_applies_the_inline_input_rules_to_translated_values(tmp_path: Path, overrides: dict[str, Any], message: str) -> None:
    with pytest.raises(DeployError, match=message):
        prepare_bundle(environment(workspace(tmp_path, config(**overrides))))


@pytest.mark.parametrize("path", [".github/vps-deploy.json", "deploy/production.json"])
def test_accepts_repository_relative_configuration_paths(path: str) -> None:
    assert validate_repository_json_path(path, "deploy-config-path") == path


@pytest.mark.parametrize("path", [
    "/etc/vps-deploy.json", "../vps-deploy.json", "deploy/./vps-deploy.json", "deploy\\vps-deploy.json", "deploy/vps-deploy.yml",
    "deploy/vps deploy.json", "deploy/vps-deploy.json\n",
])
def test_rejects_unsafe_configuration_paths(path: str) -> None:
    with pytest.raises(DeployError, match="deploy-config-path"):
        validate_repository_json_path(path, "deploy-config-path")


def test_reports_a_missing_file_and_leaves_inline_inputs_untouched_without_a_path(tmp_path: Path) -> None:
    with pytest.raises(DeployError, match=r"deployment configuration '\.github/missing\.json' does not exist"):
        validate_inputs(environment(workspace(tmp_path), DEPLOY_CONFIG_PATH=".github/missing.json"))

    def must_not_read(path: str) -> str:
        raise AssertionError("must not read")

    inline = {"COMPOSE_FILES": "a.yml", "DEPLOY_CONFIG_PATH": "  "}
    assert apply_deploy_config(inline, must_not_read) is inline


def test_keeps_compose_files_and_remote_deployment_path_required_without_a_configuration_file(tmp_path: Path) -> None:
    env = environment(workspace(tmp_path), DEPLOY_CONFIG_PATH="")
    with pytest.raises(DeployError, match="compose-files must list"):
        validate_inputs({**env, "REMOTE_DEPLOYMENT_PATH": "/srv/example-backend/production"})
    with pytest.raises(DeployError, match="remote-deployment-path"):
        validate_inputs({**env, "COMPOSE_FILES": "deploy/compose.yml"})


def test_rejects_a_configuration_file_reached_through_a_symbolic_link(tmp_path: Path) -> None:
    directory = workspace(tmp_path / "workspace")
    symlink_or_skip(write_file(tmp_path, "outside/config.json", config()), directory / ".github" / "linked.json")
    with pytest.raises(DeployError, match="symbolic link"):
        validate_inputs(environment(directory, DEPLOY_CONFIG_PATH=".github/linked.json"))
