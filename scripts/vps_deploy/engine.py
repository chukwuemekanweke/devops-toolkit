"""vps-deploy orchestration.

All side effects go through injected adapters so the state machine is
unit-testable; the host CLI wires the production adapters.

Lifecycle (one stack, under the stack lock):
  validate -> lock -> stage -> pull -> secrets (render pending) -> migration
  -> rollout (activate + compose up) -> health -> commit
Failures before rollout leave running services and active state untouched.
Failures after rollout optionally restore the previous release's images and
runtime-secret pointers, verify its health, and always report failure.
"""

from __future__ import annotations

import errno
import re
import time
from collections.abc import Callable, Iterable, Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from toolkit_common import dump_json, is_integer, is_record, is_version, iso_timestamp, parse_json_strict, utc_now, utf8_length

from .compose_policy import (
    GENERATION_LABEL, PolicyContext, generations_override, images_override, is_root_user, prescan_compose_files, select_health_services,
    select_long_running_services, validate_merged_config,
)
from .contract import (
    CONTROL_CHARACTERS, DEPLOYMENT_ID, ENVELOPE_BYTES, SERVICE, Component, DeployError, Release, classify_deployment_outcome, fail,
    first_unknown, matches, printable, sha256, validate_deployment_request, validate_release_manifest, validate_request_against_manifest,
)
from .docker import DockerCompose, Project, UpResult
from .health import Fetch, assert_health_check_hosts, fetch_status, verify_health
from .registry import LoadInstance, SecretService, StackRegistry, assert_provenance, resolve_secret_services
from .secrets import OperationResult, RuntimeSecrets
from .state import StackLock, StackState, StagedRelease

_CREDENTIAL_USER = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,99}")
_COMPOSE_NAME = re.compile(r"compose-[0-9]{1,2}\.ya?ml")
_OVERRIDE_NAME = re.compile(r"images\.override\.json")


@dataclass(frozen=True)
class Envelope:
    request: Any
    manifest: str
    username: str
    token: str = field(repr=False)


def parse_envelope(text: Any) -> Envelope:
    if not isinstance(text, str) or not text:
        fail("validation", "no deployment request was received")
    if utf8_length(text) > ENVELOPE_BYTES:
        fail("validation", "deployment request exceeds 4 MiB")
    try:
        value = parse_json_strict(text, "deployment request envelope")
    except ValueError as error:
        fail("validation", printable(str(error)))
    if not is_record(value) or not is_version(value.get("version"), 1):
        fail("validation", "deployment request envelope version must be 1")
    unknown = first_unknown(value, ("version", "request", "manifest", "registry"))
    if unknown is not None:
        fail("validation", f"deployment request envelope contains unknown property '{printable(unknown)}'")
    if not isinstance(value.get("manifest"), str):
        fail("validation", "deployment request envelope manifest must be the manifest JSON text")
    registry = value.get("registry")
    if not is_record(registry) or first_unknown(registry, ("username", "token")) is not None:
        fail("validation", "registry credentials must contain username and token")
    username: Any = registry.get("username")
    token: Any = registry.get("token")
    if not matches(_CREDENTIAL_USER, username):
        fail("validation", "registry-username is invalid")
    if not isinstance(token, str) or not 1 <= len(token) <= 4096 or re.search(r"[\x00-\x1f\x7f\s]", token):
        fail("validation", "registry-token is invalid")
    return Envelope(value.get("request"), value["manifest"], username, token)


def _sanitize_error(error: Exception) -> dict[str, str]:
    if isinstance(error, DeployError):
        return {"category": error.category, "message": CONTROL_CHARACTERS.sub("?", error.message)[:500]}
    code = errno.errorcode.get(error.errno or 0) if isinstance(error, OSError) else None
    return {"category": "internal", "message": f"internal error ({code})" if code else "internal error"}


