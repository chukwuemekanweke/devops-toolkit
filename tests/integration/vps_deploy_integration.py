"""Real Linux/Docker Compose integration checks for vps-deploy.

Invoked by vps-deploy-linux.sh inside a disposable privileged host; every check
must pass and none may be skipped.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import stat
import subprocess
import sys
import traceback
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

WORK = Path("/work")
sys.path.insert(0, str(WORK / "scripts"))

from vps_deploy.compose_policy import PolicyContext, select_long_running_services, validate_merged_config  # noqa: E402
from vps_deploy.contract import DeployError  # noqa: E402
from vps_deploy.engine import DeploymentEngine  # noqa: E402
from vps_deploy.registry import SecretService, validate_registry  # noqa: E402
from vps_deploy.secrets import CliRuntimeSecrets  # noqa: E402
from vps_deploy_host import create_engine  # noqa: E402

DIGESTS: dict[str, str] = json.loads(Path("/itest/digests.json").read_text())
HELPER = str(WORK / "scripts" / "runtime_secrets_cli.py")
CREDENTIALS = "/etc/itest-credentials"
BACKEND = Path("/srv/itest-backend/production")
FRONTEND = Path("/srv/itest-frontend/production")
SECRETS = Path("/run/runtime-secrets/itest-backend/prd")
UNAVAILABLE = Path("/etc/doppler-stub/unavailable")
REGISTRY_TOKEN = "itest-pull-token-synthetic"

Check = Callable[[], None]
CHECKS: list[tuple[str, Check]] = []
current = ""  # deployment id of the active backend release
frontend_web = ""  # container id of the frontend service
sequence = 0


def check(name: str) -> Callable[[Check], Check]:
    """Register a check. They share one host and run in declaration order."""
    def register(action: Check) -> Check:
        CHECKS.append((name, action))
        return action
    return register


def expect(condition: object, message: object = "") -> None:
    """Unlike `assert`, never compiled out by -O."""
    if not condition:
        raise AssertionError(message)


def equal(actual: object, expected: object, message: object = "") -> None:
    expect(actual == expected, f"{message}: expected {expected!r}, got {actual!r}")


def run(command: Sequence[str], env: Mapping[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    return subprocess.run(command, capture_output=True, text=True, env=env, stdin=subprocess.DEVNULL, check=False)


def sh(*command: str, env: Mapping[str, str] | None = None) -> str:
    result = run(command, env)
    expect(result.returncode == 0, f"{command} exited with {result.returncode}: {result.stdout}{result.stderr}")
    return result.stdout.strip()


def write_root_file(path: str | Path, content: str, mode: int = 0o644) -> None:
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True, mode=0o755)
    target.write_text(content)
    target.chmod(mode)


# --- host setup ----------------------------------------------------------------

DOPPLER_STUB = """#!/bin/sh
if [ "$1" = "--version" ]; then echo "v3.77.0"; exit 0; fi
[ "$*" = "secrets download --no-file --no-fallback --format json" ] || { echo "unexpected arguments" >&2; exit 64; }
[ -f /etc/doppler-stub/unavailable ] && { echo "Unable to reach Doppler: connection refused" >&2; exit 1; }
case "$DOPPLER_TOKEN" in ""|*[!a-z0-9-]*) echo "401 invalid token" >&2; exit 1;; esac
[ -f "/etc/doppler-stub/$DOPPLER_TOKEN.json" ] || { echo "401 unauthorized" >&2; exit 1; }
cat "/etc/doppler-stub/$DOPPLER_TOKEN.json"
"""


def payload(service: str, values: Mapping[str, str]) -> None:
    document = {"DOPPLER_PROJECT": "itest-backend", "DOPPLER_CONFIG": f"prd_{service}", "DOPPLER_ENVIRONMENT": "prd", **values}
    write_root_file(f"/etc/doppler-stub/tok-{service}.json", json.dumps(document), 0o600)


def mount_secret_tmpfs() -> None:
    root = "/run/runtime-secrets"
    Path(root).mkdir(parents=True, exist_ok=True)
    run(["umount", root])
    sh("mount", "-t", "tmpfs", "-o", "mode=0755,nodev,nosuid,noexec,size=16M", "tmpfs", root)
    for path in (SECRETS.parent, SECRETS):
        path.mkdir()
        path.chmod(0o711)


def set_stack_env(health_path: str = "/health", migration_exit: int = 0, migration_sleep: int = 0) -> None:
    write_root_file(BACKEND / "stack.env", f"HEALTH_PATH={health_path}\nMIGRATION_EXIT={migration_exit}\nMIGRATION_SLEEP={migration_sleep}\n")


def setup_host() -> None:
    write_root_file("/usr/local/bin/doppler", DOPPLER_STUB, 0o755)
    for identifier, service, gid, key in (("itb-api", "api", 31101, "API__KEY"), ("itb-mig", "migrator", 31102, "DB__OWNER")):
        write_root_file(f"/etc/runtime-secrets/manifests/itest-{service}.json", json.dumps({
            "version": 1, "secrets": [{"name": key, "required": True, "allowEmpty": False, "maxBytes": 256}],
        }))
        write_root_file(f"/etc/runtime-secrets/instances/{identifier}.json", json.dumps({
            "version": 1, "application": "itest-backend", "environment": "prd", "service": service,
            "expectedDopplerProject": "itest-backend", "expectedDopplerConfig": f"prd_{service}",
            "outputDirectory": str(SECRETS / service), "serviceGroupId": gid,
            "keyManifestPath": f"/etc/runtime-secrets/manifests/itest-{service}.json", "providerRetries": 0, "providerTimeoutSeconds": 10,
        }))
        write_root_file(f"{CREDENTIALS}/{identifier}.token", f"tok-{service}\n", 0o600)
    payload("api", {"API__KEY": "api-secret-one"})
    payload("migrator", {"DB__OWNER": "owner-secret-one"})
    mount_secret_tmpfs()
    write_root_file("/etc/vps-deploy/stacks/itest-backend.json", json.dumps({
        "version": 1, "stackName": "itest-backend", "environment": "production", "deploymentPath": str(BACKEND),
        "allowedSourceRepositories": ["itest/backend"], "allowedImageRepositories": ["docker.io/itest/"],
        "runtimeSecrets": {"services": {"api": {"instance": "itb-api"}, "migrator": {"instance": "itb-mig", "startAtBoot": False}}},
        "lockTimeoutSeconds": 600,
    }))
    write_root_file("/etc/vps-deploy/stacks/itest-frontend.json", json.dumps({
        "version": 1, "stackName": "itest-frontend", "environment": "production", "deploymentPath": str(FRONTEND),
        "allowedSourceRepositories": ["itest/frontend"], "allowedImageRepositories": ["docker.io/itest/app"],
    }))
    for path in (BACKEND, FRONTEND):
        path.mkdir(parents=True, exist_ok=True)
        path.chmod(0o750)
    set_stack_env()


# --- deployments ---------------------------------------------------------------

BACKEND_COMPOSE = """services:
  api:
    user: "10001"
    group_add: ["31101"]
    read_only: true
    restart: "no"
    security_opt: ["no-new-privileges:true"]
    healthcheck:
      test: ["CMD", "wget", "-q", "-O", "/dev/null", "http://127.0.0.1:8080${HEALTH_PATH:-/health}"]
      interval: 1s
      timeout: 2s
      retries: 3
      start_period: 1s
    ports: ["127.0.0.1:18080:8080"]
    volumes:
      - type: bind
        source: /run/runtime-secrets/itest-backend/prd/api/current
        target: /run/secrets/app
        read_only: true
        bind:
          create_host_path: false
    networks: [private]
  worker:
    user: "10001"
    read_only: true
    command: ["sh", "-c", "while true; do sleep 3600; done"]
    networks: [private]@EXTRA_WORKER@
  migrator:
    profiles: ["migration"]
    user: "10001"
    group_add: ["31102"]
    restart: "no"
    security_opt: ["no-new-privileges:true"]
    environment:
      MIGRATION_EXIT: "${MIGRATION_EXIT:-0}"
      MIGRATION_SLEEP: "${MIGRATION_SLEEP:-0}"
    volumes:
      - type: bind
        source: /run/runtime-secrets/itest-backend/prd/migrator/current
        target: /run/secrets/app
        read_only: true
        bind:
          create_host_path: false
    networks: [private]
