from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

import pytest

from helpers.support import ROOT, contains, symlink_or_skip, write_file
from helpers.vps_deploy_fixtures import commit, digest, manifest_object, repository, request_object, workflow
from validation.json_schema_validator import JsonSchemaValidator
from vps_deploy.contract import (
    DeployError, classify_deployment_outcome, classify_migration_status, parse_component_service_map, parse_compose_file_list, parse_health_checks,
    resolve_component_services, select_manifest_source, validate_deployment_request, validate_release_manifest, validate_remote_deployment_path,
    validate_stack_name,
)
from vps_deploy_runner import (
    LoadedRecord, build_record, notification_outputs, parse_remote_result, prepare_bundle, read_deployment_record, read_workspace_file,
    record_artifact_name, relay_stderr_line, report_outputs, ssh_arguments, validate_inputs, validate_ssh_target,
)

# --- release manifest validation ---


def test_accepts_a_docker_publish_manifest_and_computes_a_stable_canonical_hash() -> None:
    first = validate_release_manifest(json.dumps(manifest_object()), deployment_id=commit, source_repository=repository)
    second = validate_release_manifest(json.dumps(dict(reversed(manifest_object().items()))), deployment_id=commit)
    assert re.fullmatch("[0-9a-f]{64}", first.sha256)
    assert second.sha256 == first.sha256
    assert first.components[0].reference == f"docker.io/example/backend-webapi@{digest('a')}"


def test_agrees_with_the_published_schema_for_the_existing_fixtures() -> None:
    schema = ROOT / "docs" / "schemas" / "deployment-manifest.schema.json"
    fixture = ROOT / "tests" / "fixtures" / "deployment-manifest" / "valid" / "multi-image.json"
    JsonSchemaValidator().validate_document(str(fixture), str(schema))


def _component(**overrides: Any) -> dict[str, Any]:
    return {"name": "webapi", "image": "docker.io/example/webapi", "digest": digest("a"), **overrides}


@pytest.mark.parametrize(("text", "message"), [
    pytest.param("{", "malformed", id="malformed JSON"),
    pytest.param('{"schema_version":"1.0","schema_version":"1.0"}', "duplicate", id="duplicate property"),
    pytest.param(json.dumps(manifest_object(schema_version="2.0")), "unsupported", id="unsupported major"),
    pytest.param(json.dumps(manifest_object(extra=True)), "unknown", id="unknown 1.0 property"),
    pytest.param(json.dumps(manifest_object(deployment_id="other")), "does not match", id="mismatched deployment id"),
    pytest.param(json.dumps(manifest_object(source_repository="attacker/repo")), "calling repository", id="foreign source repository"),
    pytest.param(json.dumps(manifest_object(source_commit="abc")), "source_commit", id="short commit"),
    pytest.param(json.dumps(manifest_object(source_commit=f"{commit}\n")), "source_commit", id="trailing newline in commit"),
    pytest.param(json.dumps(manifest_object(created_at="yesterday")), "created_at", id="bad timestamp"),
    pytest.param(
        json.dumps(manifest_object(components=[{"name": "webapi", "image": "docker.io/example/webapi"}])), "missing 'digest'", id="missing digest",
    ),
    pytest.param(json.dumps(manifest_object(components=[_component(digest=f"sha256:{'A' * 64}")])), "digest", id="uppercase digest"),
    pytest.param(
        json.dumps(manifest_object(components=[_component(image="docker.io/example/webapi:latest")])), r"untagged docker\.io", id="tagged image",
    ),
    pytest.param(json.dumps(manifest_object(components=[_component(image="ghcr.io/example/webapi")])), r"docker\.io", id="foreign registry"),
    pytest.param(json.dumps(manifest_object(components=[_component(image="docker.io/example/$(id)")])), r"docker\.io", id="shell metacharacters"),
    pytest.param(json.dumps(manifest_object(components=[_component(), _component()])), "duplicate component", id="duplicate component"),
    pytest.param(json.dumps(manifest_object(components=[])), "1-100", id="empty components"),
])
def test_rejects_invalid_manifests(text: str, message: str) -> None:
    with pytest.raises(DeployError, match=message):
        validate_release_manifest(text, deployment_id=commit, source_repository=repository)


