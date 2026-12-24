"""Deployment health verification.

Service-state contract for each required long-running service:

* every container of the service exists and is `running`;
* when the image/Compose defines a Docker health check, it is `healthy`;
* without a health check, the same container stays running for a stability
  window (min(10s, timeout/2)) rather than being assumed healthy;
* it is not restarted by Docker (restart policy) during verification.

`exited`, `dead`, `unhealthy` or a restart during verification fail immediately.
HTTP checks run from the host against registry-approved hosts and must return an
expected status. Success requires every service and every HTTP check to pass in
one round.
"""

from __future__ import annotations

import http.client
import threading
import time
from collections.abc import Callable, Iterable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit

from .compose_policy import is_loopback
from .contract import fail
from .docker import ContainerState

# Returns the HTTP status code; any exception means "no response".
Fetch = Callable[[str], int]
HTTP_TIMEOUT_SECONDS = 5.0


def stability_window(timeout_seconds: float) -> float:
    return min(10.0, timeout_seconds / 2)


def assert_health_check_hosts(checks: Iterable[Mapping[str, Any]], allowed_hosts: Sequence[str]) -> None:
    for check in checks:
        host = (urlsplit(check["url"]).hostname or "").lower()
        if host not in allowed_hosts and not ("127.0.0.1" in allowed_hosts and is_loopback(host)):
            fail("validation", f"health check '{check['name']}' targets a host that the host registry does not allow")


@dataclass(frozen=True)
class ServiceEvaluation:
    ok: bool
    failed_fast: str | None
    services: list[dict[str, Any]]


def evaluate_services(
    entries: Sequence[ContainerState] | None, services: Iterable[str], tracker: dict[str, float], now: float, window: float,
    restarts: dict[str, int] | None = None,
) -> ServiceEvaluation:
    """Evaluate one round. `tracker` (first seen running) and `restarts` (baselines) persist between rounds."""
    baselines = {} if restarts is None else restarts
    results: list[dict[str, Any]] = []
    failures: list[str] = []
    for service in services:
        containers = [entry for entry in entries or [] if entry.service == service and not entry.one_off]
        if not containers:
            results.append({"service": service, "ok": False, "state": "missing", "health": ""})
            continue
        ready = [_evaluate_container(container, tracker, baselines, now, window, failures) for container in containers]
        running = {f"{service}/{container.id}" for container in containers if container.state == "running"}
        for key in [key for key in tracker if key.startswith(f"{service}/") and key not in running]:
            del tracker[key]
        last = containers[-1]
        exit_code = None if last.state == "running" else last.exit_code
        results.append({"service": service, "state": last.state, "health": last.health, "exitCode": exit_code, "ok": all(ready)})
    return ServiceEvaluation(all(item["ok"] for item in results), failures[0] if failures else None, results)


def _evaluate_container(
    container: ContainerState, tracker: dict[str, float], baselines: dict[str, int], now: float, window: float, failures: list[str],
) -> bool:
    service = container.service
    if container.state in ("exited", "dead"):
        failures.append(f"{service} is {container.state}")
        return False
    if container.restart_count is not None and container.restart_count > baselines.setdefault(container.id, container.restart_count):
        failures.append(f"{service} terminated and was restarted during health verification")
        return False
    if container.health == "unhealthy":
        failures.append(f"{service} is unhealthy")
        return False
    if container.state != "running":
        return False
    if container.health:
        return container.health == "healthy"
    return now - tracker.setdefault(f"{service}/{container.id}", now) >= window


def fetch_status(url: str, timeout: float = HTTP_TIMEOUT_SECONDS) -> int:
    """GET without redirects, proxies or body handling, bounded by one overall timeout."""
    parts = urlsplit(url)
    connection_type = http.client.HTTPSConnection if parts.scheme == "https" else http.client.HTTPConnection
    connection = connection_type(parts.hostname or "", parts.port, timeout=timeout)
    outcome: list[int] = []

    def request() -> None:
        try:
            target = (parts.path or "/") + (f"?{parts.query}" if parts.query else "")
            connection.request("GET", target, headers={"Accept": "*/*", "User-Agent": "vps-deploy", "Connection": "close"})
            outcome.append(connection.getresponse().status)  # the body is never read or logged
        except Exception:  # noqa: BLE001 - reported as "no response"
            pass
        finally:
            connection.close()

    # Socket timeouts apply per operation; the join bounds a server that trickles bytes.
    worker = threading.Thread(target=request, daemon=True)
    worker.start()
    worker.join(timeout)
    if not outcome:
        raise TimeoutError("no response")
    return outcome[0]


def run_http_check(check: Mapping[str, Any], fetch: Fetch = fetch_status) -> dict[str, Any]:
    try:
        status: int | None = fetch(check["url"])
    except Exception:  # noqa: BLE001 - any transport failure is "no response"
        status = None
    return {"name": check["name"], "status": status, "ok": status in check["expectedStatus"]}


def verify_health(
    *, services: Sequence[str], checks: Sequence[Mapping[str, Any]], timeout_seconds: float,
    inspect: Callable[[], Sequence[ContainerState] | None], fetch: Fetch = fetch_status, now: Callable[[], float] = time.time,
    sleep: Callable[[float], None] = time.sleep, interval_seconds: float = 3.0,
) -> dict[str, Any]:
    started = now()
    deadline = started + timeout_seconds
    window = stability_window(timeout_seconds)
    tracker: dict[str, float] = {}
    restarts: dict[str, int] = {}
    rounds = 0
    while True:
        rounds += 1
        evaluation = evaluate_services(inspect(), services, tracker, now(), window, restarts)
        check_results: list[dict[str, Any]] = []
        if evaluation.failed_fast is None and checks:
            with ThreadPoolExecutor(max_workers=len(checks)) as pool:
                check_results = list(pool.map(lambda check: run_http_check(check, fetch), checks))
        reason: str | None = None
        healthy = False
        if evaluation.failed_fast is not None:
            reason = evaluation.failed_fast
        elif evaluation.ok and all(item["ok"] for item in check_results):
            healthy, reason = True, "all required checks passed"
        elif now() >= deadline:
            reason = f"health timeout after {timeout_seconds}s: {_pending_reason(evaluation, check_results)}"
        if reason is not None:
            return {
                "healthy": healthy, "reason": reason, "rounds": rounds, "durationSeconds": round(now() - started),
                "services": evaluation.services, "checks": check_results,
            }
        sleep(min(interval_seconds, max(0.0, deadline - now())))


def _pending_reason(evaluation: ServiceEvaluation, checks: Sequence[Mapping[str, Any]]) -> str:
    for service in evaluation.services:
        if not service["ok"]:
            health = f"/{service['health']}" if service["health"] else ""
            return f"{service['service']} did not become ready ({service['state']}{health})"
    check = next(item for item in checks if not item["ok"])
    return f"health check '{check['name']}' returned {check['status'] if check['status'] is not None else 'no response'}"
