from __future__ import annotations

import json
import re
import threading
import time
from collections.abc import Callable
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pytest

from helpers.support import contains
from helpers.vps_deploy_fixtures import commit, digest, manifest_object, request_object
from vps_deploy.compose_policy import GENERATION_LABEL
from vps_deploy.contract import DeployError
from vps_deploy.docker import ContainerState, OneShotResult, Project, UpResult
from vps_deploy.engine import DeploymentEngine
from vps_deploy.registry import StackRegistry, validate_registry
from vps_deploy.secrets import OperationResult, SecretStatus
from vps_deploy.state import StackState

STACK = "example-backend-production"
SECOND_ID = "1" * 40
API, MIGRATOR = "exb-prd-api", "exb-prd-mig"
INSTANCES = {
    identifier: {
        "service": service, "application": "example-backend", "environment": "prd",
        "outputDirectory": f"/run/runtime-secrets/example-backend/prd/{service}",
    }
    for identifier, service in ((API, "webapi"), (MIGRATOR, "database-migrator"))
}


def make_registry(**overrides: Any) -> StackRegistry:
    document = {
        "version": 1,
        "stackName": STACK,
        "environment": "production",
        "deploymentPath": "/srv/example-backend/production",
        "allowedSourceRepositories": ["example/backend"],
        "allowedImageRepositories": ["docker.io/example/"],
        "runtimeSecrets": {"services": {"webapi": {"instance": API}, "database-migrator": {"instance": MIGRATOR, "startAtBoot": False}}},
        "lockTimeoutSeconds": 30,
        **overrides,
    }
    return validate_registry({key: value for key, value in document.items() if value is not None})


def compose_model(files: list[str], *, all_profiles: bool, secret_mounts: bool) -> dict[str, Any]:
    """Compose model derived from the generated images override, as docker compose config would produce."""
    override = next(file for file in files if file.endswith("images.override.json"))
    images = read_json(override)["services"]

    def release_service(service: str) -> dict[str, Any]:
        source = f"/run/runtime-secrets/example-backend/prd/{service}/current"
        mount = {"type": "bind", "source": source, "target": "/run/secrets/app", "read_only": True, "bind": {"create_host_path": False}}
        return {
            "image": images[service]["image"], "restart": "no", "security_opt": ["no-new-privileges:true"],
            "volumes": [mount] if secret_mounts else [],
        }

    services = {"webapi": release_service("webapi"), "worker": {"image": f"docker.io/library/busybox@{digest('e')}", "user": "10002"}}
    if all_profiles:
        services["database-migrator"] = release_service("database-migrator")
    return {"services": services}


class FakeSecrets:
    def __init__(self) -> None:
        self.pointers: dict[str, SecretStatus] = {}
        self.calls: list[str] = []
        self.failures: dict[str, str] = {}
        self.counter = 0

    def status(self, identifier: str) -> SecretStatus:
        return self.pointers.get(identifier, SecretStatus())

    def _begin(self, operation: str, identifier: str) -> OperationResult | None:
        call = f"{operation}:{identifier}"
        self.calls.append(call)
        return OperationResult(False, self.failures[call]) if call in self.failures else None

    def render(self, identifier: str) -> OperationResult:
        if failure := self._begin("render", identifier):
            return failure
        status = self.status(identifier)
        if status.pending:
            return OperationResult(False, "conflict")
        self.counter += 1
        pending = f"gen-20261122T0000{self.counter:02}Z-{self.counter:08}"
        self.pointers[identifier] = replace(status, pending=pending, generations=[*status.generations, pending])
        return OperationResult(True)

    def activate(self, identifier: str) -> OperationResult:
        if failure := self._begin("activate", identifier):
            return failure
        status = self.status(identifier)
        if not status.pending:
            return OperationResult(False, "conflict")
        self.pointers[identifier] = replace(status, previous=status.current or status.previous, current=status.pending, pending=None)
        return OperationResult(True)

    def discard(self, identifier: str) -> OperationResult:
        self._begin("discard", identifier)
        self.pointers[identifier] = replace(self.status(identifier), pending=None)
        return OperationResult(True)

    def restore(self, identifier: str) -> OperationResult:
        if failure := self._begin("restore", identifier):
            return failure
        status = self.status(identifier)
        if not status.previous or not status.current:
            return OperationResult(False, "conflict")
        self.pointers[identifier] = replace(status, current=status.previous, previous=status.current)
        return OperationResult(True)

    def prune(self, identifier: str, generations: Any) -> OperationResult:
        self._begin("prune", identifier)
        status = self.status(identifier)
        self.pointers[identifier] = replace(status, generations=[item for item in status.generations if item not in generations])
        return OperationResult(True)