def test_ignores_unknown_optional_fields_from_a_later_minor_after_validating_the_core() -> None:
    text = json.dumps(manifest_object(schema_version="1.1", attestations="registry"))
    assert len(validate_release_manifest(text, deployment_id=commit).components) == 2


# --- request validation ---


def test_accepts_a_complete_request() -> None:
    value = validate_deployment_request(request_object())
    assert value["healthChecks"][0]["expectedStatus"] == [200]
    assert value["componentServiceMap"] == {"migrator": "database-migrator"}


@pytest.mark.parametrize(("overrides", "message"), [
    pytest.param({"stackName": "app;rm -rf /"}, "stack-name", id="shell in stack name"),
    pytest.param({"stackName": "Example"}, "stack-name", id="uppercase stack name"),
    pytest.param({"stackName": "example\n"}, "stack-name", id="trailing newline in stack name"),
    pytest.param({"environment": "prod\nuction"}, "environment", id="newline in environment"),
    pytest.param({"remoteDeploymentPath": "srv/app"}, "remote-deployment-path", id="relative remote path"),
    pytest.param({"remoteDeploymentPath": "/srv/../etc"}, "remote-deployment-path", id="traversal remote path"),
    pytest.param({"remoteDeploymentPath": "/"}, "remote-deployment-path", id="root remote path"),
    pytest.param({"composeFiles": [{"path": "../secrets.yml", "content": "x"}]}, "unsafe path segment", id="compose traversal"),
    pytest.param({"composeFiles": [{"path": "/etc/passwd.yml", "content": "x"}]}, "repository-relative", id="absolute compose file"),
    pytest.param({"composeFiles": [{"path": "deploy\\compose.yml", "content": "x"}]}, "repository-relative", id="compose backslash"),
    pytest.param({"composeFiles": [{"path": "deploy/compose.sh", "content": "x"}]}, r"\.yml", id="non-yaml compose file"),
    pytest.param({"healthServices": ["database-migrator"]}, "must not include", id="migration in health services"),
    pytest.param({"migrationService": "migrator && curl"}, "migration-service", id="service injection"),
    pytest.param({"healthChecks": [{"name": "x", "url": "http://user:pass@127.0.0.1/health"}]}, "credentials", id="health URL with credentials"),
    pytest.param({"healthChecks": [{"name": "x", "url": "file:///etc/shadow"}]}, "http", id="health URL scheme"),
    pytest.param({"healthChecks": [{"name": "x", "url": "http://2130706433/"}]}, "health", id="ambiguous numeric host"),
    pytest.param({"healthChecks": [{"name": "x", "url": "http://127.1/"}]}, "health", id="shortened IPv4 host"),
    pytest.param({"healthChecks": [{"name": "x", "url": "http://127.0.0.1/", "command": "id"}]}, "unknown property", id="health unknown property"),
    pytest.param({"migrationTimeoutSeconds": 0}, "migration-timeout-seconds", id="timeout out of range"),
    pytest.param({"migrationTimeoutSeconds": True}, "migration-timeout-seconds", id="boolean timeout"),
    pytest.param({"rollbackOnHealthFailure": "yes"}, "rollback-on-health-failure", id="non-boolean rollback"),
    pytest.param({"command": "id"}, "unknown property", id="unknown request field"),
    pytest.param({"version": True}, "version must be 1", id="boolean version"),
    pytest.param({"workflow": {**workflow(), "actor": "octo cat; id"}}, r"workflow\.actor", id="workflow identity injection"),
])
def test_rejects_invalid_requests(overrides: dict[str, Any], message: str) -> None:
    with pytest.raises(DeployError, match=message):
        validate_deployment_request(request_object(**overrides))


def test_parses_lists_maps_and_checks_strictly() -> None:
    assert parse_compose_file_list("deploy/compose.yml\r\n\ndeploy/compose.prod.yaml\n") == ["deploy/compose.yml", "deploy/compose.prod.yaml"]
    checks = parse_health_checks('[{"name":"api","url":"https://127.0.0.1/h","expectedStatus":[204,200]}]')
    assert checks[0]["expectedStatus"] == [200, 204]
    assert select_manifest_source("", "release-manifest-abc") == "release-manifest-abc"
    assert select_manifest_source("{}", "") is None
    assert validate_remote_deployment_path("/srv/example/production") == "/srv/example/production"
    assert validate_stack_name("frontend_prod-1") == "frontend_prod-1"


