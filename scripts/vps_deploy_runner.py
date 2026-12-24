#!/usr/bin/env python3
"""GitHub Actions runner helper for vps-deploy.yml.

Commands:
  inputs   validate workflow inputs and choose the manifest source
  prepare  validate the manifest and Compose files and write a non-secret bundle
  remote   send the bundle plus pull-only registry credentials over SSH stdin
  record   write the sanitized audit record and job summary (deploy job)
  record-artifact  name the audit record artifact (secret-free report job)
  report   export the workflow outputs from the downloaded record (secret-free report job)

Workflow inputs arrive as environment variables and are never evaluated as shell.
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import IO, Any

sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))

from toolkit_common import (  # noqa: E402
    WHITESPACE, configure_stdio, dump_json, is_absolute_path, is_integer, is_record, is_version, is_within, iso_timestamp, parse_json_strict,
    read_text, split_lines, to_text, utc_now, write_text,
)
from vps_deploy.config import DEPLOY_CONFIG_BYTES, apply_deploy_config  # noqa: E402
from vps_deploy.contract import (  # noqa: E402
    COMPOSE_FILE_BYTES, CONTROL_CHARACTERS, HEALTH_TIMEOUT, MANIFEST_BYTES, MIGRATION_TIMEOUT, SERVICE, STACK_NAME, DeployError,
    classify_deployment_outcome, classify_migration_status, fail, matches, parse_boolean_input, parse_component_service_map,
    parse_compose_file_list, parse_health_checks, parse_integer_input, parse_service_list, printable, select_manifest_source,
    validate_deployment_request, validate_environment, validate_release_manifest, validate_remote_deployment_path,
    validate_request_against_manifest, validate_stack_name,
)

Environment = Mapping[str, str]

_LABEL = r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?"
_HOSTNAME = re.compile(rf"(?=.{{1,253}}\Z){_LABEL}(?:\.{_LABEL})*")
_IPV6 = re.compile(r"[0-9A-Fa-f:]{2,39}")
_SSH_USER = re.compile(r"[a-z_][a-z0-9_-]{0,31}")
_PRIVATE_KEY = re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----\n.+\n-----END [A-Z ]*PRIVATE KEY-----", re.DOTALL)
_STATUSES = ("succeeded", "failed", "restored-after-failure")
_RECORD_FILE = "deployment-record.json"
_RECORD_BYTES = 1024 * 1024
_REMOTE_OUTPUT_BYTES = 1024 * 1024


def _directory(env: Environment) -> str:
    value = env.get("VPS_DEPLOY_DIRECTORY")
    if value is None:
        value = os.path.join(env["RUNNER_TEMP"], "vps-deploy") if env.get("RUNNER_TEMP") else ""
    if not value or not is_absolute_path(value):
        fail("internal", "VPS_DEPLOY_DIRECTORY or RUNNER_TEMP must be an absolute path")
    os.makedirs(value, mode=0o700, exist_ok=True)
    return value


def _output(env: Environment, name: str, value: Any) -> None:
    if not env.get("GITHUB_OUTPUT"):
        return
    rendered = to_text(value)
    if "\r" in rendered or "\n" in rendered:
        fail("internal", f"output {name} contains a newline")
    write_text(env["GITHUB_OUTPUT"], f"{name}={rendered}\n", append=True)


def _write_failure(env: Environment, error: Exception, phase: str) -> None:
    failure = {"category": "internal", "message": "vps-deploy runner helper failed"}
    if isinstance(error, DeployError):
        failure = {"category": error.category, "message": error.message[:500]}
    with contextlib.suppress(Exception):  # best effort: the original failure is already being reported
        write_text(os.path.join(_directory(env), "failure.json"), f"{dump_json({'phase': phase, **failure})}\n", mode=0o600)


# --- inputs and bundle ----------------------------------------------------------


def _caller_workspace(env: Environment) -> str:
    for name in ("CALLER_WORKSPACE", "GITHUB_WORKSPACE"):
        if name in env:
            return env[name]
    return os.getcwd()


def read_workspace_file(workspace: str, path: str, max_bytes: int, label: str = "compose file") -> str:
    root = os.path.realpath(workspace)
    candidate = os.path.normpath(os.path.join(root, path))
    name = f"{label} '{printable(path)}'"
    if not os.path.lexists(candidate):
        fail("validation", f"{name} does not exist in the caller checkout")
    if os.path.islink(candidate):
        fail("validation", f"{name} must not be a symbolic link")
    actual = os.path.realpath(candidate)
    if actual == root or not is_within(root, actual):
        fail("validation", f"{name} escapes the caller checkout")
    info = os.stat(actual)
    if not stat.S_ISREG(info.st_mode):
        fail("validation", f"{name} is not a regular file")
    if info.st_size > max_bytes:
        fail("validation", f"{name} exceeds {max_bytes} bytes")
    return read_text(actual)


def resolve_deployment_settings(env: Environment) -> Environment:
    """Inline inputs, or the deploy-config-path file's settings in their place."""
    return apply_deploy_config(
        env, lambda path: read_workspace_file(_caller_workspace(env), path, DEPLOY_CONFIG_BYTES, "deployment configuration"),
    )


