"""Structure and secret boundaries of the reusable workflows, beyond what the repository validator enforces."""

from __future__ import annotations

import json
import re
from functools import cache
from typing import Any

import pytest
from helpers.support import ROOT, secret_references

from validation.workflow_contract_validator import WorkflowContractValidator
from validation.workflow_security_validator import WorkflowSecurityValidator
from validation.yaml_validator import YamlValidator

WORKFLOWS = ROOT / ".github" / "workflows"
TOOLKIT = "python3 -I .devops-toolkit-source/scripts"


@cache
def load(name: str) -> dict[str, Any]:
    return YamlValidator().load(str(WORKFLOWS / name))


@cache
def source(name: str) -> str:
    return (WORKFLOWS / name).read_text(encoding="utf-8")


def jobs(name: str) -> dict[str, Any]:
    result: dict[str, Any] = load(name)["jobs"]
    return result


def call(name: str) -> dict[str, Any]:
    result: dict[str, Any] = load(name)["on"]["workflow_call"]
    return result


def step(steps: list[dict[str, Any]], name: str) -> dict[str, Any]:
    matching = [item for item in steps if item.get("name") == name]
    assert len(matching) == 1, f"expected exactly one step named '{name}'"
    return matching[0]


def index_of(steps: list[dict[str, Any]], key: str, text: str) -> int:
    found = [index for index, item in enumerate(steps) if text in str(item.get(key, ""))]
    assert found, f"no step whose {key} contains '{text}'"
    return found[0]


def example_jobs(example: str) -> dict[str, Any]:
    result: dict[str, Any] = YamlValidator().load(str(ROOT / "examples" / example / "ci.yml"))["jobs"]
    return result


# --- shared --------------------------------------------------------------------

REUSABLE = ["grafana-dashboard-sync.yml", "docker-publish.yml", "dotnet-ci.yml", "nextjs-ci.yml", "release-config-check.yml", "vps-deploy.yml"]


@pytest.mark.parametrize("name", REUSABLE)
def test_matches_the_documented_public_contract_and_security_policy(name: str) -> None:
    contract = (ROOT / "docs" / "workflow-contracts.md").read_text(encoding="utf-8")
    WorkflowContractValidator().validate(name, load(name), contract)
    WorkflowSecurityValidator().validate(name, load(name))


@pytest.mark.parametrize("name", REUSABLE)
def test_loads_isolated_helper_code_from_the_exact_called_revision(name: str) -> None:
    assert ".workflow_repository" in source(name)
    assert ".workflow_sha" in source(name)
    assert "ref: ${{ steps.toolkit.outputs.sha }}" in source(name)
    scripts = re.findall(r"^.*\.devops-toolkit-source/scripts/.*$", source(name), re.MULTILINE)
    assert scripts
    for line in scripts:
        # -I keeps the caller's checkout and environment off the import path.
        match = re.search(r"\bpython3? -I \.devops-toolkit-source/scripts/([a-z_]+\.py)\b", line)
        assert match, line
        assert (ROOT / "scripts" / match.group(1)).is_file()


def test_the_secret_reference_check_covers_every_field_shape_the_boundary_checks_rely_on() -> None:
    # Guards the traversal itself so a refactor cannot silently make the boundary checks vacuous.
    value = "${{ secrets.x }}"
    probes: list[Any] = [
        {"steps": [{"env": {"A": value}}]}, {"env": {"A": value}, "steps": []}, {"steps": [{"with": {"password": value}}]},
        {"steps": [{"if": "${{ secrets.x != '' }}"}]}, {"if": "secrets.x != ''", "steps": []},
        {"steps": [{"env": {"PRESENT": "${{ secrets.x != '' }}"}}]}, {"steps": [{"env": {"A": "${{ secrets['x'] }}"}}]},
        {"steps": [{"run": f"echo {value}"}]}, {"strategy": {"matrix": {"include": [{"value": value}]}}, "steps": []},
        {"outputs": {"a": value}, "steps": []}, {"secrets": {"a": value}},
    ]
    for probe in probes:
        assert secret_references(probe), probe
    assert secret_references({"steps": [{"env": {"A": "${{ inputs.secretsless }}"}}]}) == []