@pytest.mark.parametrize(("parse", "message"), [
    (lambda: parse_compose_file_list("a.yml\na.yml"), "duplicate"),
    (lambda: parse_compose_file_list(""), "at least one"),
    (lambda: parse_component_service_map('{"a":"x","a":"y"}'), "duplicate"),
    (lambda: parse_component_service_map('{"a":"bad service"}'), "not a valid Compose service"),
    (lambda: parse_health_checks('[{"name":"api","url":"http://127.0.0.1/","expectedStatus":99}]'), "100 to 599"),
    (lambda: select_manifest_source("{}", "release-manifest-x"), "exactly one"),
    (lambda: select_manifest_source("", ""), "exactly one"),
    (lambda: select_manifest_source("", "../escape"), "manifest-artifact"),
])
def test_rejects_malformed_inputs(parse: Any, message: str) -> None:
    with pytest.raises(DeployError, match=message):
        parse()


def test_resolves_component_services_and_rejects_collisions_and_unknown_components() -> None:
    components = validate_release_manifest(json.dumps(manifest_object()), deployment_id=commit).components
    assert list(resolve_component_services(components, {"migrator": "database-migrator"})) == ["webapi", "database-migrator"]
    with pytest.raises(DeployError, match="unknown component"):
        resolve_component_services(components, {"unknown": "x"})
    with pytest.raises(DeployError, match="both map"):
        resolve_component_services(components, {"migrator": "webapi"})


# --- runner helper ---


@pytest.fixture
def workspace(tmp_path: Path) -> Path:
    write_file(tmp_path, "workspace/deploy/compose.yml", "services:\n  webapi:\n    image: placeholder\n")
    return tmp_path / "workspace"


def runner_env(directory: Path, **overrides: str) -> dict[str, str]:
    return {
        "ENVIRONMENT": "production", "DEPLOYMENT_ID": commit, "STACK_NAME": "example-backend-production",
        "MANIFEST_JSON": json.dumps(manifest_object()), "MANIFEST_ARTIFACT": "", "COMPOSE_FILES": "deploy/compose.yml",
        "COMPONENT_SERVICE_MAP": '{"migrator":"database-migrator"}', "REMOTE_DEPLOYMENT_PATH": "/srv/example-backend/production",
        "SSH_PORT": "22", "MIGRATION_SERVICE": "database-migrator", "MIGRATION_TIMEOUT_SECONDS": "600", "HEALTH_SERVICES": "",
        "HEALTH_CHECKS": "[]", "HEALTH_TIMEOUT_SECONDS": "300", "ROLLBACK_ON_HEALTH_FAILURE": "true",
        "CALLER_WORKSPACE": str(directory), "CALLER_REPOSITORY": repository, "CALLER_SHA": commit,
        "CALLER_WORKFLOW_REF": "example/backend/.github/workflows/ci.yml@refs/heads/main",
        "RUN_ID": "42", "RUN_ATTEMPT": "1", "ACTOR": "octocat", "EVENT_NAME": "push", "SERVER_URL": "https://github.com",
        "TOOLKIT_REPOSITORY": "example/devops-toolkit", "TOOLKIT_SHA": commit,
        **overrides,
    }


def test_builds_a_bundle_without_credentials(workspace: Path) -> None:
    bundle = prepare_bundle(runner_env(workspace))
    assert bundle["request"]["composeFiles"][0]["path"] == "deploy/compose.yml"
    assert not re.search("token|private key", json.dumps(bundle), re.IGNORECASE)
    assert re.fullmatch("[0-9a-f]{64}", bundle["manifestSha256"])


@pytest.mark.parametrize(("overrides", "message"), [
    ({"MANIFEST_ARTIFACT": "release-manifest-x"}, "exactly one"),
    ({"DEPLOYMENT_ID": "different"}, "does not match"),
    ({"COMPOSE_FILES": "deploy/missing.yml"}, "does not exist"),
    ({"MIGRATION_SERVICE": "worker"}, "release component"),
    ({"CALLER_REPOSITORY": "attacker/fork"}, "calling repository"),
    ({"SSH_PORT": "70000"}, "ssh-port"),
])
def test_rejects_malformed_input_before_any_connection(workspace: Path, overrides: dict[str, str], message: str) -> None:
    with pytest.raises(DeployError, match=message):
        prepare_bundle(runner_env(workspace, **overrides))