@dataclass(frozen=True)
class DeployInputs:
    environment: str
    stack_name: str
    remote_deployment_path: str
    compose_files: list[str]
    component_service_map: dict[str, str]
    ssh_port: int
    migration_service: str
    migration_timeout_seconds: int
    health_services: list[str]
    health_checks: list[dict[str, Any]]
    health_timeout_seconds: int
    rollback_on_health_failure: bool
    manifest_artifact: str | None
    """Artifact to download, or None when the manifest is supplied inline."""


def validate_inputs(raw_env: Environment) -> DeployInputs:
    env = resolve_deployment_settings(raw_env)
    return DeployInputs(
        manifest_artifact=select_manifest_source(env.get("MANIFEST_JSON", ""), env.get("MANIFEST_ARTIFACT", "")),
        environment=validate_environment(env.get("ENVIRONMENT")),
        stack_name=validate_stack_name(env.get("STACK_NAME")),
        remote_deployment_path=validate_remote_deployment_path(env.get("REMOTE_DEPLOYMENT_PATH")),
        compose_files=parse_compose_file_list(env.get("COMPOSE_FILES")),
        component_service_map=parse_component_service_map(env.get("COMPONENT_SERVICE_MAP", "{}")),
        ssh_port=parse_integer_input(env.get("SSH_PORT", "22"), "ssh-port", (1, 65535)),
        migration_service=env.get("MIGRATION_SERVICE", "").strip(WHITESPACE),
        migration_timeout_seconds=parse_integer_input(env.get("MIGRATION_TIMEOUT_SECONDS", "600"), "migration-timeout-seconds", MIGRATION_TIMEOUT),
        health_services=parse_service_list(env.get("HEALTH_SERVICES", ""), "health-services"),
        health_checks=parse_health_checks(env.get("HEALTH_CHECKS", "[]")),
        health_timeout_seconds=parse_integer_input(env.get("HEALTH_TIMEOUT_SECONDS", "300"), "health-timeout-seconds", HEALTH_TIMEOUT),
        rollback_on_health_failure=parse_boolean_input(env.get("ROLLBACK_ON_HEALTH_FAILURE", "true"), "rollback-on-health-failure"),
    )


def _read_manifest_text(env: Environment, inputs: DeployInputs) -> str:
    if inputs.manifest_artifact is None:
        return env["MANIFEST_JSON"]
    folder = env.get("MANIFEST_ARTIFACT_DIRECTORY")
    if not folder:
        fail("internal", "MANIFEST_ARTIFACT_DIRECTORY is required for manifest-artifact")
    path = os.path.join(folder, "deployment-manifest.json")
    if os.path.islink(path) or not os.path.isfile(path):
        fail("validation", "manifest artifact does not contain a regular deployment-manifest.json file")
    if os.stat(path).st_size > MANIFEST_BYTES:
        fail("validation", "release manifest exceeds 256 KiB")
    return read_text(path)