def _validate_active_record(record: Any) -> dict[str, Any]:
    if not is_record(record) or not is_version(record.get("version"), 1):
        fail("filesystem", "recorded active release is not a version-1 record")

    def names(key: str, pattern: re.Pattern[str]) -> bool:
        value = record.get(key)
        return isinstance(value, list) and all(matches(pattern, item) for item in value)

    if not (
        matches(DEPLOYMENT_ID, record.get("deploymentId"))
        and names("composeFiles", _COMPOSE_NAME)
        and names("overrideFiles", _OVERRIDE_NAME)
        and names("longRunningServices", SERVICE)
        and names("healthServices", SERVICE)
        and isinstance(record.get("healthChecks"), list)
        and is_integer(record.get("healthTimeoutSeconds"))
    ):
        fail("filesystem", "recorded active release is malformed; restore requires operator review")
    return dict(record)


def _suffix(diagnostic: str) -> str:
    return f": {diagnostic}" if diagnostic else ""


@dataclass
class _PreparedSecret:
    service: str
    instance: str
    previous_current: str | None
    activated: bool = False


@dataclass
class _Deployment:
    """Mutable progress of one deploy() call, shared by its phases and its failure handling."""

    result: dict[str, Any]
    request: dict[str, Any] = field(default_factory=dict)
    state: StackState | None = None
    lock: StackLock | None = None
    previous: dict[str, Any] | None = None
    prepared: list[_PreparedSecret] = field(default_factory=list)
    rollout_started: bool = False


@dataclass(frozen=True)
class _Plan:
    """What the stage phase established; immutable input of the later phases."""

    state: StackState
    release: Release
    staged: StagedRelease
    compose_files: list[str]
    files: list[str]
    env_file: str | None
    config: dict[str, Any]
    component_services: dict[str, Component]
    secret_services: dict[str, SecretService]
    long_running: list[str]
    health_services: list[str]