def test_reads_the_manifest_from_a_downloaded_artifact(workspace: Path, tmp_path: Path) -> None:
    env = runner_env(workspace, MANIFEST_JSON="", MANIFEST_ARTIFACT="release-manifest-x", MANIFEST_ARTIFACT_DIRECTORY=str(tmp_path / "artifact"))
    assert validate_inputs(env).manifest_artifact == "release-manifest-x"
    with pytest.raises(DeployError, match="regular deployment-manifest.json"):
        prepare_bundle(env)
    write_file(tmp_path, "artifact/deployment-manifest.json", json.dumps(manifest_object()))
    assert prepare_bundle(env) == prepare_bundle(runner_env(workspace))


def test_rejects_compose_files_that_escape_through_symbolic_links(workspace: Path, tmp_path: Path) -> None:
    outside = write_file(tmp_path, "outside/compose.yml", "services: {}\n")
    symlink_or_skip(outside, workspace / "deploy" / "linked.yml")
    symlink_or_skip(outside.parent, workspace / "linked")
    with pytest.raises(DeployError, match="symbolic link"):
        read_workspace_file(str(workspace), "deploy/linked.yml", 1024)
    with pytest.raises(DeployError, match="escapes"):
        read_workspace_file(str(workspace), "linked/compose.yml", 1024)


def _marker(edge: str) -> str:
    # Assembled from parts so the repository secret scanner does not flag a synthetic marker.
    return " ".join([f"-----{edge}", "OPENSSH", "PRIVATE", "KEY-----"])


SSH_KEY = "\n".join([_marker("BEGIN"), "c3ludGhldGljLW5vdC1hLWtleQ==", _marker("END")])
PINNED = "vps.example.com ssh-ed25519 AAAAC3Nza"


def ssh_target(**overrides: Any) -> Any:
    values = {"host": "vps.example.com", "user": "vps-deploy", "private_key": SSH_KEY, "known_hosts": PINNED, "port": 22, **overrides}
    return validate_ssh_target(**values)


def test_requires_a_pinned_explicit_host_key_for_the_configured_host_and_port() -> None:
    assert "vps.example.com" in ssh_target().known_hosts
    assert ssh_target(known_hosts="[vps.example.com]:2222 ssh-ed25519 AAAA", port=2222).key.endswith("KEY-----\n")
    assert ssh_target(host="203.0.113.7", known_hosts="203.0.113.7 ssh-ed25519 AAAA")
    assert ssh_target(host="2001:db8::1", known_hosts="2001:db8::1 ssh-ed25519 AAAA")


@pytest.mark.parametrize(("overrides", "message"), [
    ({"known_hosts": "* ssh-ed25519 AAAAC3Nza"}, "wildcard"),
    ({"known_hosts": "other.example.com ssh-ed25519 AAAA"}, "no entry"),
    ({"port": 2222}, "no entry"),
    ({"known_hosts": f"@revoked {PINNED}"}, "no entry"),
    ({"known_hosts": "# only a comment"}, "at least one"),
    ({"host": "-oProxyCommand=id"}, "ssh-host"),
    ({"host": "vps.example.com\n"}, "ssh-host"),
    ({"host": None}, "ssh-host"),
    ({"user": "root;id"}, "ssh-user"),
    ({"private_key": "not a key"}, "private key"),
])
def test_rejects_unsafe_ssh_targets(overrides: dict[str, Any], message: str) -> None:
    with pytest.raises(DeployError, match=message):
        ssh_target(**overrides)


def test_uses_strict_host_key_checking_and_a_fixed_remote_operation() -> None:
    args = ssh_arguments(host="vps.example.com", user="vps-deploy", port=22, key_path="/tmp/k", known_hosts_path="/tmp/kh")
    assert "StrictHostKeyChecking=yes" in args
    assert "BatchMode=yes" in args
    assert not re.search("StrictHostKeyChecking=(?:no|accept-new)", " ".join(args))
    assert args[-3:] == ["--", "vps.example.com", "deploy"]


def test_relays_only_sanitized_progress() -> None:
    lines: list[str] = []
    relay_stderr_line('{"event":"phase","phase":"health"}', lines.append)
    relay_stderr_line("\x1b[31mPermission denied (publickey)", lines.append)
    assert lines == ["vps-deploy: health", "remote: ?[31mPermission denied (publickey)"]