def workflow_identity(env: Environment) -> dict[str, str]:
    return {
        "repository": env.get("CALLER_REPOSITORY", ""),
        "ref": env.get("CALLER_WORKFLOW_REF", ""),
        "sha": env.get("CALLER_SHA", ""),
        "runId": env.get("RUN_ID", ""),
        "runAttempt": env.get("RUN_ATTEMPT", ""),
        "actor": env.get("ACTOR", ""),
        "eventName": env.get("EVENT_NAME", ""),
        "toolkitRepository": env.get("TOOLKIT_REPOSITORY", ""),
        "toolkitSha": env.get("TOOLKIT_SHA", ""),
        "runUrl": f"{env.get('SERVER_URL', 'https://github.com')}/{env.get('CALLER_REPOSITORY', '')}/actions/runs/{env.get('RUN_ID', '')}",
    }


def prepare_bundle(env: Environment) -> dict[str, Any]:
    inputs = validate_inputs(env)
    if "DEPLOYMENT_ID" not in env:
        fail("validation", "deployment-id is required")
    workspace = _caller_workspace(env)
    request = validate_deployment_request({
        "version": 1,
        "environment": inputs.environment,
        "deploymentId": env["DEPLOYMENT_ID"],
        "stackName": inputs.stack_name,
        "remoteDeploymentPath": inputs.remote_deployment_path,
        "composeFiles": [{"path": path, "content": read_workspace_file(workspace, path, COMPOSE_FILE_BYTES)} for path in inputs.compose_files],
        "componentServiceMap": inputs.component_service_map,
        "migrationService": inputs.migration_service,
        "migrationTimeoutSeconds": inputs.migration_timeout_seconds,
        "healthServices": inputs.health_services,
        "healthChecks": inputs.health_checks,
        "healthTimeoutSeconds": inputs.health_timeout_seconds,
        "rollbackOnHealthFailure": inputs.rollback_on_health_failure,
        "workflow": workflow_identity(env),
    })
    release = validate_release_manifest(
        _read_manifest_text(env, inputs), deployment_id=request["deploymentId"], source_repository=request["workflow"]["repository"],
    )
    validate_request_against_manifest(request, release)
    return {"request": request, "manifest": release.canonical, "manifestSha256": release.sha256, "sshPort": inputs.ssh_port}


# --- SSH transport ----------------------------------------------------------------


@dataclass(frozen=True)
class SshTarget:
    key: str
    known_hosts: str


def _is_host(host: str) -> bool:
    # A dotted-quad address also satisfies the hostname grammar.
    return matches(_HOSTNAME, host) or (":" in host and matches(_IPV6, host))


def validate_ssh_target(*, host: Any, user: Any, private_key: str | None, known_hosts: str | None, port: int) -> SshTarget:
    if not isinstance(host, str) or not _is_host(host):
        fail("validation", "ssh-host must be a hostname or IP address")
    if not matches(_SSH_USER, user):
        fail("validation", "ssh-user must be a valid Linux account name")
    key = (private_key or "").replace("\r\n", "\n").strip(WHITESPACE)
    if not matches(_PRIVATE_KEY, key):
        fail("validation", "ssh-private-key must be a PEM/OpenSSH private key")
    entries = [line for line in split_lines(known_hosts) if not line.startswith("#")]
    if not entries:
        fail("validation", "ssh-known-hosts must contain at least one pinned host key")
    expected = host.lower() if port == 22 else f"[{host.lower()}]:{port}"
    matched = False
    for entry in entries:
        fields = entry.split()
        marker = fields.pop(0) if fields[0].startswith("@") else ""
        if marker not in ("", "@revoked", "@cert-authority"):
            fail("validation", "ssh-known-hosts contains an unsupported marker")
        if len(fields) < 3:
            fail("validation", "ssh-known-hosts contains a malformed entry")
        if fields[0].startswith("|1|"):  # hashed host names cannot be compared; ssh itself still enforces them
            matched = True
            continue
        if re.search(r"[*?!]", fields[0]):
            fail("validation", "ssh-known-hosts must pin explicit hosts; wildcard and negated patterns are not accepted")
        if not marker and expected in fields[0].lower().split(","):
            matched = True
    if not matched:
        fail("validation", "ssh-known-hosts has no entry for the configured ssh-host and ssh-port")
    return SshTarget(f"{key}\n", "\n".join(entries) + "\n")