class Running:
    def __init__(self, directory: str, generations: dict[str, str]) -> None:
        self.directory = directory
        self.generations = generations


class FakeDocker:
    def __init__(self) -> None:
        self.calls: list[tuple[Any, ...]] = []
        self.pull_failures: set[str] = set()
        self.config_failure = False
        self.migration = OneShotResult(timed_out=False, created=True, exit_code=0, running=False, command_code=0)
        self.leftover_running_migration = False
        self.health_by_directory: dict[str, str] = {}
        self.running: Running | None = None
        self.containers: dict[str, tuple[str, tuple[str, str | None]]] = {}
        self.container_count = 0
        self.credentials: tuple[str, str] | None = None
        self.pull_gate: threading.Event | None = None
        self.pull_reached = threading.Event()
        self.default_health = "healthy"
        self.up_failure = False
        self.secret_mounts = True
        self.ps_override: Callable[[list[ContainerState]], list[ContainerState]] | None = None

    def named(self, name: str) -> list[tuple[Any, ...]]:
        return [call for call in self.calls if call[0] == name]

    def use_credentials(self, username: str, token: str) -> None:
        self.credentials = (username, token)

    def forget_credentials(self) -> None:
        self.credentials = None

    def pull(self, reference: str) -> bool:
        self.calls.append(("pull", reference))
        self.pull_reached.set()
        if self.pull_gate:
            assert self.pull_gate.wait(20)
        return reference not in self.pull_failures

    def image_user(self, reference: str) -> str:
        return "10001"

    def config(self, project: Project, *, all_profiles: bool = False) -> Any:
        self.calls.append(("config", all_profiles))
        if self.config_failure:
            raise DeployError("compose", "docker compose config rejected the configuration: services.webapi.ports must be a list")
        return compose_model(project.files, all_profiles=all_profiles, secret_mounts=self.secret_mounts)

    def up(self, project: Project, services: list[str], *, pull: str = "never", remove_orphans: bool = False) -> UpResult:
        self.calls.append(("up", project.directory, list(services), {"pull": pull, "remove_orphans": remove_orphans}))
        if self.up_failure:
            return UpResult(False)
        override = next((file for file in project.files if file.endswith("generations.override.json")), None)
        definitions = read_json(override)["services"] if override else {}
        generations = {service: value["labels"][GENERATION_LABEL] for service, value in definitions.items()}
        for service in services:
            key = (project.directory, generations.get(service))
            if service not in self.containers or self.containers[service][1] != key:
                self.container_count += 1
                self.containers[service] = (f"c{self.container_count}", key)
        self.running = Running(project.directory, generations)
        return UpResult(True)

    def stop(self, project: Project) -> bool:
        self.calls.append(("stop",))
        return True

    def run_one_shot(self, project: Project, service: str, container_name: str, *, timeout_seconds: float) -> OneShotResult:
        self.calls.append(("run", service, container_name, timeout_seconds))
        return self.migration

    def remove_container(self, name: str) -> bool:
        self.calls.append(("rm", name))
        return True

    def one_shot_containers(self, project_name: str, service: str, *, running: bool = False) -> list[str]:
        return ["interrupted-migrator"] if running and self.leftover_running_migration else []

    def ps(self, project_name: str) -> list[ContainerState]:
        if not self.running:
            return []
        health = self.health_by_directory.get(self.running.directory, self.default_health)
        entries = [
            ContainerState(id=self.containers[service][0], service=service, state="running", health=health if service == "webapi" else "")
            for service in ("webapi", "worker")
        ]
        return self.ps_override(entries) if self.ps_override else entries

    def generation_labels(self, project_name: str, label: str) -> list[tuple[str, str]]:
        return list(self.running.generations.items()) if self.running else []