# --- docker-publish ------------------------------------------------------------

PACKAGE_CREDENTIALS = {
    "PACKAGE_USERNAME": "${{ secrets.github-packages-username }}", "PACKAGE_TOKEN": "${{ secrets.github-packages-token }}",
}


def test_docker_publish_validates_before_login_and_aggregates_outside_the_matrix() -> None:
    text = source("docker-publish.yml")
    assert text.index("Validate configuration and inputs") < text.index("Log in to Docker Hub")
    assert "matrix: ${{ fromJSON(needs.prepare.outputs.matrix) }}" in text
    assert "pattern: image-result-*" in text
    assert "secrets: inherit" not in text


def test_docker_publish_uses_digest_scans_and_buildkit_secret_mounts() -> None:
    text = source("docker-publish.yml")
    for expected in (
        "GITHUB_USERNAME=PACKAGE_USERNAME", "GITHUB_PAT=PACKAGE_TOKEN",
        "@${{ steps.build_public.outputs.digest || steps.build_private.outputs.digest }}", "severity: CRITICAL",
        "provenance: ${{ inputs.generate-provenance }}",
    ):
        assert expected in text
    assert "packages: write" not in text
    assert ":latest" not in text


@pytest.mark.parametrize("name", ["prepare", "aggregate"])
def test_docker_publish_jobs_that_export_public_metadata_reference_no_secrets(name: str) -> None:
    job = jobs("docker-publish.yml")[name]
    assert job["outputs"]
    assert secret_references(job) == []


def test_docker_publish_build_job_exports_no_outputs_its_secrets_could_suppress() -> None:
    assert "outputs" not in jobs("docker-publish.yml")["build_publish"]


def test_docker_publish_checks_package_credentials_before_login_tag_inspection_and_any_push() -> None:
    steps = jobs("docker-publish.yml")["build_publish"]["steps"]
    check = index_of(steps, "name", "Validate package credentials")
    pushes = [index for index, item in enumerate(steps) if str(item.get("uses", "")).startswith("docker/build-push-action@")]
    assert len(pushes) == 2
    assert index_of(steps, "name", "Check out matching toolkit implementation") < check
    assert check < min(index_of(steps, "uses", "docker/login-action@"), index_of(steps, "run", "imagetools inspect"), *pushes)
    assert "if" not in steps[check]
    assert steps[check]["run"] == f"{TOOLKIT}/docker_publish.py check-credentials"
    assert steps[check]["env"] == {"PACKAGE_AUTH_REQUIRED": "${{ matrix.packageAuth }}", **PACKAGE_CREDENTIALS}


def test_docker_publish_preserves_buildkit_secret_mappings_and_per_component_conditions() -> None:
    steps = {item["id"]: item for item in jobs("docker-publish.yml")["build_publish"]["steps"] if "id" in item}
    public, private = steps["build_public"], steps["build_private"]
    assert public["if"] == "${{ !matrix.packageAuth }}"
    assert secret_references(public) == []
    assert private["if"] == "${{ matrix.packageAuth }}"
    assert private["env"] == PACKAGE_CREDENTIALS
    assert private["with"]["secret-envs"] == "GITHUB_USERNAME=PACKAGE_USERNAME\nGITHUB_PAT=PACKAGE_TOKEN\n"
    assert "build-secrets" not in private["with"]
    assert not re.search("PACKAGE|GITHUB_PAT|secrets", private["with"]["build-args"])


