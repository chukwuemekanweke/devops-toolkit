from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import replace
from http.server import BaseHTTPRequestHandler, HTTPServer
from threading import Thread
from typing import Any

import pytest

from helpers.support import contains
from vps_deploy.contract import DeployError
from vps_deploy.docker import CommandResult, ContainerState, DockerCompose, OneShotResult, Project, parse_compose_ps, parse_restart_counts
from vps_deploy.health import assert_health_check_hosts, evaluate_services, fetch_status, verify_health


def entry(service: str, **overrides: Any) -> ContainerState:
    return replace(ContainerState(id=f"{service}-1", service=service, state="running", health="healthy"), **overrides)


# --- service-state health contract ---


def test_accepts_running_healthy_containers_and_ignores_one_off_containers() -> None:
    result = evaluate_services([entry("api"), entry("api", id="migration", one_off=True, state="exited", exit_code=1)], ["api"], {}, 0, 10)
    assert (result.ok, result.failed_fast) == (True, None)


@pytest.mark.parametrize(("container", "reason"), [
    (entry("api", health="unhealthy"), "api is unhealthy"),
    (entry("api", state="exited", exit_code=1), "api is exited"),
    (entry("api", state="dead"), "api is dead"),
])
def test_fails_fast_on_terminal_container_states(container: ContainerState, reason: str) -> None:
    result = evaluate_services([container], ["api"], {}, 0, 10)
    assert (result.ok, result.failed_fast) == (False, reason)


def test_reports_missing_required_containers_without_failing_fast() -> None:
    result = evaluate_services([entry("api")], ["api", "worker"], {}, 0, 10)
    assert (result.ok, result.failed_fast) == (False, None)
    assert contains(next(item for item in result.services if item["service"] == "worker"), {"ok": False, "state": "missing"})


def test_does_not_accept_a_starting_health_check_or_a_restarting_container() -> None:
    assert not evaluate_services([entry("api", health="starting")], ["api"], {}, 0, 10).ok
    assert not evaluate_services([entry("api", state="restarting", health="")], ["api"], {}, 0, 10).ok


def test_requires_a_stability_window_for_containers_without_a_health_check() -> None:
    tracker: dict[str, float] = {}
    worker = entry("worker", health="")
    assert not evaluate_services([worker], ["worker"], tracker, 0, 10).ok
    assert not evaluate_services([worker], ["worker"], tracker, 9.999, 10).ok
    assert evaluate_services([worker], ["worker"], tracker, 10, 10).ok
    # A replaced container restarts the window.
    assert not evaluate_services([replace(worker, id="worker-2")], ["worker"], tracker, 11, 10).ok


def test_fails_fast_when_a_container_is_restarted_by_its_restart_policy() -> None:
    restarts: dict[str, int] = {}
    tracker: dict[str, float] = {}
    assert evaluate_services([entry("api", restart_count=4)], ["api"], tracker, 0, 10, restarts).ok
    assert evaluate_services([entry("api", restart_count=4)], ["api"], tracker, 1, 10, restarts).ok
    result = evaluate_services([entry("api", restart_count=5)], ["api"], tracker, 2, 10, restarts)
    assert (result.ok, result.failed_fast) == (False, "api terminated and was restarted during health verification")


def test_only_allows_http_checks_to_registry_approved_hosts() -> None:
    assert_health_check_hosts([{"name": "api", "url": "http://localhost:8080/health"}], ["127.0.0.1"])
    with pytest.raises(DeployError, match="does not allow"):
        assert_health_check_hosts([{"name": "meta", "url": "http://169.254.169.254/"}], ["127.0.0.1"])


# --- bounded health verification ---


def verify(fetch: Callable[[str], int], *, timeout: int, inspect: Callable[[], Any] = lambda: [entry("api")], name: str = "api") -> dict[str, Any]:
    clock = [0.0]

    def sleep(seconds: float) -> None:
        clock[0] += seconds

    return verify_health(
        services=["api"], checks=[{"name": name, "url": "http://127.0.0.1/health", "expectedStatus": [200]}], timeout_seconds=timeout,
        inspect=inspect, fetch=fetch, now=lambda: clock[0], sleep=sleep, interval_seconds=1,
    )


def test_retries_http_readiness_until_it_passes_within_the_window() -> None:
    statuses = iter([503, 503, 200])
    assert contains(verify(lambda url: next(statuses), timeout=30), {"healthy": True, "rounds": 3})


def test_fails_at_the_deadline_naming_the_failing_check_and_its_status_only() -> None:
    result = verify(lambda url: 500, timeout=10, name="readiness")
    assert result["healthy"] is False
    assert result["reason"] == "health timeout after 10s: health check 'readiness' returned 500"