class Harness:
    def __init__(self, root: Path, *, fetch: Callable[[str], int] = lambda url: 200, **registry_overrides: Any) -> None:
        self.root = root
        root.mkdir(parents=True, exist_ok=True)
        self.docker = FakeDocker()
        self.secrets = FakeSecrets()
        self.progress: list[str] = []
        self.clock = datetime(2026, 11, 22, tzinfo=timezone.utc).timestamp()
        registry = make_registry(**registry_overrides)
        self.engine = DeploymentEngine(
            stack=STACK,
            docker=self.docker,  # type: ignore[arg-type]
            secrets=self.secrets,
            load_registry=lambda stack: registry,
            load_instance=INSTANCES.__getitem__,
            create_state=lambda path: StackState(str(root), expected_uid=None, sleep=lambda seconds: time.sleep(0.005)),
            now=lambda: datetime.fromtimestamp(self.clock, timezone.utc),
            sleep=self._advance,
            health_interval_seconds=1,
            progress=lambda event: self.progress.append(event["phase"]),
            fetch=fetch,
        )

    def _advance(self, seconds: float) -> None:
        self.clock += seconds

    def deploy(self, request: dict[str, Any] | None = None, manifest: dict[str, Any] | None = None, **extra: Any) -> dict[str, Any]:
        return self.engine.deploy(envelope(request, manifest, **extra))

    def deploy_second(self, **request: Any) -> dict[str, Any]:
        return self.deploy({"deploymentId": SECOND_ID, **request}, {
            "deployment_id": SECOND_ID,
            "components": [
                {"name": "webapi", "image": "docker.io/example/backend-webapi", "digest": digest("f")},
                {"name": "migrator", "image": "docker.io/example/backend-migrator", "digest": digest("9")},
            ],
        })

    def json(self, name: str) -> Any:
        return read_json(self.root / name)

    @property
    def active_id(self) -> str:
        return str(self.json("active.json")["deploymentId"])

    @property
    def history(self) -> list[dict[str, Any]]:
        return [json.loads(line) for line in self.history_text.splitlines()]

    @property
    def history_text(self) -> str:
        return (self.root / "history" / "deployments.jsonl").read_text("utf-8")


def envelope(request: dict[str, Any] | None = None, manifest: dict[str, Any] | None = None, **extra: Any) -> str:
    return json.dumps({
        "version": 1,
        "request": request_object(**{"healthChecks": [], **(request or {})}),
        "manifest": json.dumps(manifest_object(**(manifest or {}))),
        "registry": {"username": "deploy-reader", "token": "dckr_pat_synthetic"},
        **extra,
    })


def read_json(path: str | Path) -> Any:
    return json.loads(Path(path).read_text("utf-8"))


@pytest.fixture
def harness(tmp_path: Path) -> Harness:
    return Harness(tmp_path / "stack")


def test_completes_a_valid_first_deployment(harness: Harness) -> None:
    result = harness.deploy()
    assert result["failure"] is None
    assert contains(result, {"ok": True, "status": "succeeded", "outcome": "succeeded", "deployedId": commit, "previousDeploymentId": ""})
    assert contains(result["migration"], {"configured": True, "status": "succeeded", "started": True, "exitCode": 0, "container": ""})
    assert harness.progress == ["validate", "lock", "stage", "pull", "secrets", "migration", "rollout", "health", "commit"]
    active = harness.json("active.json")
    assert contains(active, {"deploymentId": commit, "migrationService": "database-migrator", "longRunningServices": ["webapi", "worker"]})
    assert active["generations"]["webapi"].startswith("gen-")
    assert digest("a") in (harness.root / "manifests" / f"{commit}.json").read_text("utf-8")
    assert not (harness.root / "lock").exists()
    assert len(harness.history) == 1
    assert ("pull", f"docker.io/example/backend-webapi@{digest('a')}") in harness.docker.calls
    assert harness.secrets.calls.index(f"activate:{MIGRATOR}") < harness.secrets.calls.index(f"activate:{API}")
    names = [call[0] for call in harness.docker.calls]
    assert names.index("run") < names.index("up")
    assert harness.docker.credentials is None
    assert "dckr_pat_synthetic" not in harness.history_text
    assert "deploy-reader" not in harness.history_text


def test_activates_a_subsequent_release_and_preserves_the_previous_record(harness: Harness) -> None:
    harness.deploy()
    result = harness.deploy_second()
    assert contains(result, {"status": "succeeded", "deployedId": SECOND_ID, "previousDeploymentId": commit})
    assert harness.active_id == SECOND_ID
    assert harness.json("previous.json")["deploymentId"] == commit
    assert commit in (harness.root / "previous-manifest.json").read_text("utf-8")
    assert [item["status"] for item in harness.history] == ["succeeded", "succeeded"]