def test_docker_publish_preserves_the_public_interface_and_internal_job_outputs() -> None:
    interface = call("docker-publish.yml")
    assert list(interface["inputs"]) == [
        "deployment-id", "image-config-path", "package-auth-components", "source-repository", "source-commit", "build-ref",
        "registry", "platforms", "enable-cache", "scan-images", "generate-sbom", "generate-provenance", "artifact-retention-days",
    ]
    assert list(interface["secrets"]) == ["registry-username", "registry-token", "github-packages-username", "github-packages-token"]
    assert list(interface["outputs"]) == ["deployment-id", "manifest-json", "manifest-artifact", "published-images"]
    assert jobs("docker-publish.yml")["prepare"]["outputs"] == {
        name: f"${{{{ steps.prepare.outputs.{name} }}}}"
        for name in ("matrix", "deployment-id", "tag", "source-repository", "source-commit", "build-reference", "retention-days")
    }
    assert list(jobs("docker-publish.yml")["aggregate"]["outputs"]) == ["manifest-json", "manifest-artifact", "published-images"]


# --- dotnet-ci -----------------------------------------------------------------


def test_dotnet_ci_keeps_the_four_independently_visible_jobs() -> None:
    all_jobs = jobs("dotnet-ci.yml")
    assert list(all_jobs) == ["build", "unit_tests", "integration_tests", "coverage_report"]
    assert all_jobs["unit_tests"]["needs"] == all_jobs["integration_tests"]["needs"] == "build"


def test_dotnet_ci_uses_testcontainers_capable_docker_verification_without_compose_inputs() -> None:
    text = json.dumps(load("dotnet-ci.yml"))
    assert "docker info" in text
    for removed in ("integration-compose-file", "integration-compose-services", "integration-env"):
        assert removed not in text


def test_dotnet_ci_publishes_the_documented_outputs() -> None:
    assert set(call("dotnet-ci.yml")["outputs"]) == {
        "build-result", "coverage-artifact", "integration-test-result", "test-results-artifact", "unit-test-result", "verification-passed",
    }


# --- nextjs-ci -----------------------------------------------------------------


def test_nextjs_ci_installs_once_and_exposes_the_documented_outputs() -> None:
    assert list(jobs("nextjs-ci.yml")) == ["verify"]
    assert source("nextjs-ci.yml").count("pnpm install") == 2  # the frozen and non-frozen branches of one step
    assert set(call("nextjs-ci.yml")["outputs"]) == {
        "build-artifact", "build-result", "lint-result", "test-result", "typecheck-result", "verification-passed",
    }


def test_nextjs_ci_keeps_selectors_out_of_shell_and_deployment_credentials_out_of_ci() -> None:
    text = source("nextjs-ci.yml")
    for item in jobs("nextjs-ci.yml")["verify"]["steps"]:
        assert "inputs.workspace-filters" not in item.get("run", "")
    assert "secrets: inherit" not in text
    assert not re.search("dockerhub|ssh-|registry-token|infisical|doppler", text, re.IGNORECASE)
    assert "contents: read" in text


def test_nextjs_ci_blocks_build_after_a_failed_enabled_quality_check() -> None:
    for name in ("lint", "typecheck", "tests"):
        assert f"steps.{name}.outcome == 'success'" in source("nextjs-ci.yml")


# --- release-config-check ------------------------------------------------------


def test_release_config_check_needs_no_secrets_environment_or_write_permission() -> None:
    interface, check = call("release-config-check.yml"), jobs("release-config-check.yml")["check"]
    assert "secrets" not in interface
    assert "outputs" not in interface
    assert secret_references(load("release-config-check.yml")) == []
    assert list(jobs("release-config-check.yml")) == ["check"]
    assert "environment" not in check
    assert check["permissions"] == load("release-config-check.yml")["permissions"] == {"contents": "read"}


def test_release_config_check_checks_out_without_persisted_credentials_and_installs_only_locked_wheels() -> None:
    steps = jobs("release-config-check.yml")["check"]["steps"]
    checkouts = [item for item in steps if str(item.get("uses", "")).startswith("actions/checkout@")]
    assert len(checkouts) == 2
    assert all(item["with"]["persist-credentials"] is False for item in checkouts)
    install = step(steps, "Install toolkit runtime dependencies")["run"]
    assert "--require-hashes --only-binary :all: -r requirements/runtime.txt" in install