class DeploymentEngine:
    def __init__(
        self, *, stack: str, docker: DockerCompose, secrets: RuntimeSecrets, load_registry: Callable[[str], StackRegistry],
        load_instance: LoadInstance, create_state: Callable[[str], StackState],
        prescan: Callable[[Iterable[Mapping[str, str]]], None] = prescan_compose_files, now: Callable[[], datetime] = utc_now,
        progress: Callable[[dict[str, str]], None] = lambda event: None, fetch: Fetch = fetch_status,
        sleep: Callable[[float], None] = time.sleep, health_interval_seconds: float = 3.0,
    ) -> None:
        self._stack = stack
        self._docker = docker
        self._secrets = secrets
        self.load_registry = load_registry
        self._load_instance = load_instance
        self._create_state = create_state
        self._prescan = prescan
        self._now = now
        self._progress = progress
        self._fetch = fetch
        self._sleep = sleep
        self._health_interval_seconds = health_interval_seconds

    # --- shared steps ---------------------------------------------------------

    def _phase(self, result: dict[str, Any], name: str) -> None:
        result["phase"] = name
        self._progress({"event": "phase", "phase": name, "at": iso_timestamp(self._now())})

    def _seconds(self) -> float:
        return self._now().timestamp()

    def _verify_health(self, services: Sequence[str], checks: Sequence[Mapping[str, Any]], timeout_seconds: int) -> dict[str, Any]:
        return verify_health(
            services=services, checks=checks, timeout_seconds=timeout_seconds, inspect=lambda: self._docker.ps(self._stack),
            fetch=self._fetch, now=self._seconds, sleep=self._sleep, interval_seconds=self._health_interval_seconds,
        )

    def _current_generations(self, secret_services: Mapping[str, SecretService], services: Iterable[str]) -> dict[str, str]:
        generations: dict[str, str] = {}
        for service in services:
            if service in secret_services:
                current = self._secrets.status(secret_services[service].instance).current
                if current:
                    generations[service] = current
        return generations

    def _discard_quietly(self, instance: str) -> bool:
        try:
            return self._secrets.discard(instance).ok
        except Exception:  # noqa: BLE001 - cleanup must not replace the original failure
            return False

    def _recorded_project(self, state: StackState, record: Mapping[str, Any], generations_file: str | None = None) -> Project:
        directory = state.release_path(record["release"])
        files = [f"{directory}/{name}" for name in (*record["composeFiles"], *record["overrideFiles"])]
        if generations_file:
            files.append(generations_file)
        return Project(self._stack, directory, files, state.stack_environment_file())

    # --- deploy ---------------------------------------------------------------

    def deploy(self, text: Any) -> dict[str, Any]:
        result: dict[str, Any] = {
            "ok": False, "status": "failed", "stackName": self._stack, "environment": "", "deploymentId": "", "deployedId": "",
            "previousDeploymentId": "", "manifestSha256": "", "phase": "validate", "startedAt": iso_timestamp(self._now()), "finishedAt": "",
            "failure": None, "release": "", "migration": {"configured": False}, "secrets": {}, "health": None,
            "restoration": {"attempted": False, "outcome": "not-required"},
        }
        deployment = _Deployment(result)
        try:
            self._execute(deployment, text)
        except Exception as error:  # noqa: BLE001 - every failure is classified, recorded and possibly restored
            result["failure"] = _sanitize_error(error)
            result["failedPhase"] = result["phase"]
            self._handle_failure(deployment)
        finally:
            with suppress(Exception):
                self._docker.forget_credentials()
            result["finishedAt"] = iso_timestamp(self._now())
            result["outcome"] = classify_deployment_outcome(result)
            if deployment.lock and deployment.state:
                try:
                    workflow = deployment.request.get("workflow")
                    deployment.state.append_history({"recordedAt": result["finishedAt"], **result, "workflow": workflow})
                except Exception:  # noqa: BLE001 - the deployment result stands without its history line
                    result["historyWriteFailed"] = True
                with suppress(Exception):
                    deployment.lock.release()
        return result

    def _execute(self, deployment: _Deployment, text: Any) -> None:
        result = deployment.result
        self._phase(result, "validate")
        envelope = parse_envelope(text)
        plan = self._stage(deployment, envelope)
        self._pull(result, plan, envelope)
        self._render_secrets(deployment, plan)
        if deployment.request["migrationService"]:
            self._migrate(deployment, plan)
        generations = self._roll_out(deployment, plan)

        request = deployment.request
        self._phase(result, "health")
        health = self._verify_health(plan.health_services, request["healthChecks"], request["healthTimeoutSeconds"])
        result["health"] = health
        if not health["healthy"]:
            fail("health", health["reason"])

        self._phase(result, "commit")
        plan.state.commit_active({
            "version": 1,
            "deploymentId": request["deploymentId"],
            "manifestSha256": plan.release.sha256,
            "sourceRepository": plan.release.manifest["source_repository"],
            "sourceCommit": plan.release.manifest["source_commit"],
            "release": plan.staged.relative,
            "composeFiles": plan.compose_files,
            "overrideFiles": ["images.override.json"],
            "longRunningServices": plan.long_running,
            "migrationService": request["migrationService"],
            "secretServices": {service: plan.secret_services[service].instance for service in sorted(plan.secret_services)},
            "generations": generations,
            "healthServices": plan.health_services,
            "healthChecks": request["healthChecks"],
            "healthTimeoutSeconds": request["healthTimeoutSeconds"],
            "deployedAt": iso_timestamp(self._now()),
            "workflow": request["workflow"],
        }, plan.release.canonical)
        result["ok"] = True
        result["status"] = "succeeded"
        result["deployedId"] = request["deploymentId"]
        result["generations"] = generations
        result["prune"] = self._prune(plan.secret_services)

    def _stage(self, deployment: _Deployment, envelope: Envelope) -> _Plan:
        result = deployment.result
        request = deployment.request = validate_deployment_request(envelope.request)
        result["environment"] = request["environment"]
        result["deploymentId"] = request["deploymentId"]
        result["migration"] = {
            "configured": True, "service": request["migrationService"], "status": "not-run", "started": False, "databaseMayHaveChanged": False,
            "exitCode": None, "timedOut": False, "durationSeconds": 0, "container": "",
        } if request["migrationService"] else {"configured": False, "status": "not-configured"}
        if request["stackName"] != self._stack:
            fail("validation", "stack-name is not the stack bound to this deploy identity")
        registry = self.load_registry(self._stack)
        if request["environment"] != registry.environment:
            fail("validation", "environment does not match the host stack registry")
        if request["remoteDeploymentPath"] != registry.deployment_path:
            fail("validation", "remote-deployment-path does not match the host stack registry")
        release = validate_release_manifest(
            envelope.manifest, deployment_id=request["deploymentId"], source_repository=request["workflow"]["repository"],
        )
        result["manifestSha256"] = release.sha256
        assert_provenance(registry, release)
        component_services = validate_request_against_manifest(request, release)
        assert_health_check_hosts(request["healthChecks"], registry.health_check_hosts)
        self._prescan(request["composeFiles"])
        secret_services = resolve_secret_services(registry, self._load_instance)
        state = deployment.state = self._create_state(registry.deployment_path)
        state.ensure_layout()

        self._phase(result, "lock")
        deployment.lock = state.acquire_lock(
            timeout_seconds=registry.lock_timeout_seconds, operation="deploy", deployment_id=request["deploymentId"],
        )
        result["lockWaited"] = deployment.lock.waited
        active = state.read_active()
        if active is not None:
            deployment.previous = _validate_active_record(active)
            result["previousDeploymentId"] = deployment.previous["deploymentId"]

        self._phase(result, "stage")
        state.store_manifest(request["deploymentId"], release.canonical)
        staged = state.create_release(request["deploymentId"])
        result["release"] = staged.relative
        compose_files: list[str] = []
        for index, file in enumerate(request["composeFiles"], start=1):
            name = f"compose-{index}{'.yaml' if file['path'].endswith('.yaml') else '.yml'}"
            state.write_exclusive(f"{staged.path}/{name}", file["content"])
            compose_files.append(name)
        recorded_files = [
            {"path": file["path"], "storedAs": name, "sha256": sha256(file["content"])}
            for file, name in zip(request["composeFiles"], compose_files, strict=True)
        ]
        state.write_exclusive(f"{staged.path}/manifest.json", f"{release.canonical}\n")
        state.write_exclusive(f"{staged.path}/images.override.json", f"{dump_json(images_override(component_services))}\n")
        state.write_exclusive(f"{staged.path}/request.json", f"{dump_json({**request, 'composeFiles': recorded_files})}\n")
        env_file = state.stack_environment_file()
        files = [f"{staged.path}/{name}" for name in (*compose_files, "images.override.json")]
        project = Project(self._stack, staged.path, files, env_file)
        config = self._docker.config(project, all_profiles=True)
        validate_merged_config(config, PolicyContext(component_services, secret_services, request["migrationService"], registry))
        long_running = select_long_running_services(self._docker.config(project), request["migrationService"])
        return _Plan(
            state=state, release=release, staged=staged, compose_files=compose_files, files=files, env_file=env_file, config=config,
            component_services=component_services, secret_services=secret_services, long_running=long_running,
            health_services=select_health_services(request["healthServices"], long_running),
        )

    def _pull(self, result: dict[str, Any], plan: _Plan, envelope: Envelope) -> None:
        self._phase(result, "pull")
        self._docker.use_credentials(envelope.username, envelope.token)
        services: dict[str, dict[str, Any]] = plan.config["services"]
        for image in sorted({definition["image"] for definition in services.values()}):
            if not self._docker.pull(image):
                owner = next(name for name, definition in services.items() if definition["image"] == image)
                fail("pull", f"image for service '{owner}' could not be pulled by digest")
        for service, definition in services.items():
            if service not in plan.component_services and service not in plan.secret_services:
                continue
            user = definition.get("user")
            if is_root_user(self._docker.image_user(definition["image"]) if user is None else user):
                fail("compose-policy", f"service '{service}' would run as root; set a non-root USER in the image or Compose user")

    def _render_secrets(self, deployment: _Deployment, plan: _Plan) -> None:
        self._phase(deployment.result, "secrets")
        for service in sorted(plan.secret_services):
            instance = plan.secret_services[service].instance
            before = self._secrets.status(instance)
            record: dict[str, Any] = {
                "instance": instance, "previousCurrent": before.current, "pending": None, "activated": False, "staleDiscarded": None,
            }
            deployment.result["secrets"][service] = record
            if before.pending:
                discarded = self._secrets.discard(instance)
                if not discarded.ok:
                    fail("secrets", f"stale pending runtime-secret generation for '{service}' could not be discarded ({discarded.category})")
                record["staleDiscarded"] = before.pending
            rendered = self._secrets.render(instance)
            if not rendered.ok:
                fail("secrets", f"runtime secrets for '{service}' could not be rendered ({rendered.category}); running services were not changed")
            pending = self._secrets.status(instance).pending
            if not pending:
                fail("secrets", f"render for '{service}' did not produce a pending generation")
            record["pending"] = pending
            deployment.prepared.append(_PreparedSecret(service, instance, before.current))

    def _activate(self, deployment: _Deployment, item: _PreparedSecret) -> OperationResult:
        activated = self._secrets.activate(item.instance)
        if activated.ok:
            item.activated = True
            deployment.result["secrets"][item.service]["activated"] = True
        return activated

    def _migrate(self, deployment: _Deployment, plan: _Plan) -> None:
        request, migration = deployment.request, deployment.result["migration"]
        service, timeout = request["migrationService"], request["migrationTimeoutSeconds"]
        self._phase(deployment.result, "migration")
        migration["status"] = "not-started"  # until the migrator container exists
        # An earlier deployment interrupted mid-migration (helper killed, host
        # restarted) can leave its migrator running. Never remove it or start a
        # concurrent migration; an operator decides.
        if self._docker.one_shot_containers(self._stack, service, running=True):
            fail(
                "migration",
                "a migration container from an earlier, interrupted deployment is still running; it was not stopped and no new migration was "
                "started. Let it finish or stop it deliberately, review its logs and the database, then redeploy",
            )
        secret = next((item for item in deployment.prepared if item.service == service), None)
        if secret:
            activated = self._activate(deployment, secret)
            if not activated.ok:
                fail("secrets", f"migration runtime secrets could not be activated ({activated.category}); the migrator was not started")
        for identifier in self._docker.one_shot_containers(self._stack, service):
            self._docker.remove_container(identifier)
        project, _ = self._project_with_generations(plan)
        name = re.sub(r"[^a-zA-Z0-9_.-]", "-", f"{self._stack}-migration-{plan.staged.attempt}")
        migration["container"] = name
        began = self._seconds()
        outcome = self._docker.run_one_shot(project, service, name, timeout_seconds=timeout)
        migration["durationSeconds"] = round(self._seconds() - began)
        migration["timedOut"] = outcome.timed_out
        migration["exitCode"] = outcome.exit_code
        migration["started"] = migration["databaseMayHaveChanged"] = outcome.created
        if outcome.timed_out:
            migration["status"] = "timed-out"
            unconfirmed = " (the stop could not be confirmed; inspect the container)" if outcome.running else ""
            fail("migration", f"migration did not finish within {timeout} seconds; it was stopped{unconfirmed} and application rollout was blocked")
        if not outcome.created:
            migration["container"] = ""
            code = "unknown" if outcome.command_code is None else outcome.command_code
            fail(
                "migration",
                f"migration container could not be started (docker compose run exit {code}); a declared dependency may be unavailable or "
                "unhealthy. Application rollout was blocked",
            )
        migration["status"] = "failed"
        if outcome.running:
            fail(
                "migration",
                "migration container is still running; a running or healthy migrator is not a completed migration. Application rollout was blocked",
            )
        if outcome.exit_code != 0:
            code = "unknown" if outcome.exit_code is None else outcome.exit_code
            fail("migration", f"migration exited with status {code}; application rollout was blocked")
        migration["status"] = "succeeded"
        self._docker.remove_container(name)
        migration["container"] = ""

    def _project_with_generations(self, plan: _Plan) -> tuple[Project, dict[str, str]]:
        generations = self._current_generations(plan.secret_services, sorted(plan.secret_services))
        generations_file = plan.state.write_generations_override(generations_override(generations))
        return Project(self._stack, plan.staged.path, [*plan.files, generations_file], plan.env_file), generations

    def _roll_out(self, deployment: _Deployment, plan: _Plan) -> dict[str, str]:
        self._phase(deployment.result, "rollout")
        deployment.rollout_started = True
        for item in deployment.prepared:
            if not item.activated:
                activated = self._activate(deployment, item)
                if not activated.ok:
                    fail("secrets", f"runtime secrets for '{item.service}' could not be activated ({activated.category})")
        project, generations = self._project_with_generations(plan)
        up: UpResult = self._docker.up(project, plan.long_running, pull="never")
        if not up.ok:
            fail("rollout", f"docker compose up failed{' (timeout)' if up.timed_out else ''}{_suffix(up.diagnostic)}")
        return generations

    def _handle_failure(self, deployment: _Deployment) -> None:
        result = deployment.result
        if not deployment.rollout_started:
            for item in deployment.prepared:
                if not item.activated:
                    result["secrets"][item.service]["discarded"] = self._discard_quietly(item.instance)
            reason = "failure occurred before application rollout; running services were not changed"
            if result["migration"].get("databaseMayHaveChanged"):
                reason += ", but the migration had started and may have partially changed the database"
            result["restoration"] = {"attempted": False, "outcome": "not-required", "reason": reason}
        elif not deployment.request["rollbackOnHealthFailure"]:
            result["restoration"] = {
                "attempted": False, "outcome": "disabled",
                "reason": "rollback-on-health-failure is false; the failed release was left in place for investigation",
            }
        elif deployment.previous is None or deployment.state is None:
            result["restoration"] = {
                "attempted": False, "outcome": "no-previous-release",
                "reason": "initial deployment failed; there is no recorded release to restore and diagnostics were retained",
            }
        else:
            self._phase(result, "restore")
            result["restoration"] = self._restore(deployment.state, deployment.previous, deployment.prepared)
            if result["restoration"]["outcome"] == "restored":
                result["status"] = "restored-after-failure"

    def _restore(self, state: StackState, previous: Mapping[str, Any], prepared: Iterable[_PreparedSecret]) -> dict[str, Any]:
        """Restore the previously active release. Never runs migrations or touches the database."""
        outcome: dict[str, Any] = {
            "attempted": True, "outcome": "failed", "targetDeploymentId": previous["deploymentId"], "secrets": {}, "health": None, "reason": "",
        }
        try:
            for item in prepared:
                if not item.activated:
                    self._discard_quietly(item.instance)
                    continue
                if not item.previous_current:
                    outcome["secrets"][item.service] = "no-previous-generation"
                    continue
                restored = self._secrets.restore(item.instance)
                outcome["secrets"][item.service] = "restored" if restored.ok else f"failed:{restored.category}"
                if not restored.ok:
                    fail("restore", f"runtime-secret pointer for '{item.service}' could not be restored ({restored.category})")
            secret_services = resolve_secret_services(self.load_registry(self._stack), self._load_instance)
            generations = self._current_generations(secret_services, self._recorded_secret_services(previous))
            generations_file = state.write_generations_override(generations_override(generations))
            up = self._docker.up(
                self._recorded_project(state, previous, generations_file), previous["longRunningServices"], pull="missing", remove_orphans=True,
            )
            if not up.ok:
                fail("restore", f"docker compose up of the previous release failed{_suffix(up.diagnostic)}")
            health = self._verify_health(previous["healthServices"], previous["healthChecks"], previous["healthTimeoutSeconds"])
            outcome["health"] = health
            if not health["healthy"]:
                fail("restore", f"previous release did not become healthy: {health['reason']}")
            outcome["outcome"] = "restored"
            outcome["reason"] = "previous release images and runtime-secret pointers were restored and passed health verification"
            outcome["generations"] = generations
        except Exception as error:  # noqa: BLE001 - a failed restoration is an outcome, not a crash
            outcome["outcome"] = "failed"
            outcome["reason"] = _sanitize_error(error)["message"]
            outcome["manualRecovery"] = (
                "Inspect `docker compose ps` for the stack on the host, the history record and the previous release directory; "
                "see docs/vps-deployment.md#recovery."
            )
        return outcome

    @staticmethod
    def _recorded_secret_services(record: Mapping[str, Any]) -> list[str]:
        recorded = record.get("secretServices")
        return list(recorded) if isinstance(recorded, dict) else []

    def _prune(self, secret_services: Mapping[str, SecretService]) -> dict[str, Any]:
        """Prune runtime-secret generations that no pointer retains and no container of this stack references.

        When container labels cannot be read nothing is pruned (conservative).
        """
        try:
            labels = self._docker.generation_labels(self._stack, GENERATION_LABEL)
        except Exception:  # noqa: BLE001 - pruning is best effort after a successful commit
            labels = None
        if labels is None:
            return {"skipped": "container labels unavailable"}
        summary: dict[str, Any] = {}
        for service in sorted(secret_services):
            instance = secret_services[service].instance
            try:
                status = self._secrets.status(instance)
                retained = {status.current, status.previous, status.pending, *(generation for owner, generation in labels if owner == service)}
                eligible = [generation for generation in status.generations if generation not in retained]
                pruned = self._secrets.prune(instance, eligible) if eligible else OperationResult(True)
                summary[service] = {"removed": eligible} if pruned.ok else {"removed": [], "error": pruned.category}
            except Exception:  # noqa: BLE001
                summary[service] = {"removed": [], "error": "status-unavailable"}
        return summary

    # --- boot-time operations ---------------------------------------------------

    def start(self) -> dict[str, Any]:
        """Boot-time start of the active release. Fails closed without current secret generations."""
        registry = self.load_registry(self._stack)
        state = self._create_state(registry.deployment_path)
        state.verify_root()
        lock = state.acquire_lock(timeout_seconds=registry.lock_timeout_seconds, operation="start")
        try:
            recorded = state.read_active()
            if recorded is None:
                return {"ok": True, "started": False, "reason": "no active release is recorded for this stack"}
            active = _validate_active_record(recorded)
            secret_services = resolve_secret_services(registry, self._load_instance)
            for service in active["longRunningServices"]:
                if service in secret_services and not self._secrets.status(secret_services[service].instance).current:
                    fail("secrets", f"service '{service}' has no current runtime-secret generation; refusing to start (fail closed)")
            generations = self._current_generations(secret_services, self._recorded_secret_services(active))
            generations_file = state.write_generations_override(generations_override(generations))
            up = self._docker.up(self._recorded_project(state, active, generations_file), active["longRunningServices"], pull="never")
            if not up.ok:
                fail("rollout", f"docker compose up failed during start{_suffix(up.diagnostic)}")
            return {"ok": True, "started": True, "deploymentId": active["deploymentId"], "generations": generations}
        finally:
            lock.release()

    def stop(self) -> dict[str, Any]:
        registry = self.load_registry(self._stack)
        state = self._create_state(registry.deployment_path)
        recorded = state.read_active()
        if recorded is None:
            return {"ok": True, "stopped": False}
        active = _validate_active_record(recorded)
        if not self._docker.stop(self._recorded_project(state, active)):
            fail("rollout", "docker compose stop failed")
        return {"ok": True, "stopped": True, "deploymentId": active["deploymentId"]}