def test_recreates_secret_bearing_containers_when_generations_change(harness: Harness) -> None:
    harness.deploy()
    assert harness.docker.running
    container, generation = harness.docker.containers["webapi"][0], harness.docker.running.generations["webapi"]
    harness.deploy()
    assert harness.docker.running.generations["webapi"] != generation
    assert harness.docker.containers["webapi"][0] != container


@pytest.mark.parametrize(("text", "message"), [
    pytest.param(envelope({}, {"schema_version": "9.9"}), "unsupported", id="invalid manifest"),
    pytest.param(envelope({}, {"components": [{"name": "webapi", "image": "docker.io/example/backend-webapi"}]}), "digest", id="missing digest"),
    pytest.param(envelope({"deploymentId": SECOND_ID}), "does not match", id="mismatched deployment"),
    pytest.param(envelope({"stackName": "example-frontend-production"}), "bound to this deploy identity", id="unbound stack"),
    pytest.param(envelope({"remoteDeploymentPath": "/srv/example-frontend/production"}), "registry", id="registry path mismatch"),
    pytest.param(envelope({"environment": "staging"}), "registry", id="environment mismatch"),
    pytest.param(
        envelope({"healthChecks": [{"name": "metadata", "url": "http://169.254.169.254/latest"}]}), "does not allow", id="unauthorized health host",
    ),
    pytest.param(
        envelope({"composeFiles": [{"path": "deploy/compose.yml", "content": "include:\n  - /etc/shadow\n"}]}), "include", id="malicious compose",
    ),
    pytest.param(envelope(registry={"username": "u", "token": "x y"}), "registry-token", id="malformed token"),
])
def test_rejects_invalid_requests_before_any_remote_mutation(harness: Harness, text: str, message: str) -> None:
    result = harness.engine.deploy(text)
    assert contains(result, {"status": "failed", "failedPhase": "validate"})
    assert message in result["failure"]["message"]
    assert list(harness.root.iterdir()) == []
    assert harness.secrets.calls == []


def test_leaves_the_running_application_unchanged_when_an_image_pull_fails(harness: Harness) -> None:
    harness.deploy()
    running = harness.docker.running
    harness.docker.pull_failures.add(f"docker.io/example/backend-webapi@{digest('f')}")
    result = harness.deploy_second()
    assert contains(result, {"status": "failed", "failedPhase": "pull", "restoration": {"outcome": "not-required"}})
    assert harness.docker.running is running
    assert len([call for call in harness.secrets.calls if call.startswith("render")]) == 2
    assert harness.active_id == commit


def test_fails_before_rollout_on_invalid_compose_configuration(harness: Harness) -> None:
    harness.docker.config_failure = True
    result = harness.deploy()
    assert contains(result, {"status": "failed", "failedPhase": "stage"})
    assert "ports must be a list" in result["failure"]["message"]
    assert not harness.docker.named("up")


@pytest.mark.parametrize("category", ["validation", "provider"])
def test_rejects_deployment_on_a_render_failure_and_keeps_running_services(harness: Harness, category: str) -> None:
    harness.deploy()
    running, current = harness.docker.running, harness.secrets.status(API).current
    harness.secrets.failures[f"render:{MIGRATOR}"] = category
    result = harness.deploy()
    assert contains(result, {"status": "failed", "failedPhase": "secrets"})
    assert category in result["failure"]["message"]
    assert harness.docker.running is running
    assert (harness.secrets.status(API).current, harness.secrets.status(API).pending) == (current, None)
    assert harness.active_id == commit