def ssh_arguments(*, host: str, user: str, port: int, key_path: str, known_hosts_path: str) -> list[str]:
    options = (
        "IdentitiesOnly=yes", "IdentityAgent=none", "BatchMode=yes", "StrictHostKeyChecking=yes", f"UserKnownHostsFile={known_hosts_path}",
        "GlobalKnownHostsFile=/dev/null", "UpdateHostKeys=no", "PasswordAuthentication=no", "KbdInteractiveAuthentication=no",
        "ForwardAgent=no", "ForwardX11=no", "ClearAllForwardings=yes", "ConnectTimeout=30", "ServerAliveInterval=30",
        "ServerAliveCountMax=10", "LogLevel=ERROR",
    )
    return [
        "-F", "/dev/null", "-T", "-p", str(port), "-l", user, "-i", key_path,
        *(argument for option in options for argument in ("-o", option)),
        "--", host, "deploy",
    ]


def _parse_record(text: str) -> dict[str, Any] | None:
    try:
        value = parse_json_strict(text)
    except ValueError:
        return None
    return value if is_record(value) else None


def relay_stderr_line(line: str, log: Callable[[str], object] = print) -> None:
    text = line.strip(WHITESPACE)
    if not text:
        return
    event = _parse_record(text)
    if event and event.get("event") == "phase" and matches(re.compile(r"[a-z-]{1,32}"), event.get("phase")):
        log(f"vps-deploy: {event['phase']}")
    else:
        log(f"remote: {printable(text)[:300]}")


def parse_remote_result(stdout: str) -> dict[str, Any] | None:
    lines = split_lines(stdout)
    return _parse_record(lines[-1]) if lines else None