networks:
  private: {}
"""

FRONTEND_COMPOSE = """services:
  web:
    user: "10001"
    read_only: true
    restart: unless-stopped
    ports: ["127.0.0.1:18090:8080"]
    healthcheck:
      test: ["CMD", "wget", "-q", "-O", "/dev/null", "http://127.0.0.1:8080/health"]
      interval: 1s
      timeout: 2s
      retries: 3
      start_period: 1s
"""


def backend_compose(extra_worker: str = "") -> str:
    return BACKEND_COMPOSE.replace("@EXTRA_WORKER@", extra_worker)


def replaced(text: str, old: str, new: str) -> str:
    """A fixture edit that must apply, so a check cannot silently test the unmodified document."""
    expect(old in text, f"fixture no longer contains {old!r}")
    return text.replace(old, new)


def workflow(repository: str) -> dict[str, str]:
    return {
        "repository": repository, "ref": f"{repository}/.github/workflows/deploy.yml@refs/heads/main", "sha": "a" * 40, "runId": "1",
        "runAttempt": "1", "actor": "itest", "eventName": "workflow_dispatch", "toolkitRepository": "itest/devops-toolkit",
        "toolkitSha": "b" * 40, "runUrl": f"https://github.com/{repository}/actions/runs/1",
    }


def backend_manifest(identifier: str, app: str = "v1", missing: bool = False) -> dict[str, Any]:
    return {
        "schema_version": "1.0", "deployment_id": identifier, "source_repository": "itest/backend", "source_commit": "c" * 40,
        "build_reference": "https://github.com/itest/backend/actions/runs/1", "created_at": "2026-11-22T00:00:00Z",
        "components": [
            {"name": "api", "image": "docker.io/itest/app", "digest": f"sha256:{'0' * 64}" if missing else DIGESTS[f"app-{app}"]},
            {"name": "worker", "image": "docker.io/itest/app", "digest": DIGESTS["app-v1"]},
            {"name": "migrator", "image": "docker.io/itest/migrator", "digest": DIGESTS["migrator-v1"]},
        ],
    }


def backend_envelope(
    identifier: str, *, app: str = "v1", missing: bool = False, compose: str | None = None, migration_timeout: int = 60,
    health_services: Sequence[str] = ("api",), manifest: Mapping[str, Any] | None = None,
) -> str:
    return json.dumps({
        "version": 1,
        "request": {
            "version": 1, "environment": "production", "deploymentId": identifier, "stackName": "itest-backend",
            "remoteDeploymentPath": str(BACKEND),
            "composeFiles": [{"path": "deploy/compose.production.yml", "content": backend_compose() if compose is None else compose}],
            "componentServiceMap": {}, "migrationService": "migrator", "migrationTimeoutSeconds": migration_timeout,
            "healthServices": list(health_services), "healthChecks": [{"name": "api", "url": "http://127.0.0.1:18080/version"}],
            "healthTimeoutSeconds": 30, "rollbackOnHealthFailure": True, "workflow": workflow("itest/backend"),
        },
        "manifest": json.dumps(manifest or backend_manifest(identifier, app, missing)),
        "registry": {"username": "itest-reader", "token": REGISTRY_TOKEN},
    })


def backend_engine() -> DeploymentEngine:
    secrets = CliRuntimeSecrets(helper=HELPER, credential_directory=CREDENTIALS)
    return create_engine("itest-backend", secrets=secrets, progress=lambda event: None)


def deploy(identifier: str, **options: Any) -> dict[str, Any]:
    return backend_engine().deploy(backend_envelope(identifier, **options))


def next_id() -> str:
    global sequence
    sequence += 1
    return f"itest-{sequence:03d}"


def container(project: str, service: str) -> str:
    return sh(
        "docker", "ps", "-a", "-q", "--no-trunc", "--filter", f"label=com.docker.compose.project={project}",
        "--filter", f"label=com.docker.compose.service={service}", "--filter", "label=com.docker.compose.oneoff=False",
    )


def inspect(identifier: str, template: str) -> str:
    return sh("docker", "inspect", "-f", template, identifier)


def state(identifier: str) -> str:
    return inspect(identifier, "{{.State.Status}}")


def image_of(identifier: str) -> str:
    return inspect(identifier, "{{.Config.Image}}")


def api_secret(identifier: str) -> str:
    return sh("docker", "exec", identifier, "cat", "/run/secrets/app/API__KEY")


def active() -> dict[str, Any]:
    record: dict[str, Any] = json.loads((BACKEND / "active.json").read_text())
    return record


def pointer(service: str, name: str) -> str:
    return os.readlink(SECRETS / service / name)


def mode(path: Path) -> str:
    return format(stat.S_IMODE(path.stat().st_mode), "o")


def expect_unchanged(phase: str, identifier: str, **options: Any) -> dict[str, Any]:
    """A deployment that must fail in `phase` without touching the running release."""
    api, generation = container("itest-backend", "api"), pointer("api", "current")
    result = deploy(identifier, **options)
    equal(result["status"], "failed", result)
    equal(result["failedPhase"], phase, result["failure"])
    equal(result["restoration"]["outcome"], "not-required")
    equal(container("itest-backend", "api"), api, "running container changed")
    equal(state(api), "running")
    equal(pointer("api", "current"), generation, "current generation changed")
    expect(not os.path.lexists(SECRETS / "api" / "pending"), "pending generation left behind")
    equal(active()["deploymentId"], current)
    return result


# --- checks --------------------------------------------------------------------


@check("first backend deployment succeeds with migration, secrets and health")
def first_deployment() -> None:
    global current
    identifier = next_id()
    result = deploy(identifier, health_services=())
    equal(result["failure"], None)
    equal(result["status"], "succeeded")
    equal(result["previousDeploymentId"], "")
    equal(result["migration"]["exitCode"], 0)
    api = container("itest-backend", "api")
    equal(state(api), "running")
    equal(api_secret(api), "api-secret-one")
    equal(image_of(api), f"docker.io/itest/app@{DIGESTS['app-v1']}")
    equal(container("itest-backend", "migrator"), "", "migration container must be removed after success")
    current = identifier


@check("deployment state uses restricted permissions, write-once manifests and sanitized history")
def state_permissions() -> None:
    release = BACKEND / active()["release"]
    equal(mode(BACKEND), "750")
    equal(mode(BACKEND / "active.json"), "640")
    equal(mode(BACKEND / "manifests" / f"{current}.json"), "444")
    equal(mode(release / "compose-1.yml"), "440")
    equal(mode(release / "images.override.json"), "440")
    expect(not (BACKEND / "lock").exists(), "stack lock left behind")
    history = (BACKEND / "history" / "deployments.jsonl").read_text()
    for forbidden in (REGISTRY_TOKEN, "itest-reader", "api-secret-one", "owner-secret-one"):
        expect(forbidden not in history, forbidden)
    expect(re.search(r"gen-\d{8}T\d{6}Z-[a-f0-9]{8}", history), "history records no generation")
    expect(not Path("/root/.docker/config.json").exists(), "registry credentials must not persist in root's Docker config")
    equal(list(Path("/run").glob("vps-deploy-registry-*")), [])


@check("docker inspect exposes neither secret values nor provider tokens")
def inspect_exposure() -> None:
    document = sh("docker", "inspect", container("itest-backend", "api"))
    for forbidden in ("api-secret-one", "owner-secret-one", "tok-api", "DOPPLER_TOKEN"):
        expect(forbidden not in document, forbidden)


@check("end-to-end SSH deployment through the forced command and sudo policy")
def ssh_deployment() -> None:
    global frontend_web
    write_root_file("/itest/frontend/deploy/compose.yml", FRONTEND_COMPOSE)
    manifest = {
        "schema_version": "1.0", "deployment_id": "fe-001", "source_repository": "itest/frontend", "source_commit": "d" * 40,
        "build_reference": "https://github.com/itest/frontend/actions/runs/7", "created_at": "2026-11-22T00:00:00Z",
        "components": [{"name": "web", "image": "docker.io/itest/app", "digest": DIGESTS["app-v1"]}],
    }
    ssh, runner_directory = Path("/itest/ssh"), Path("/itest/runner")
    env = {
        "PATH": os.environ["PATH"], "VPS_DEPLOY_DIRECTORY": str(runner_directory), "ENVIRONMENT": "production", "DEPLOYMENT_ID": "fe-001",
        "STACK_NAME": "itest-frontend", "MANIFEST_JSON": json.dumps(manifest), "MANIFEST_ARTIFACT": "", "COMPOSE_FILES": "deploy/compose.yml",
        "COMPONENT_SERVICE_MAP": "{}", "REMOTE_DEPLOYMENT_PATH": str(FRONTEND), "SSH_PORT": "2222",
        "MIGRATION_SERVICE": "", "MIGRATION_TIMEOUT_SECONDS": "600", "HEALTH_SERVICES": "",
        "HEALTH_CHECKS": '[{"name":"web","url":"http://127.0.0.1:18090/health"}]',
        "HEALTH_TIMEOUT_SECONDS": "30", "ROLLBACK_ON_HEALTH_FAILURE": "true", "CALLER_WORKSPACE": "/itest/frontend",
        "CALLER_REPOSITORY": "itest/frontend", "CALLER_SHA": "d" * 40,
        "CALLER_WORKFLOW_REF": "itest/frontend/.github/workflows/deploy.yml@refs/heads/main",
        "RUN_ID": "7", "RUN_ATTEMPT": "1", "ACTOR": "itest", "EVENT_NAME": "push", "SERVER_URL": "https://github.com",
        "TOOLKIT_REPOSITORY": "itest/devops-toolkit", "TOOLKIT_SHA": "b" * 40,
        "SSH_HOST": "127.0.0.1", "SSH_USER": "vps-deploy", "SSH_PRIVATE_KEY": (ssh / "itest-frontend").read_text(),
        "SSH_KNOWN_HOSTS": (ssh / "known_hosts").read_text(), "REGISTRY_USERNAME": "itest-reader", "REGISTRY_TOKEN": REGISTRY_TOKEN,
    }

    def runner(command: str, **overrides: str) -> subprocess.CompletedProcess[str]:
        return run(["python3", "-I", str(WORK / "scripts" / "vps_deploy_runner.py"), command], {**env, **overrides})

    def runner_succeeds(command: str, **overrides: str) -> None:
        result = runner(command, **overrides)
        equal(result.returncode, 0, f"{command}: {result.stdout}{result.stderr}")

    runner_succeeds("inputs")
    runner_succeeds("prepare")
    runner_succeeds("remote")
    result = json.loads((runner_directory / "result.json").read_text())
    equal(result["status"], "succeeded", result["failure"])
    runner_succeeds("record", GITHUB_OUTPUT=str(runner_directory / "outputs"))
    expect("deployment-status=succeeded" in (runner_directory / "outputs").read_text(), "missing deployment-status output")
    expect(REGISTRY_TOKEN not in (runner_directory / "deployment-record.json").read_text(), "registry token leaked into the record")
    frontend_web = container("itest-frontend", "web")
    equal(state(frontend_web), "running")

    wrong_host = runner("remote", SSH_KNOWN_HOSTS=(ssh / "wrong_known_hosts").read_text())
    expect(wrong_host.returncode != 0, "an unpinned host key must be rejected")
    expect("SSH connection failed" in wrong_host.stderr, wrong_host.stderr)
    cross_stack = runner("remote", SSH_PRIVATE_KEY=(ssh / "itest-backend").read_text())
    expect(cross_stack.returncode != 0, "a key bound to another stack must not deploy this stack")
    expect("bound to this deploy identity" in (runner_directory / "result.json").read_text(), "unexpected cross-stack rejection")
    shell = run([
        "ssh", "-F", "/dev/null", "-T", "-p", "2222", "-i", str(ssh / "itest-frontend"), "-o", "StrictHostKeyChecking=yes",
        "-o", f"UserKnownHostsFile={ssh / 'known_hosts'}", "-o", "BatchMode=yes", "vps-deploy@127.0.0.1", "id; cat /etc/shadow",
    ])
    equal(shell.returncode, 2, "arbitrary remote commands must be refused")
    expect("only the deploy operation" in shell.stdout, shell.stdout)
    host = "/usr/bin/python3 -I /opt/vps-deploy/scripts/vps_deploy_host.py"
    for forbidden in ("/bin/sh -c id", "/usr/bin/python3 -c pass", f"{host} stop --stack itest-frontend", f"{host} deploy --stack other"):
        attempt = run(["su", "-s", "/bin/sh", "vps-deploy", "-c", f"sudo -n {forbidden}"])
        expect(attempt.returncode != 0 and "password is required" in attempt.stderr, f"sudo must refuse: {forbidden}: {attempt.stderr}")
    expect("docker" not in sh("id", "-nG", "vps-deploy").split(), "deploy account is in the docker group")


@check("subsequent deployment activates the new release and rotates secret generations")
def subsequent_deployment() -> None:
    global current
    api_before, worker_before = container("itest-backend", "api"), container("itest-backend", "worker")
    generation_before = pointer("api", "current")
    payload("api", {"API__KEY": "api-secret-two"})
    identifier = next_id()
    result = deploy(identifier, app="v2")
    equal(result["status"], "succeeded", result["failure"])
    equal(result["previousDeploymentId"], current)
    api = container("itest-backend", "api")
    expect(api != api_before, "secret/image change must recreate api")
    equal(api_secret(api), "api-secret-two")
    equal(image_of(api), f"docker.io/itest/app@{DIGESTS['app-v2']}")
    equal(pointer("api", "previous"), generation_before)
    equal(container("itest-backend", "worker"), worker_before, "unchanged worker must not be recreated")
    equal(json.loads((BACKEND / "previous.json").read_text())["deploymentId"], current)
    current = identifier


@check("secret-generation change alone recreates the secret-bearing container")
def secret_rotation() -> None:
    api_before = container("itest-backend", "api")
    payload("api", {"API__KEY": "api-secret-three"})
    result = deploy(current, app="v2")
    equal(result["status"], "succeeded", result["failure"])
    api = container("itest-backend", "api")
    expect(api != api_before, "api must be recreated")
    equal(api_secret(api), "api-secret-three")


@check("image pull failure leaves the previous application unchanged")
def pull_failure() -> None:
    expect_unchanged("pull", next_id(), missing=True)


@check("invalid Compose configuration fails before rollout")
def invalid_compose() -> None:
    expect_unchanged("stage", next_id(), compose=backend_compose("\n    ports: 12"))


@check("Compose policy rejects a Docker socket mount after real normalization")
def docker_socket() -> None:
    compose = backend_compose("\n    volumes:\n      - /var/run/docker.sock:/var/run/docker.sock")
    equal(expect_unchanged("stage", next_id(), compose=compose)["failure"]["category"], "compose-policy")


@check("root-running component images are rejected before rollout")
def root_image() -> None:
    identifier = next_id()
    manifest = backend_manifest(identifier)
    manifest["components"][1] = {"name": "worker", "image": "docker.io/itest/root", "digest": DIGESTS["root-v1"]}
    compose = replaced(backend_compose(), '  worker:\n    user: "10001"\n', "  worker:\n")
    result = expect_unchanged("pull", identifier, compose=compose, manifest=manifest)
    expect("run as root" in result["failure"]["message"], result["failure"])


@check("missing required runtime secret rejects the deployment")
def missing_secret() -> None:
    payload("api", {})
    result = expect_unchanged("secrets", current, app="v2")
    expect("validation" in result["failure"]["message"], result["failure"])
    payload("api", {"API__KEY": "api-secret-three"})


@check("Doppler render failure leaves the running application unchanged")
def provider_failure() -> None:
    write_root_file(UNAVAILABLE, "")
    result = expect_unchanged("secrets", current, app="v2")
    expect("provider" in result["failure"]["message"], result["failure"])
    UNAVAILABLE.unlink()


@check("database migration failure blocks application rollout")
def migration_failure() -> None:
    set_stack_env(migration_exit=3)
    result = expect_unchanged("migration", current, app="v2")
    migration = result["migration"]
    equal(migration["exitCode"], 3)
    equal(migration["status"], "failed")
    equal(migration["databaseMayHaveChanged"], True)
    equal(result["outcome"], "failed-before-rollout")
    retained = sh("docker", "ps", "-aq", "--filter", f"name={migration['container']}")
    expect(migration["container"] and retained, "failed migration container is retained for diagnosis")


@check("database migration timeout fails the deployment")
def migration_timeout() -> None:
    set_stack_env(migration_sleep=30)
    result = expect_unchanged("migration", current, app="v2", migration_timeout=3)
    equal(result["migration"]["timedOut"], True)
    equal(result["migration"]["status"], "timed-out")
    set_stack_env()


@check("unhealthy release is restored automatically and the deployment still fails")
def unhealthy_release() -> None:
    previous_api, previous_generation = container("itest-backend", "api"), pointer("api", "current")
    result = deploy(next_id(), app="v3")
    equal(result["status"], "restored-after-failure", result)
    equal(result["ok"], False)
    equal(result["failedPhase"], "health")
    equal(result["restoration"]["outcome"], "restored")
    api = container("itest-backend", "api")
    equal(image_of(api), f"docker.io/itest/app@{DIGESTS['app-v2']}")
    equal(pointer("api", "current"), previous_generation)
    equal(api_secret(api), "api-secret-three")
    equal(inspect(api, "{{.State.Health.Status}}"), "healthy")
    expect(api != previous_api, "restored api must be a new container")
    equal(active()["deploymentId"], current)


@check("failed restoration is reported explicitly with diagnostics")
def failed_restoration() -> None:
    set_stack_env(health_path="/broken")
    result = deploy(next_id(), app="v1")
    equal(result["status"], "failed")
    equal(result["restoration"]["outcome"], "failed")
    expect("docs/vps-deployment.md" in result["restoration"]["manualRecovery"], result["restoration"])
    last = (BACKEND / "history" / "deployments.jsonl").read_text().strip().splitlines()[-1]
    equal(json.loads(last)["restoration"]["outcome"], "failed")
    set_stack_env()
    recovered = deploy(current, app="v2")
    equal(recovered["status"], "succeeded", "operator recovery by redeploying the known-good release")


@check("unavailable migration dependency blocks rollout and reports a migrator that never started")
def migration_dependency() -> None:
    compose = replaced(backend_compose(), "    networks: [private]\nnetworks:\n", f"""    networks: [private]
    depends_on:
      blocker:
        condition: service_healthy
  blocker:
    profiles: ["migration"]
    image: docker.io/itest/app@{DIGESTS['app-v1']}
    user: "10001"
    read_only: true
    command: ["sh", "-c", "sleep 600"]
    healthcheck:
      test: ["CMD", "false"]
      interval: 1s
      timeout: 1s
      retries: 1
    networks: [private]