def test_treats_a_network_failure_as_no_response_and_an_unavailable_inspector_as_missing_services() -> None:
    def refuse(url: str) -> int:
        raise ConnectionRefusedError

    result = verify(refuse, timeout=10, inspect=lambda: None)
    assert result["healthy"] is False
    assert "api did not become ready (missing)" in result["reason"]
    assert result["checks"] == [{"name": "api", "status": None, "ok": False}]


def test_fetch_reports_only_the_status_and_never_follows_redirects(monkeypatch: pytest.MonkeyPatch) -> None:
    requested: list[str] = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            requested.append(self.path)
            self.send_response(302 if self.path == "/redirect" else 503)
            self.send_header("Location", "/elsewhere")
            self.end_headers()
            self.wfile.write(b"connection-string=sentinel")

        def log_message(self, *_: Any) -> None:
            pass

    monkeypatch.setenv("http_proxy", "http://127.0.0.1:1")  # a proxy must never see host-local checks
    server = HTTPServer(("127.0.0.1", 0), Handler)
    Thread(target=server.serve_forever, daemon=True).start()
    try:
        base = f"http://127.0.0.1:{server.server_port}"
        assert fetch_status(f"{base}/health?full=1") == 503
        assert fetch_status(f"{base}/redirect") == 302
    finally:
        server.shutdown()
        server.server_close()
    assert requested == ["/health?full=1", "/redirect"]


# --- docker adapter migration evidence ---

PROJECT = Project("stack", "/srv/stack/releases/x", ["/srv/stack/releases/x/compose-1.yml"])


def adapter(respond: Callable[[list[str]], CommandResult]) -> tuple[DockerCompose, list[list[str]]]:
    calls: list[list[str]] = []

    def run(command: str, args: Any, **options: Any) -> CommandResult:
        calls.append(list(args))
        return respond(list(args))

    return DockerCompose(temporary_root="/tmp", run=run), calls


def is_inspect(args: list[str]) -> bool:
    return args[:2] == ["container", "inspect"]


def run_migrator(docker: DockerCompose) -> OneShotResult:
    return docker.run_one_shot(PROJECT, "migrator", "stack-migration-1", timeout_seconds=1)


def test_reports_success_only_from_the_stopped_containers_recorded_exit_code() -> None:
    docker, _ = adapter(lambda args: CommandResult(0, stdout=json.dumps({"Running": False, "ExitCode": 0}) if is_inspect(args) else ""))
    assert run_migrator(docker) == OneShotResult(timed_out=False, created=True, exit_code=0, running=False, command_code=0)


def test_never_derives_a_zero_exit_code_from_the_cli_when_the_container_does_not_exist() -> None:
    docker, _ = adapter(lambda args: CommandResult(1 if is_inspect(args) else 0))
    outcome = run_migrator(docker)
    assert (outcome.created, outcome.exit_code, outcome.command_code) == (False, None, 0)


def test_does_not_report_an_exit_code_for_a_container_that_is_still_running() -> None:
    state = json.dumps({"Running": True, "ExitCode": 0, "Health": {"Status": "healthy"}})
    docker, _ = adapter(lambda args: CommandResult(0, stdout=state if is_inspect(args) else ""))
    outcome = run_migrator(docker)
    assert (outcome.created, outcome.running, outcome.exit_code) == (True, True, None)


def test_kills_the_migrator_after_a_timeout() -> None:
    def respond(args: list[str]) -> CommandResult:
        if "run" in args:
            return CommandResult(137, timed_out=True)
        return CommandResult(0, stdout=json.dumps({"Running": False, "ExitCode": 137}) if is_inspect(args) else "")

    docker, calls = adapter(respond)
    outcome = run_migrator(docker)
    assert (outcome.timed_out, outcome.exit_code, outcome.command_code) == (True, 137, None)
    assert any(call[:2] == ["kill", "stack-migration-1"] for call in calls)


def test_lists_running_one_off_migrators_and_fails_closed_when_docker_cannot_answer() -> None:
    docker, calls = adapter(lambda args: CommandResult(0, stdout="abc123\n"))
    assert docker.one_shot_containers("stack", "migrator", running=True) == ["abc123"]
    assert "status=running" in calls[0]
    broken, _ = adapter(lambda args: CommandResult(1))
    with pytest.raises(DeployError, match="could not determine"):
        broken.one_shot_containers("stack", "migrator", running=True)
    assert broken.one_shot_containers("stack", "migrator") == []


def test_attaches_docker_restart_counts_to_compose_ps_entries() -> None:
    full = "a" * 64
    listing = json.dumps({"ID": full[:12], "Service": "api", "State": "running", "Health": "healthy", "Labels": ""})
    docker, _ = adapter(lambda args: CommandResult(0, stdout=listing if "ps" in args else f"{full} 3\n"))
    assert docker.ps("stack") == [ContainerState(id=full[:12], service="api", state="running", health="healthy", restart_count=3)]
    assert parse_restart_counts("junk\n") == {}
    assert parse_compose_ps("") == []