def test_parses_only_an_object_on_the_last_line_of_the_remote_output() -> None:
    assert parse_remote_result('noise\n{"status":"failed"}\n') == {"status": "failed"}
    for text in ("", "noise", "[]", '{"status":"succeeded"}\nnoise'):
        assert parse_remote_result(text) is None


def test_builds_a_sanitized_record() -> None:
    secrets = {"webapi": {"pending": "gen-20261122T000000Z-aaaaaaaa", "value": "secret"}}
    result = {"status": "restored-after-failure", "secrets": secrets, "restoration": {"attempted": True, "outcome": "restored"}}
    record = build_record({"RUN_ID": "1"}, bundle=None, result=result, failure=None)
    assert record["status"] == "restored-after-failure"
    assert '"secret"' not in json.dumps(record)
    assert build_record({}, bundle=None, result={"status": "pwned"}, failure=None)["status"] == "failed"
    assert build_record({}, bundle=None, result={"status": ["succeeded"]}, failure=None)["status"] == "failed"


def deploy_bundle(migration_service: str = "database-migrator") -> dict[str, Any]:
    request = {
        "stackName": "example-backend-production", "environment": "production", "deploymentId": commit, "migrationService": migration_service,
    }
    return {"request": request, "manifestSha256": "f" * 64}


def test_exposes_a_machine_readable_failure_signal_for_a_failed_migration() -> None:
    result = {
        "ok": False, "status": "failed", "phase": "migration", "failedPhase": "migration", "previousDeploymentId": "prev",
        "failure": {"category": "migration", "message": "migration exited with status 1; application rollout was blocked"},
        "migration": {
            "configured": True, "status": "failed", "started": True, "databaseMayHaveChanged": True, "exitCode": 1, "timedOut": False,
            "durationSeconds": 4, "container": "x",
        },
        "restoration": {"attempted": False, "outcome": "not-required", "reason": "failure occurred before application rollout"},
    }
    record = build_record({"RUN_ID": "7"}, bundle=deploy_bundle(), result=result, failure=None)
    assert contains(record, {
        "status": "failed", "outcome": "failed-before-rollout", "phase": "migration", "deployedId": "",
        "migration": {"configured": True, "status": "failed", "started": True, "databaseMayHaveChanged": True, "exitCode": 1},
        "restoration": {"attempted": False, "outcome": "not-required"},
    })
    assert notification_outputs(record) == {
        "deployment-outcome": "failed-before-rollout", "failed-phase": "migration", "failure-category": "migration",
        "migration-status": "failed", "restoration-outcome": "not-required",
    }


SUCCEEDED_MIGRATION = {"configured": True, "status": "succeeded", "started": True, "exitCode": 0}


def _failed(phase: str, category: str, attempted: bool, outcome: str) -> dict[str, Any]:
    return {
        "status": "failed", "failedPhase": phase, "failure": {"category": category, "message": "x"},
        "restoration": {"attempted": attempted, "outcome": outcome}, "migration": {"configured": False},
    }


@pytest.mark.parametrize(("result", "failure", "outcome", "migration", "restoration", "phase"), [
    (
        {"status": "succeeded", "restoration": {"attempted": False, "outcome": "not-required"}, "migration": SUCCEEDED_MIGRATION},
        None, "succeeded", "succeeded", "not-required", "",
    ),
    (
        {**_failed("health", "health", True, "restored"), "status": "restored-after-failure", "migration": SUCCEEDED_MIGRATION},
        None, "restored-after-failure", "succeeded", "restored", "health",
    ),
    (_failed("health", "restore", True, "failed"), None, "restoration-failed", "not-configured", "failed", "health"),
    (_failed("rollout", "rollout", False, "disabled"), None, "failed-restoration-disabled", "not-configured", "disabled", "rollout"),
    (
        _failed("health", "health", False, "no-previous-release"), None, "failed-no-previous-release", "not-configured", "no-previous-release",
        "health",
    ),
    (None, {"phase": "validate", "category": "validation", "message": "bad"}, "failed-before-rollout", "not-run", "not-required", "validate"),
    (None, {"phase": "transport", "category": "transport", "message": "SSH failed"}, "unknown", "unknown", "unknown", "transport"),
])
def test_classifies_deployment_outcomes_for_notifications(
    result: Any, failure: Any, outcome: str, migration: str, restoration: str, phase: str,
) -> None:
    outputs = notification_outputs(build_record({}, bundle=deploy_bundle(), result=result, failure=failure))
    assert outputs["deployment-outcome"] == outcome
    assert outputs["migration-status"] == migration
    assert outputs["restoration-outcome"] == restoration
    assert outputs["failed-phase"] == phase
    assert all(re.fullmatch("[a-z0-9-]*", value) for value in outputs.values())