def _run_ssh(arguments: list[str], home: str, envelope: str) -> tuple[int, str]:
    environment = {"PATH": os.environ.get("PATH", os.defpath), "HOME": home}
    try:
        child = subprocess.Popen(["ssh", *arguments], env=environment, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    except OSError:
        return 255, ""
    assert child.stdin is not None and child.stdout is not None and child.stderr is not None
    captured = bytearray()

    def send(stream: IO[bytes]) -> None:
        with contextlib.suppress(OSError):  # a rejected connection closes stdin early
            stream.write(envelope.encode("utf-8"))
        with contextlib.suppress(OSError):
            stream.close()

    def receive(stream: IO[bytes]) -> None:
        while chunk := stream.read1(65536):  # type: ignore[attr-defined]
            if len(captured) < _REMOTE_OUTPUT_BYTES:
                captured.extend(chunk)

    threads = [
        threading.Thread(target=send, args=(child.stdin,), daemon=True),
        threading.Thread(target=receive, args=(child.stdout,), daemon=True),
    ]
    for thread in threads:
        thread.start()
    for line in child.stderr:
        relay_stderr_line(line.decode("utf-8", "replace"))
    code = child.wait()
    threads[1].join()
    return code, captured.decode("utf-8", "replace")


def _remote_command(env: Environment) -> int:
    folder = _directory(env)
    bundle = json.loads(read_text(os.path.join(folder, "bundle.json")))
    target = validate_ssh_target(
        host=env.get("SSH_HOST"), user=env.get("SSH_USER"), private_key=env.get("SSH_PRIVATE_KEY"), known_hosts=env.get("SSH_KNOWN_HOSTS"),
        port=bundle["sshPort"],
    )
    if not env.get("REGISTRY_USERNAME") or not env.get("REGISTRY_TOKEN"):
        fail("validation", "registry-username and registry-token are required")
    ssh_directory = tempfile.mkdtemp(prefix="ssh-", dir=folder)  # created 0700
    try:
        key_path = os.path.join(ssh_directory, "id")
        known_hosts_path = os.path.join(ssh_directory, "known_hosts")
        write_text(key_path, target.key, exclusive=True, mode=0o600)
        write_text(known_hosts_path, target.known_hosts, exclusive=True, mode=0o600)
        envelope = dump_json({
            "version": 1, "request": bundle["request"], "manifest": bundle["manifest"],
            "registry": {"username": env["REGISTRY_USERNAME"], "token": env["REGISTRY_TOKEN"]},
        })
        arguments = ssh_arguments(
            host=env["SSH_HOST"], user=env["SSH_USER"], port=bundle["sshPort"], key_path=key_path, known_hosts_path=known_hosts_path,
        )
        code, stdout = _run_ssh(arguments, ssh_directory, envelope)
    finally:
        shutil.rmtree(ssh_directory, ignore_errors=True)
    result = parse_remote_result(stdout)
    if result is None:
        fail(
            "transport",
            "SSH connection failed (host key verification, authentication, or network); no deployment result was returned"
            if code == 255 else f"the host returned no deployment result (exit {code})",
        )
    write_text(os.path.join(folder, "result.json"), f"{dump_json(result)}\n", mode=0o600)
    return 0 if result.get("status") == "succeeded" else 1


# --- audit record -------------------------------------------------------------------


def _text(value: Any, limit: int = 500) -> str:
    return CONTROL_CHARACTERS.sub("?", value)[:limit] if isinstance(value, str) else ""


def _first(*values: Any) -> Any:
    return next((value for value in values if value is not None), None)


def _integer(value: Any) -> int | None:
    return value if is_integer(value) else None


def _section(value: Any, key: str) -> dict[str, Any]:
    item = value.get(key) if is_record(value) else None
    return item if is_record(item) else {}


def _outcome(result: dict[str, Any] | None, failure: dict[str, Any] | None) -> str:
    """Outcome when the deployment did not succeed.

    Without a host result, runner-side validation failures happened before any
    connection (nothing changed); a transport failure leaves the host-side
    outcome unknown, so operators must consult the host history.
    """
    if result:
        if "restoration" not in result and "phase" not in result and result.get("status") == "failed":
            return "failed-before-rollout"
        return classify_deployment_outcome(result)
    return "failed-before-rollout" if failure and failure.get("phase") != "transport" else "unknown"


def _migration(result: dict[str, Any] | None, bundle: dict[str, Any] | None, failure: dict[str, Any] | None) -> dict[str, Any] | None:
    migration = _section(result, "migration")
    if migration:
        assert result is not None
        status = classify_migration_status(migration, _first(result.get("failedPhase"), result.get("phase")))
        started = migration.get("started")
        if not isinstance(started, bool):
            # Older host helpers do not report `started`; assume a migration that produced an outcome ran.
            started = status in ("failed", "timed-out", "succeeded")
        return {
            "configured": migration.get("configured") is True,
            "status": status,
            "started": started,
            "databaseMayHaveChanged": migration.get("databaseMayHaveChanged") is True or started,
            "exitCode": _integer(migration.get("exitCode")),
            "timedOut": migration.get("timedOut") is True,
            "durationSeconds": _integer(migration.get("durationSeconds")),
        }
    if not bundle:
        return None
    service = _section(bundle, "request").get("migrationService")
    configured = isinstance(service, str) and service != ""
    # No host result: before connection nothing ran; after a transport failure the migration may have run.
    unknown = configured and not result and bool(failure) and (failure or {}).get("phase") == "transport"
    return {
        "configured": configured,
        "status": ("unknown" if unknown else "not-run") if configured else "not-configured",
        "started": False, "databaseMayHaveChanged": unknown, "exitCode": None, "timedOut": False, "durationSeconds": None,
    }


def build_record(
    env: Environment, *, bundle: dict[str, Any] | None, result: dict[str, Any] | None, failure: dict[str, Any] | None,
) -> dict[str, Any]:
    """Sanitized audit record: only known fields are copied, never whole objects."""
    host = result or {}
    request = _section(bundle, "request")
    status = host.get("status") if host.get("status") in _STATUSES else "failed"
    generations = {
        service: {
            "pending": _text(item.get("pending"), 40), "previousCurrent": _text(item.get("previousCurrent"), 40),
            "activated": item.get("activated") is True,
        }
        for service, item in _section(host, "secrets").items() if matches(SERVICE, service) and is_record(item)
    }
    reported_failure = _section(host, "failure") or failure
    restoration = _section(host, "restoration")
    health = _section(host, "health")
    return {
        "schemaVersion": 1,
        "status": status,
        "outcome": "succeeded" if status == "succeeded" else _outcome(result, failure),
        "stackName": _text(_first(request.get("stackName"), host.get("stackName"), env.get("STACK_NAME")), 64),
        "environment": _text(_first(request.get("environment"), env.get("ENVIRONMENT")), 64),
        "deploymentId": _text(_first(request.get("deploymentId"), env.get("DEPLOYMENT_ID")), 128),
        "deployedId": _text(host.get("deployedId"), 128) if status == "succeeded" else "",
        "previousDeploymentId": _text(host.get("previousDeploymentId"), 128),
        "manifestSha256": _text(_first(host.get("manifestSha256"), (bundle or {}).get("manifestSha256")), 64),
        "phase": _text(_first(host.get("failedPhase"), host.get("phase"), (failure or {}).get("phase")), 32),
        "failure": {
            "category": _text(reported_failure.get("category"), 32), "message": _text(reported_failure.get("message")),
        } if reported_failure else None,
        "restoration": {
            "attempted": restoration.get("attempted") is True,
            "outcome": _text(restoration.get("outcome"), 40),
            "targetDeploymentId": _text(restoration.get("targetDeploymentId"), 128),
            "reason": _text(restoration.get("reason")),
        } if restoration else None,
        "migration": _migration(result, bundle, failure),
        "health": {
            "healthy": health.get("healthy") is True, "reason": _text(health.get("reason")),
            "durationSeconds": _integer(health.get("durationSeconds")),
        } if health else None,
        "runtimeSecretGenerations": generations,
        "release": _text(host.get("release"), 200),
        "workflow": workflow_identity(env),
        "recordedAt": iso_timestamp(utc_now()),
    }


def record_artifact_name(*, stack_name: str | None, run_id: str | None, run_attempt: str | None) -> str:
    """Audit record artifact name.

    The deploy job (upload) and the secret-free report job (download) both
    derive it from the same stack-name input and run identity, so the report job
    never needs an output from the secret-bearing job.
    """
    digits = re.compile(r"[0-9]{1,20}")
    stack = stack_name if matches(STACK_NAME, stack_name) else "invalid-stack"
    run = run_id if matches(digits, run_id) else "0"
    attempt = run_attempt if matches(digits, run_attempt) else "1"
    return f"vps-deployment-record-{stack}-{run}-{attempt}"


def _artifact_name(env: Environment) -> str:
    return record_artifact_name(stack_name=env.get("STACK_NAME"), run_id=env.get("RUN_ID"), run_attempt=env.get("RUN_ATTEMPT"))


def _record_summary(record: Mapping[str, Any]) -> str:
    migration, failure, restoration = record["migration"], record["failure"], record["restoration"]
    lines = [
        f"### VPS deployment: {record['status']}", "",
        "| Field | Value |", "| --- | --- |",
        f"| Outcome | `{record['outcome']}` |",
        f"| Stack | `{record['stackName']}` |", f"| Environment | `{record['environment']}` |",
        f"| Deployment ID | `{record['deploymentId']}` |", f"| Previous deployment | `{record['previousDeploymentId'] or 'none'}` |",
        f"| Manifest SHA-256 | `{record['manifestSha256'] or 'n/a'}` |",
    ]
    if migration:
        exit_code = "" if migration["exitCode"] is None else f" (exit {migration['exitCode']})"
        lines.append(f"| Migration | `{migration['status']}`{exit_code} |")
    if failure:
        message = failure["message"].replace("|", "\\|")
        lines += [f"| Failed phase | `{record['phase']}` |", f"| Failure | {message} |"]
    if restoration and (restoration["attempted"] or restoration["outcome"] == "no-previous-release"):
        lines.append(f"| Restoration | {restoration['outcome']} |")
    if record["status"] != "succeeded" and migration and migration["databaseMayHaveChanged"]:
        lines += [
            "",
            "> **Database caution:** the migration started, so the database may have been changed. Restoration never reverses migrations; "
            "assess the schema before redeploying.",
        ]
    return "\n".join(lines) + "\n"


def _record_command(env: Environment) -> int:
    folder = _directory(env)

    def load(name: str) -> dict[str, Any] | None:
        try:
            return _parse_record(read_text(os.path.join(folder, name)))
        except OSError:
            return None

    record = build_record(env, bundle=load("bundle.json"), result=load("result.json"), failure=load("failure.json"))
    write_text(os.path.join(folder, _RECORD_FILE), f"{json.dumps(record, ensure_ascii=False, indent=2)}\n", mode=0o600)
    # Step outputs only: they drive the upload and the final status gate inside the
    # deploy job. Workflow outputs come from the secret-free report job.
    _output(env, "deployment-status", record["status"])
    _output(env, "record-artifact", _artifact_name(env))
    if env.get("GITHUB_STEP_SUMMARY"):
        write_text(env["GITHUB_STEP_SUMMARY"], _record_summary(record), append=True)
    if record["failure"]:
        message = record["failure"]["message"]
        print(f"vps-deploy {record['status']} ({record['outcome']}) in phase '{record['phase']}': {message}", file=sys.stderr)
    restoration = record["restoration"]
    if restoration and restoration["attempted"]:
        reason = f" - {restoration['reason']}" if restoration["reason"] else ""
        print(f"vps-deploy restoration: {restoration['outcome']}{reason}", file=sys.stderr)
    return 0


# --- secret-free report -----------------------------------------------------------


def notification_outputs(record: Mapping[str, Any]) -> dict[str, str]:
    """Non-sensitive, single-line values for caller-owned failure notification jobs."""

    def token(value: Any, fallback: str = "unknown") -> str:
        return value if matches(re.compile(r"[a-z0-9-]{1,40}"), value) else fallback

    nothing_to_restore = record.get("outcome") in ("succeeded", "failed-before-rollout")
    return {
        "deployment-outcome": token(record.get("outcome")),
        "failed-phase": "" if record.get("status") == "succeeded" else token(record.get("phase")),
        "failure-category": token(_section(record, "failure").get("category")) if record.get("failure") else "",
        "migration-status": token(_section(record, "migration").get("status")),
        "restoration-outcome": token(_section(record, "restoration").get("outcome"), "not-required" if nothing_to_restore else "unknown"),
    }


@dataclass(frozen=True)
class LoadedRecord:
    """`present` is False when no artifact was downloaded (the deploy job ended
    before uploading it); `record` is None when it is not a well-formed version-1 record."""

    present: bool
    record: dict[str, Any] | None


def read_deployment_record(folder: str) -> LoadedRecord:
    path = os.path.join(folder, _RECORD_FILE)
    try:
        info = os.lstat(path)
    except OSError:
        return LoadedRecord(False, None)
    if not stat.S_ISREG(info.st_mode) or info.st_size > _RECORD_BYTES:
        return LoadedRecord(True, None)
    try:
        record = _parse_record(read_text(path))
    except OSError:
        record = None
    if record is None or not is_version(record.get("schemaVersion"), 1) or record.get("status") not in _STATUSES:
        return LoadedRecord(True, None)
    return LoadedRecord(True, record)


def report_outputs(loaded: LoadedRecord, artifact_name: str) -> dict[str, str]:
    """The nine workflow outputs.

    Without a usable record nothing is known about the host, so the outcome is
    `unknown` and the status is never `succeeded`.
    """
    artifact = artifact_name if loaded.present else ""
    record = loaded.record
    if record is None:
        return {
            "deployment-status": "failed", "deployed-id": "", "previous-deployment-id": "", "deployment-record-artifact": artifact,
            "deployment-outcome": "unknown", "failed-phase": "unknown", "failure-category": "unknown", "migration-status": "unknown",
            "restoration-outcome": "unknown",
        }

    def identifier(value: Any) -> str:
        return value if isinstance(value, str) and len(value) <= 128 and not CONTROL_CHARACTERS.search(value) else ""

    return {
        "deployment-status": record["status"],
        "deployed-id": identifier(record.get("deployedId")) if record["status"] == "succeeded" else "",
        "previous-deployment-id": identifier(record.get("previousDeploymentId")),
        "deployment-record-artifact": artifact,
        **notification_outputs(record),
    }


def _report_command(env: Environment) -> int:
    folder = env.get("VPS_DEPLOY_RECORD_DIRECTORY")
    if not folder or not is_absolute_path(folder):
        fail("internal", "VPS_DEPLOY_RECORD_DIRECTORY must be an absolute path")
    name = _artifact_name(env)
    loaded = read_deployment_record(folder)
    if not loaded.present:
        print(
            f"::warning::Deployment record '{name}' was not uploaded; the deploy job ended before recording. "
            "Reporting outcome 'unknown'; consult the host history before retrying."
        )
    elif loaded.record is None:
        print(f"::warning::Deployment record '{name}' is not a valid version-1 record. Reporting outcome 'unknown'.")
    outputs = report_outputs(loaded, name)
    for key, value in outputs.items():
        _output(env, key, value)
    print(f"vps-deploy report: status={outputs['deployment-status']} outcome={outputs['deployment-outcome']}")
    return 0


# --- command line -------------------------------------------------------------------


def _inputs_command(env: Environment) -> int:
    _output(env, "manifest-artifact", validate_inputs(env).manifest_artifact)
    return 0


def _prepare_command(env: Environment) -> int:
    bundle = prepare_bundle(env)
    write_text(os.path.join(_directory(env), "bundle.json"), f"{dump_json(bundle)}\n", mode=0o600)
    request = bundle["request"]
    print(f"Validated release {request['deploymentId']} (manifest sha256 {bundle['manifestSha256']}) for stack {request['stackName']}")
    return 0


def _record_artifact_command(env: Environment) -> int:
    _output(env, "record-artifact", _artifact_name(env))
    return 0


_COMMANDS: dict[str, Callable[[Environment], int]] = {
    "inputs": _inputs_command,
    "prepare": _prepare_command,
    "remote": _remote_command,
    "record": _record_command,
    "record-artifact": _record_artifact_command,
    "report": _report_command,
}


def main(argv: list[str], env: Environment) -> int:
    configure_stdio()
    command = argv[0] if argv else ""
    try:
        if command not in _COMMANDS:
            fail("usage", f"usage: vps_deploy_runner.py <{'|'.join(_COMMANDS)}>")
        return _COMMANDS[command](env)
    except Exception as error:  # noqa: BLE001 - report one sanitized line, never a traceback
        _write_failure(env, error, "transport" if command == "remote" else "validate")
        message = error.message if isinstance(error, DeployError) else "unexpected runner helper failure"
        print(f"vps-deploy: {message}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:], dict(os.environ)))