@pytest.mark.parametrize(("migration", "status", "message"), [
    pytest.param(OneShotResult(False, True, 1, False, 1), "failed", "exited with status 1", id="failure"),
    pytest.param(OneShotResult(True, True, None, False, None), "timed-out", "did not finish within 600 seconds", id="timeout"),
    pytest.param(OneShotResult(False, True, None, True, 0), "failed", "not a completed migration", id="still running"),
])
def test_blocks_application_rollout_when_the_migration_does_not_succeed(
    harness: Harness, migration: OneShotResult, status: str, message: str,
) -> None:
    harness.deploy()
    running, rollouts, current = harness.docker.running, len(harness.docker.named("up")), harness.secrets.status(API).current
    harness.docker.migration = migration
    result = harness.deploy_second()
    assert contains(result, {"status": "failed", "outcome": "failed-before-rollout", "failedPhase": "migration"})
    assert message in result["failure"]["message"]
    assert contains(result["migration"], {"status": status, "started": True, "databaseMayHaveChanged": True})
    assert "migration" in result["migration"]["container"]
    assert contains(result["restoration"], {"attempted": False, "outcome": "not-required"})
    assert "may have partially changed the database" in result["restoration"]["reason"]
    assert harness.docker.running is running
    assert len(harness.docker.named("up")) == rollouts
    assert (harness.secrets.status(API).current, harness.secrets.status(API).pending) == (current, None)
    assert harness.docker.named("run")[-1][3] == 600
    assert harness.active_id == commit
    assert not (harness.root / "previous.json").exists()
    assert contains(harness.history[-1], {"status": "failed", "outcome": "failed-before-rollout", "migration": {"status": status}})


def test_reports_that_a_migration_container_that_could_not_start_never_ran(harness: Harness) -> None:
    harness.deploy()
    running = harness.docker.running
    harness.docker.migration = OneShotResult(False, False, None, False, 1)
    result = harness.deploy()
    assert contains(result, {"status": "failed", "failedPhase": "migration", "outcome": "failed-before-rollout"})
    assert re.search("could not be started.*dependency", result["failure"]["message"])
    assert contains(result["migration"], {"status": "not-started", "started": False, "databaseMayHaveChanged": False, "container": ""})
    assert "database" not in result["restoration"]["reason"]
    assert harness.docker.running is running
    assert harness.active_id == commit


def test_does_not_trust_a_zero_command_status_without_a_terminated_migration_container(harness: Harness) -> None:
    harness.docker.migration = OneShotResult(False, False, None, False, 0)
    assert contains(harness.deploy(), {"status": "failed", "failedPhase": "migration"})
    assert not harness.docker.named("up")


def test_does_not_start_the_migrator_when_its_runtime_secrets_cannot_be_activated(harness: Harness) -> None:
    harness.deploy()
    running, current, runs = harness.docker.running, harness.secrets.status(API).current, len(harness.docker.named("run"))
    harness.secrets.failures[f"activate:{MIGRATOR}"] = "filesystem"
    result = harness.deploy()
    assert contains(result, {
        "status": "failed", "failedPhase": "migration", "outcome": "failed-before-rollout", "failure": {"category": "secrets"},
        "migration": {"status": "not-started", "started": False},
    })
    assert len(harness.docker.named("run")) == runs
    assert harness.docker.running is running
    assert (harness.secrets.status(API).current, harness.secrets.status(API).pending) == (current, None)
    assert harness.active_id == commit


def test_refuses_to_remove_or_race_a_migration_left_running_by_an_interrupted_deployment(harness: Harness) -> None:
    harness.deploy()
    harness.docker.leftover_running_migration = True
    runs = len(harness.docker.named("run"))
    result = harness.deploy()
    assert contains(result, {
        "status": "failed", "failedPhase": "migration", "outcome": "failed-before-rollout", "migration": {"status": "not-started"},
    })
    assert "interrupted deployment is still running" in result["failure"]["message"]
    assert ("rm", "interrupted-migrator") not in harness.docker.calls
    assert len(harness.docker.named("run")) == runs
    assert harness.active_id == commit


def test_records_a_configured_migration_as_not_run_when_deployment_fails_earlier(harness: Harness) -> None:
    harness.docker.pull_failures.add(f"docker.io/example/backend-webapi@{digest('a')}")
    result = harness.deploy()
    assert result["failedPhase"] == "pull"
    assert contains(result["migration"], {"configured": True, "status": "not-run", "started": False, "databaseMayHaveChanged": False})


def test_skips_the_migration_stage_when_no_migration_service_is_configured(tmp_path: Path) -> None:
    harness = Harness(tmp_path, runtimeSecrets=None)
    harness.docker.secret_mounts = False
    result = harness.deploy({"migrationService": ""})
    assert result["failure"] is None
    assert contains(result, {"status": "succeeded", "outcome": "succeeded"})
    assert result["migration"] == {"configured": False, "status": "not-configured"}
    assert not harness.docker.named("run")
    assert harness.docker.named("up")[-1][2] == ["webapi", "worker"]