def test_release_config_check_passes_inputs_only_through_the_environment() -> None:
    steps = jobs("release-config-check.yml")["check"]["steps"]
    for item in steps:
        assert not re.search(r"\$\{\{\s*inputs\.", item.get("run", ""))
    env = step(steps, "Validate release configuration")["env"]
    for name in (
        "IMAGE_CONFIG_PATH", "PACKAGE_AUTH_COMPONENTS", "DEPLOY_CONFIG_PATH", "ENVIRONMENT", "STACK_NAME", "STACK_REGISTRY_PATH",
        "COMPOSE_ENV_FILE",
    ):
        assert re.fullmatch(r"\$\{\{ inputs\.[a-z-]+ \}\}", env[name])


@pytest.mark.parametrize("example", ["dotnet", "nextjs"])
def test_release_config_check_runs_on_every_event_ahead_of_publishing_in_the_examples(example: str) -> None:
    caller = example_jobs(example)
    check, deploy = caller["check-release-config"], caller["deploy-production"]
    assert "/.github/workflows/release-config-check.yml@" in check["uses"]
    assert "if" not in check
    assert "check-release-config" in caller["publish-images"]["needs"]
    for name in ("deploy-config-path", "environment", "stack-name"):
        assert check["with"][name] == deploy["with"][name]
    assert "compose-files" not in deploy["with"]


# --- vps-deploy ----------------------------------------------------------------

VPS = "vps-deploy.yml"
VPS_OUTPUTS = [
    "deployment-status", "deployed-id", "previous-deployment-id", "deployment-record-artifact", "deployment-outcome", "failed-phase",
    "failure-category", "migration-status", "restoration-outcome",
]


def test_vps_deploy_selects_the_caller_environment_and_serializes_without_cancelling() -> None:
    deploy = jobs(VPS)["deploy"]
    assert deploy["environment"] == "${{ inputs.environment }}"
    assert deploy["concurrency"] == {
        "group": "deploy-${{ github.repository }}-${{ inputs.environment }}-${{ inputs.stack-name }}", "cancel-in-progress": False,
    }
    assert deploy["permissions"] == load(VPS)["permissions"] == {"contents": "read"}


def test_vps_deploy_validates_every_input_before_any_step_receives_secrets() -> None:
    steps = jobs(VPS)["deploy"]["steps"]
    names = [item.get("name") for item in steps]
    remote = names.index("Deploy through the constrained host interface")
    assert names.index("Validate deployment inputs") < remote
    assert names.index("Validate release and Compose files") < remote
    assert [index for index, item in enumerate(steps) if secret_references(item)] == [remote]
    assert "secrets.registry-token" in json.dumps(steps[remote]["env"])


def test_vps_deploy_checks_out_the_caller_before_validating_inputs() -> None:
    steps = jobs(VPS)["deploy"]["steps"]
    names = [item.get("name") for item in steps]
    assert names.index("Check out caller deployment configuration") < names.index("Validate deployment inputs")
    assert step(steps, "Check out caller deployment configuration")["with"] == {"path": "caller", "persist-credentials": False}
    for name in ("Validate deployment inputs", "Validate release and Compose files"):
        env = step(steps, name)["env"]
        assert env["DEPLOY_CONFIG_PATH"] == "${{ inputs.deploy-config-path }}"
        assert env["CALLER_WORKSPACE"] == "${{ github.workspace }}/caller"


def test_vps_deploy_keeps_inputs_out_of_shell_and_never_weakens_host_key_verification() -> None:
    for item in (*jobs(VPS)["deploy"]["steps"], *jobs(VPS)["report"]["steps"]):
        assert not re.search(r"\$\{\{\s*(?:inputs|secrets)\.", item.get("run", ""))
    assert not re.search("StrictHostKeyChecking=(?:no|accept-new)|ssh-keyscan|secrets: inherit|doppler", source(VPS), re.IGNORECASE)


def test_vps_deploy_always_records_an_audit_artifact_and_fails_unless_the_deployment_succeeded() -> None:
    steps = jobs(VPS)["deploy"]["steps"]
    assert step(steps, "Write sanitized deployment record")["if"] == "${{ always() }}"
    assert "always()" in step(steps, "Upload deployment record")["if"]
    assert steps[-1]["name"] == "Require a successful deployment"
    assert steps[-1]["if"] == "${{ always() }}"
    assert '"$STATUS" != "succeeded"' in steps[-1]["run"]