def test_flags_a_transport_failure_as_possibly_having_changed_the_database() -> None:
    failure = {"phase": "transport", "category": "transport", "message": "x"}
    record = build_record({}, bundle=deploy_bundle(), result=None, failure=failure)
    assert contains(record["migration"], {"status": "unknown", "databaseMayHaveChanged": True})
    assert build_record({}, bundle=deploy_bundle(""), result=None, failure=failure)["migration"]["status"] == "not-configured"


def test_classifies_results_from_host_helpers_that_predate_devops_010_fields() -> None:
    assert classify_migration_status({"configured": True, "exitCode": 3, "timedOut": False}, "migration") == "failed"
    assert classify_migration_status({"configured": True, "exitCode": None, "timedOut": True}, "migration") == "timed-out"
    assert classify_migration_status({"configured": True, "exitCode": 0, "timedOut": False}, "health") == "succeeded"
    assert classify_migration_status({"configured": True, "exitCode": None, "timedOut": False}, "pull") == "not-run"
    assert classify_migration_status({"configured": False}, "pull") == "not-configured"
    assert classify_deployment_outcome({"status": "failed", "restoration": {"outcome": "surprise"}}) == "unknown"
    legacy = {**_failed("migration", "migration", False, "not-required"), "migration": {"configured": True, "exitCode": 2, "timedOut": False}}
    record = build_record({}, bundle=deploy_bundle(), result=legacy, failure=None)
    assert contains(record["migration"], {"status": "failed", "started": True, "databaseMayHaveChanged": True})


def test_keeps_a_failed_deployment_failed_and_never_copies_unexpected_or_secret_fields() -> None:
    result = {
        "status": "failed", "outcome": "succeeded", "failedPhase": "health",
        "failure": {"category": "health", "message": "api is unhealthy", "token": "dckr_pat_leak"},
        "restoration": {"attempted": True, "outcome": "restored", "reason": "ok", "password": "hunter2-leak"},
        "registry": {"token": "dckr_pat_leak"}, "migration": {**SUCCEEDED_MIGRATION, "env": {"DB_PASSWORD": "hunter2-leak"}},
    }
    record = build_record({}, bundle=deploy_bundle(), result=result, failure=None)
    assert (record["status"], record["outcome"]) == ("failed", "restored-after-failure")
    assert notification_outputs(record)["deployment-outcome"] != "succeeded"
    assert not re.search("dckr_pat_leak|hunter2-leak", json.dumps(record))
    tampered = notification_outputs({**record, "outcome": "evil\nname=value", "phase": "x;y"})
    assert contains(tampered, {"deployment-outcome": "unknown", "failed-phase": "unknown"})


# --- secret-free deployment report ---

ARTIFACT = "vps-deployment-record-example-backend-production-45027735800-2"
UNKNOWN_OUTPUTS = {
    "deployment-status": "failed", "deployed-id": "", "previous-deployment-id": "", "deployment-record-artifact": "",
    "deployment-outcome": "unknown", "failed-phase": "unknown", "failure-category": "unknown", "migration-status": "unknown",
    "restoration-outcome": "unknown",
}


def artifact_name(stack_name: str | None = "example-backend-production", run_id: str = "45027735800", run_attempt: str | None = "2") -> str:
    return record_artifact_name(stack_name=stack_name, run_id=run_id, run_attempt=run_attempt)


def round_trip(folder: Path, record: Any) -> LoadedRecord:
    write_file(folder, "deployment-record.json", record if isinstance(record, str) else json.dumps(record))
    return read_deployment_record(str(folder))


def test_derives_one_artifact_name_for_upload_and_download_from_public_identity_only() -> None:
    assert artifact_name() == ARTIFACT
    assert artifact_name("Bad Stack*", "1", "1") == "vps-deployment-record-invalid-stack-1-1"
    assert artifact_name("x", "1*", None) == "vps-deployment-record-x-0-1"
    # The name is used as a download pattern, so it must never contain glob syntax.
    for stack_name in ("a*", "a?", "[a]", "{a,b}", "!a", "a/b"):
        assert not re.search(r"[*?\[\]{}!/]", artifact_name(stack_name))