def test_restores_the_previous_release_after_an_unhealthy_rollout_and_still_reports_failure(harness: Harness) -> None:
    harness.deploy()
    assert harness.docker.running
    previous_directory, previous_generation = harness.docker.running.directory, harness.secrets.status(API).current
    harness.docker.default_health = "unhealthy"
    harness.docker.health_by_directory[previous_directory] = "healthy"
    result = harness.deploy_second()
    assert contains(result, {
        "ok": False, "status": "restored-after-failure", "outcome": "restored-after-failure", "failedPhase": "health",
        "migration": {"status": "succeeded"},
        "restoration": {"attempted": True, "outcome": "restored", "targetDeploymentId": commit, "health": {"healthy": True}},
    })
    # Restoration recreates the previous release from its recorded immutable digests and never runs a migration.
    restored_images = Path(previous_directory, "images.override.json").read_text("utf-8")
    assert f"docker.io/example/backend-webapi@{digest('a')}" in restored_images
    assert digest("f") not in restored_images
    assert len(harness.docker.named("run")) == 2
    _, directory, services, options = harness.docker.named("up")[-1]
    assert directory == previous_directory
    assert "database-migrator" not in services
    assert options == {"pull": "missing", "remove_orphans": True}
    assert f"restore:{API}" in harness.secrets.calls
    assert harness.secrets.status(API).current == previous_generation
    assert harness.active_id == commit
    assert contains(harness.history[-1], {"status": "restored-after-failure", "deploymentId": SECOND_ID})


def test_reports_an_explicit_failure_with_diagnostics_when_restoration_also_fails(harness: Harness) -> None:
    harness.deploy()
    harness.docker.default_health = "unhealthy"
    result = harness.deploy_second()
    assert contains(result, {"status": "failed", "outcome": "restoration-failed", "restoration": {"outcome": "failed"}})
    assert "did not become healthy" in result["restoration"]["reason"]
    assert "recovery" in result["restoration"]["manualRecovery"]
    assert harness.active_id == commit
    assert harness.history[-1]["restoration"]["outcome"] == "failed"


def test_does_not_invent_a_rollback_target_for_a_failed_initial_deployment(harness: Harness) -> None:
    harness.docker.default_health = "unhealthy"
    result = harness.deploy()
    expected = {"status": "failed", "outcome": "failed-no-previous-release", "restoration": {"outcome": "no-previous-release"}}
    assert contains(result, expected)
    assert not any(call.startswith("restore") for call in harness.secrets.calls)
    assert not (harness.root / "active.json").exists()
    assert contains(harness.history[-1], expected)


def test_honours_rollback_on_health_failure_false(harness: Harness) -> None:
    harness.deploy()
    harness.docker.default_health = "unhealthy"
    result = harness.deploy_second(rollbackOnHealthFailure=False)
    assert contains(result, {"status": "failed", "outcome": "failed-restoration-disabled", "restoration": {"outcome": "disabled"}})
    assert harness.active_id == commit
    assert not any(call.startswith("restore") for call in harness.secrets.calls)


def _missing_worker(docker: FakeDocker) -> None:
    docker.ps_override = lambda entries: [entry for entry in entries if entry.service != "worker"]


def _terminated_worker(docker: FakeDocker) -> None:
    docker.ps_override = lambda entries: [replace(entry, state="exited", exit_code=137) if entry.service == "worker" else entry for entry in entries]


def _restarting_worker(docker: FakeDocker) -> None:
    polls = iter(range(1000))

    def override(entries: list[ContainerState]) -> list[ContainerState]:
        restarts = min(next(polls), 1)
        return [replace(entry, restart_count=restarts) if entry.service == "worker" else entry for entry in entries]

    docker.ps_override = override


def _starting_forever(docker: FakeDocker) -> None:
    docker.default_health = "starting"


@pytest.mark.parametrize(("arrange", "reason"), [
    (_missing_worker, "worker did not become ready (missing"),
    (_terminated_worker, "worker is exited"),
    (_restarting_worker, "restarted during health verification"),
    (_starting_forever, "health timeout after 300s: webapi did not become ready"),
])
def test_does_not_commit_a_release_that_is_not_healthy(harness: Harness, arrange: Callable[[FakeDocker], None], reason: str) -> None:
    assert harness.deploy({"rollbackOnHealthFailure": False})["ok"]
    arrange(harness.docker)
    result = harness.deploy_second(rollbackOnHealthFailure=False)
    assert contains(result, {"status": "failed", "failedPhase": "health", "deployedId": ""})
    assert reason in result["failure"]["message"]
    assert harness.active_id == commit