def test_vps_deploy_exposes_every_output_from_the_always_run_report_job() -> None:
    report = jobs(VPS)["report"]
    assert {name: output["value"] for name, output in call(VPS)["outputs"].items()} == {
        name: f"${{{{ jobs.report.outputs.{name} }}}}" for name in VPS_OUTPUTS
    }
    assert report["outputs"] == {name: f"${{{{ steps.report.outputs.{name} }}}}" for name in VPS_OUTPUTS}
    assert list(call(VPS)["outputs"]) == list(report["outputs"]) == VPS_OUTPUTS
    assert report["needs"] == "deploy"
    assert report["if"] == "${{ always() }}"
    assert report["permissions"] == {"contents": "read"}
    assert "environment" not in report


def test_vps_deploy_report_job_references_no_secrets_and_deploy_job_exports_no_outputs() -> None:
    assert list(jobs(VPS)) == ["deploy", "report"]
    assert secret_references(jobs(VPS)["report"]) == []
    assert "outputs" not in jobs(VPS)["deploy"]


def test_vps_deploy_locates_the_record_without_the_secret_bearing_job_and_tolerates_a_missing_record() -> None:
    report = jobs(VPS)["report"]
    assert "needs.deploy.outputs" not in json.dumps(report)
    steps = report["steps"]
    assert [item["name"] for item in steps] == [
        "Resolve called workflow source", "Check out matching toolkit implementation", "Name the deployment record artifact",
        "Download deployment record", "Export deployment outputs",
    ]
    download = steps[3]["with"]
    assert download["pattern"] == "${{ steps.artifact.outputs.record-artifact }}"
    assert "name" not in download  # a named download fails when the artifact is missing
    assert download["merge-multiple"] is True
    assert steps[2]["run"] == f"{TOOLKIT}/vps_deploy_runner.py record-artifact"
    assert steps[4]["run"] == f"{TOOLKIT}/vps_deploy_runner.py report"
    assert report["env"] == {
        "STACK_NAME": "${{ inputs.stack-name }}", "RUN_ID": "${{ github.run_id }}", "RUN_ATTEMPT": "${{ github.run_attempt }}",
    }
    assert jobs(VPS)["deploy"]["env"]["STACK_NAME"] == "${{ inputs.stack-name }}"


def test_vps_deploy_keeps_alert_delivery_out_of_the_deployment() -> None:
    assert not re.search("curl|webhook|notify|continue-on-error", source(VPS), re.IGNORECASE)


@pytest.mark.parametrize("example", ["dotnet", "nextjs"])
def test_examples_alert_from_a_separate_caller_owned_job_on_deployment_failure(example: str) -> None:
    notify = example_jobs(example)["notify-deployment-failure"]
    assert notify["needs"] == "deploy-production"
    assert "needs.deploy-production.result == 'failure'" in notify["if"]
    assert notify["permissions"] == {}
    assert "secrets.DEPLOY_ALERT_WEBHOOK_URL" in json.dumps(notify)
    assert "needs.deploy-production.outputs.deployment-outcome" in json.dumps(notify)
    assert notify["steps"]
    for item in notify["steps"]:
        assert "${{" not in item.get("run", "")


def test_grafana_boundaries() -> None:
    workflow = jobs("grafana-dashboard-sync.yml")
    validate, sync = workflow["validate"], workflow["sync"]
    assert not secret_references(validate) and "environment" not in validate
    assert sync["environment"]["deployment"] is False
    assert not secret_references(sync["steps"][:-1])
    assert "GRAFANA_SERVICE_ACCOUNT_TOKEN" in sync["steps"][-1]["env"]["GRAFANA_TOKEN"]
    assert "refs/heads/main" in sync["if"] and "pull_request" not in sync["if"]
    assert sync["steps"][-2]["with"]["ref"] == "${{ steps.release.outputs.sha }}"
    assert "inputs.environment" in sync["concurrency"]["group"]