def test_round_trips_every_output_through_the_uploaded_record(tmp_path: Path) -> None:
    result = {
        "status": "succeeded", "deployedId": commit, "previousDeploymentId": "c" * 40,
        "restoration": {"attempted": False, "outcome": "not-required"}, "migration": SUCCEEDED_MIGRATION,
    }
    loaded = round_trip(tmp_path, build_record({}, bundle=deploy_bundle(), result=result, failure=None))
    assert loaded.present
    assert report_outputs(loaded, artifact_name()) == {
        "deployment-status": "succeeded", "deployed-id": commit, "previous-deployment-id": "c" * 40, "deployment-record-artifact": ARTIFACT,
        "deployment-outcome": "succeeded", "failed-phase": "", "failure-category": "", "migration-status": "succeeded",
        "restoration-outcome": "not-required",
    }


def test_reports_a_restored_rollout_from_the_record_without_claiming_success(tmp_path: Path) -> None:
    result = {
        **_failed("health", "health", True, "restored"), "status": "restored-after-failure", "deployedId": commit, "previousDeploymentId": "prev",
    }
    loaded = round_trip(tmp_path, build_record({}, bundle=deploy_bundle(), result=result, failure=None))
    assert contains(report_outputs(loaded, "rec"), {
        "deployment-status": "restored-after-failure", "deployed-id": "", "previous-deployment-id": "prev", "deployment-record-artifact": "rec",
        "deployment-outcome": "restored-after-failure", "failed-phase": "health", "restoration-outcome": "restored",
    })


def test_reports_unknown_when_the_deploy_job_ended_before_uploading_its_record(tmp_path: Path) -> None:
    loaded = read_deployment_record(str(tmp_path))
    assert loaded == LoadedRecord(present=False, record=None)
    assert report_outputs(loaded, "rec") == UNKNOWN_OUTPUTS


@pytest.mark.parametrize("content", [
    "{", "[]", {"schemaVersion": 2, "status": "succeeded"}, {"schemaVersion": True, "status": "succeeded"}, {"schemaVersion": 1, "status": "pwned"},
])
def test_treats_a_malformed_record_as_unknown_but_still_names_the_uploaded_artifact(tmp_path: Path, content: Any) -> None:
    loaded = round_trip(tmp_path, content)
    assert loaded == LoadedRecord(present=True, record=None)
    assert report_outputs(loaded, "rec") == {**UNKNOWN_OUTPUTS, "deployment-record-artifact": "rec"}


def test_rejects_a_record_that_is_not_a_regular_file(tmp_path: Path) -> None:
    (tmp_path / "deployment-record.json").mkdir()
    assert read_deployment_record(str(tmp_path)) == LoadedRecord(present=True, record=None)


def test_never_emits_multi_line_values_from_a_tampered_record() -> None:
    tampered = {
        "schemaVersion": 1, "status": "succeeded", "outcome": "succeeded", "deployedId": "a\nname=value", "previousDeploymentId": "b\rc",
        "phase": "", "failure": None, "migration": None, "restoration": None,
    }
    outputs = report_outputs(LoadedRecord(present=True, record=tampered), "rec")
    assert (outputs["deployed-id"], outputs["previous-deployment-id"]) == ("", "")
    assert not any("\n" in value or "\r" in value for value in outputs.values())


def test_keeps_outputs_intact_when_credentials_overlap_them(tmp_path: Path) -> None:
    # Regression for the masking defect: an ssh-user `deploy` is a substring of the artifact name,
    # and a registry username equal to the repository owner is a substring of owner-derived IDs.
    # The report job references no secrets, so neither value is masked.
    result = {
        "status": "succeeded", "deployedId": "example-backend-001", "previousDeploymentId": "example-backend-000",
        "restoration": {"attempted": False, "outcome": "not-required"}, "migration": SUCCEEDED_MIGRATION,
    }
    outputs = report_outputs(round_trip(tmp_path, build_record({}, bundle=deploy_bundle(), result=result, failure=None)), artifact_name())
    assert "deploy" in outputs["deployment-record-artifact"]
    assert outputs["deployed-id"] == "example-backend-001"