def test_fails_health_when_a_required_http_readiness_check_never_passes(tmp_path: Path) -> None:
    harness = Harness(tmp_path, fetch=lambda url: 503)
    result = harness.deploy({"healthChecks": [{"name": "api", "url": "http://127.0.0.1:8080/health"}]})
    assert contains(result, {"status": "failed", "failedPhase": "health", "outcome": "failed-no-previous-release"})
    assert "health check 'api' returned 503" in result["failure"]["message"]
    assert result["health"]["checks"] == [{"name": "api", "status": 503, "ok": False}]
    assert result["health"]["rounds"] > 1
    assert not (harness.root / "active.json").exists()


def test_treats_a_failed_compose_up_as_a_rollout_failure_eligible_for_restoration(harness: Harness) -> None:
    harness.deploy()
    harness.docker.up_failure = True
    assert contains(harness.deploy(), {"failedPhase": "rollout", "restoration": {"attempted": True}})


def test_rejects_reuse_of_a_deployment_id_with_different_manifest_content(harness: Harness) -> None:
    harness.deploy()
    result = harness.deploy({}, {"build_reference": "https://github.com/example/backend/actions/runs/99"})
    assert "immutable" in result["failure"]["message"]


def test_unexpected_errors_are_reported_without_their_message(harness: Harness, monkeypatch: pytest.MonkeyPatch) -> None:
    def explode(reference: str) -> bool:
        raise RuntimeError("sentinel-detail")

    monkeypatch.setattr(harness.docker, "pull", explode)
    result = harness.deploy()
    assert result["failure"] == {"category": "internal", "message": "internal error"}
    assert "sentinel-detail" not in harness.history_text
    assert harness.docker.credentials is None


def _in_background(harness: Harness) -> tuple[threading.Thread, list[dict[str, Any]]]:
    results: list[dict[str, Any]] = []
    thread = threading.Thread(target=lambda: results.append(harness.deploy()), daemon=True)
    thread.start()
    return thread, results


def test_serializes_concurrent_deployments_to_the_same_stack(tmp_path: Path) -> None:
    first, second = Harness(tmp_path), Harness(tmp_path)
    first.docker.pull_gate = gate = threading.Event()
    first_thread, first_results = _in_background(first)
    assert first.docker.pull_reached.wait(20)
    second_thread, second_results = _in_background(second)
    deadline = time.monotonic() + 20
    while "lock" not in second.progress and time.monotonic() < deadline:
        time.sleep(0.005)
    time.sleep(0.1)
    assert second.docker.calls == []
    gate.set()
    first_thread.join(20)
    second_thread.join(20)
    assert first_results[0]["status"] == "succeeded"
    assert contains(second_results[0], {"status": "succeeded", "lockWaited": True, "previousDeploymentId": commit})


def test_keeps_separate_stacks_independent(tmp_path: Path) -> None:
    backend, frontend = Harness(tmp_path / "backend"), Harness(tmp_path / "frontend")
    backend.docker.pull_gate = gate = threading.Event()
    thread, results = _in_background(backend)
    assert backend.docker.pull_reached.wait(20)
    assert contains(frontend.deploy(), {"status": "succeeded", "lockWaited": False})
    gate.set()
    thread.join(20)
    assert results[0]["status"] == "succeeded"


def test_prunes_only_unreferenced_runtime_secret_generations_after_success(harness: Harness) -> None:
    for _ in range(3):
        harness.deploy()
    status = harness.secrets.status(API)
    assert sorted(status.generations) == sorted([str(status.current), str(status.previous)])


def test_starts_the_active_release_at_boot_only_when_required_generations_exist(harness: Harness) -> None:
    harness.deploy()
    assert harness.engine.start()["started"] is True
    harness.secrets.pointers[API] = replace(harness.secrets.status(API), current=None)  # tmpfs lost and initialization failed
    with pytest.raises(DeployError, match="fail closed"):
        harness.engine.start()
    assert len(harness.docker.named("up")) == 2
    assert not (harness.root / "lock").exists()