networks:
""")
    try:
        result = expect_unchanged("migration", next_id(), app="v2", compose=compose)
        migration = result["migration"]
        equal(migration["status"], "not-started", migration)
        equal(migration["started"], False)
        equal(migration["databaseMayHaveChanged"], False)
        equal(result["outcome"], "failed-before-rollout")
        expect("could not be started" in result["failure"]["message"], result["failure"])
    finally:
        blockers = sh(
            "docker", "ps", "-aq", "--filter", "label=com.docker.compose.project=itest-backend",
            "--filter", "label=com.docker.compose.service=blocker",
        ).split()
        if blockers:
            run(["docker", "rm", "-f", *blockers])


@check("a migrator left running by an interrupted deployment blocks the next deployment and is not removed")
def interrupted_migrator() -> None:
    leftover = sh(
        "docker", "run", "-d", "--name", "itest-interrupted-migrator", "--label", "com.docker.compose.project=itest-backend",
        "--label", "com.docker.compose.service=migrator", "--label", "com.docker.compose.oneoff=True",
        "--entrypoint", "sleep", f"docker.io/itest/migrator@{DIGESTS['migrator-v1']}", "300",
    )
    try:
        result = expect_unchanged("migration", next_id(), app="v2")
        expect("interrupted deployment is still running" in result["failure"]["message"], result["failure"])
        equal(result["migration"]["status"], "not-started")
        equal(state(leftover), "running", "the interrupted migrator must not be stopped or removed")
    finally:
        run(["docker", "rm", "-f", leftover])


@check("a container restarted by its restart policy fails health and the previous release is restored")
def restart_loop() -> None:
    compose = replaced(
        backend_compose(), 'command: ["sh", "-c", "while true; do sleep 3600; done"]',
        'command: ["sh", "-c", "sleep 2; exit 1"]\n    restart: always',
    )
    previous_worker = container("itest-backend", "worker")
    result = deploy(next_id(), app="v2", compose=compose, health_services=("api", "worker"))
    equal(result["status"], "restored-after-failure", result["failure"])
    equal(result["outcome"], "restored-after-failure")
    equal(result["failedPhase"], "health")
    expect("worker" in result["failure"]["message"], result["failure"])
    equal(result["migration"]["status"], "succeeded")
    equal(active()["deploymentId"], current)
    worker = container("itest-backend", "worker")
    expect(worker != previous_worker, "restored worker must be a new container")
    equal(state(worker), "running")
    equal(inspect(worker, "{{.HostConfig.RestartPolicy.Name}}"), "no")


@check("concurrent deployments to the same stack are serialized")
def concurrent_deployments() -> None:
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: deploy(current, app="v2"), range(2)))
    equal([result["status"] for result in results], ["succeeded", "succeeded"], [result["failure"] for result in results])
    equal(sorted(result["lockWaited"] for result in results), [False, True])


@check("separate stacks keep independent state, locks and containers")
def separate_stacks() -> None:
    equal(container("itest-frontend", "web"), frontend_web, "backend deployments must not touch the frontend stack")
    equal(state(frontend_web), "running")
    expect("itest-backend" not in (FRONTEND / "history" / "deployments.jsonl").read_text(), "frontend history mentions the backend")


@check("reboot with Doppler unavailable keeps the secret-bearing stack stopped")
def reboot() -> None:
    def helper(command: str, *arguments: str) -> int:
        instance = "/etc/runtime-secrets/instances/itb-api.json"
        return run(["python3", "-I", HELPER, command, "--instance", instance, *arguments]).returncode

    credential = ("--credential", f"{CREDENTIALS}/itb-api.token")
    engine = backend_engine()
    engine.stop()
    api = container("itest-backend", "api")
    mount_secret_tmpfs()  # tmpfs content is lost across reboot
    write_root_file(UNAVAILABLE, "")
    equal(helper("render", *credential), 21, "initializer render must fail with the provider category")
    try:
        engine.start()
    except DeployError as error:
        expect("fail closed" in error.message, error.message)
    else:
        raise AssertionError("the stack started without its runtime secrets")
    expect(state(api) != "running", "api is running without secrets")
    direct = run(["docker", "start", api])
    expect(direct.returncode != 0, "Docker must not start the container without its generation (create_host_path: false)")
    UNAVAILABLE.unlink()
    equal(helper("render", *credential), 0, "initializer render")
    equal(helper("activate"), 0, "initializer activate")
    equal(engine.start()["started"], True)
    restarted = container("itest-backend", "api")
    equal(state(restarted), "running")
    equal(api_secret(restarted), "api-secret-three")


class _Image:
    def __init__(self, reference: str) -> None:
        self.reference = reference


@check("backend and frontend reference topologies pass real Compose normalization and host policy")
def reference_topologies() -> None:
    for example, renamed, migration, long_running in (
        ("dotnet", {"migrator": "database-migrator"}, "database-migrator", ["consumer", "jobs", "postgres", "rabbitmq", "redis", "webapi"]),
        ("nextjs", {}, "", ["admin-portal", "public-portal", "user-portal"]),
    ):
        source, directory = WORK / "examples" / example, Path("/itest/examples", example)
        directory.mkdir(parents=True)
        images = json.loads((source / "docker-images.json").read_text())["images"]
        components = {
            renamed.get(image["component"], image["component"]): _Image(f"{image['image']}@sha256:{str(index) * 64}")
            for index, image in enumerate(images)
        }
        shutil.copyfile(source / "compose.production.yml", directory / "compose-1.yml")
        override = {"services": {service: {"image": image.reference} for service, image in components.items()}}
        (directory / "images.override.json").write_text(json.dumps(override))
        (directory / "stack.env").write_text(
            "APP_UID=10001\nWEBAPI_SECRETS_GID=21001\nCONSUMER_SECRETS_GID=21002\nJOBS_SECRETS_GID=21003\nDATABASE_MIGRATOR_SECRETS_GID=21004\n"
        )
        base = [
            "--project-name", f"example-{example}", "--project-directory", str(directory), "--env-file", str(directory / "stack.env"),
            "--file", str(directory / "compose-1.yml"), "--file", str(directory / "images.override.json"), "config", "--format", "json",
        ]
        everything = json.loads(sh("docker", "compose", "--profile", "*", *base))
        defaults = json.loads(sh("docker", "compose", *base))
        registry = validate_registry(json.loads((source / "vps-deploy-stack.json").read_text()))
        secrets = {
            service: SecretService(entry.instance, f"/run/runtime-secrets/example-backend/prd/{service}/current")
            for service, entry in registry.secret_services.items()
        }
        validate_merged_config(everything, PolicyContext(components, secrets, migration, registry))
        equal(select_long_running_services(defaults, migration), long_running)


def main() -> int:
    setup_host()
    for name, action in CHECKS:
        print(f"- {name} ... ", end="", flush=True)
        try:
            action()
        except Exception:  # noqa: BLE001 - later checks depend on earlier ones, so stop at the first failure
            print("FAILED", flush=True)
            traceback.print_exc()
            return 1
        print("ok", flush=True)
    print(f"\n{len(CHECKS)} vps-deploy Linux integration checks passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
