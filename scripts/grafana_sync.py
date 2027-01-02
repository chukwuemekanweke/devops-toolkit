"""Synchronize classic dashboards through Grafana's versioned resource API."""
from __future__ import annotations

import hashlib
import http.client
import json
import os
import re
import ssl
import sys
import time
from collections import Counter
from collections.abc import Callable
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, quote, urlencode, urlsplit

Obj = dict[str, Any]
UID = r"[a-zA-Z0-9_-]{1,40}"
NAME = r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,99}"
BUILTINS = {"-- Grafana --", "-- Mixed --", "-- Dashboard --", "__expr__", "grafana"}


class Failure(Exception):
    """Only fixed messages and validated identifiers may be reported."""


class DeploymentChanged(Failure):
    """Stop the whole batch if the release can no longer be verified."""


def require(condition: object, message: str) -> None:
    if not condition:
        raise Failure(message)


def matches(pattern: str, value: Any) -> bool:
    return isinstance(value, str) and re.fullmatch(pattern, value) is not None


def unique(pairs: list[tuple[str, Any]]) -> Obj:
    result: Obj = {}
    for key, value in pairs:
        require(key not in result, "duplicate JSON key")
        result[key] = value
    return result


def decode(raw: str | bytes) -> Any:
    try:
        value = json.loads(raw, object_pairs_hook=unique)
        json.dumps(value, allow_nan=False)
        return value
    except ValueError:
        raise Failure("invalid JSON") from None


def safe_path(root: Path, name: str) -> Path:
    require(matches(r"[A-Za-z0-9_./-]+", name), "unsafe path")
    for part in name.split("/"):
        require(part not in ("", ".", ".."), "unsafe path")
        root /= part
        require(not root.is_symlink(), "symlink rejected")
    return root


def discover(directory: Path) -> dict[str, Obj]:
    result: dict[str, Obj] = {}
    require(directory.is_dir(), "missing dashboard directory")
    for path in sorted(directory.rglob("*")):
        require(not path.is_symlink(), "symlink rejected")
        if path.suffix != ".json" or path.is_dir():
            continue
        require(path.is_file(), "invalid dashboard path")
        board = decode(path.read_bytes())
        if not isinstance(board, dict) or not {"panels", "schemaVersion", "uid"}.intersection(board):
            continue
        uid = board.get("uid")
        require(matches(UID, uid) and uid not in result, "duplicate or invalid dashboard UID")
        require(isinstance(board.get("title"), str) and board["title"].strip()
                and isinstance(board.get("panels"), list)
                and all(isinstance(p, dict) and p.get("type") for p in board["panels"])
                and isinstance(board.get("tags", []), list)
                and all(isinstance(tag, str) and tag for tag in board.get("tags", [])), f"invalid dashboard {uid}")
        result[str(uid)] = board
    require(result, "no dashboards discovered")
    return result


def identity(*parts: str) -> str:
    digest = hashlib.sha256(json.dumps(parts).encode()).hexdigest()[:20]
    return re.sub("[^a-z0-9]", "-", parts[-1].lower())[:18] + "-" + digest


def effective(spec: Obj) -> Obj:
    return {k: v for k, v in spec.items() if k not in ("id", "uid", "version", "iteration")}


class Plan:
    def __init__(self, root: Path, environment: str, settings: Obj | None) -> None:
        cfg = decode(safe_path(root, os.environ.get("CONFIG", ".github/grafana-dashboards.json")).read_bytes())
        require(isinstance(cfg, dict) and set(cfg) == {"project", "directory", "sources", "selectors"}
                and matches(NAME, cfg["project"]) and matches(NAME, environment), "invalid project or configuration")
        self.project = cfg["project"]
        self.folder = identity(self.project, environment)
        self.title = f"{self.project} - {environment}"
        self.types = cfg["sources"]
        selectors = cfg["selectors"]
        require(isinstance(self.types, dict) and self.types and isinstance(selectors, dict)
                and all(matches(UID, k) and matches(NAME, v) for k, v in self.types.items()),
                "invalid source mappings")
        if settings is None:
            settings = {"sources": {k: k for k in self.types}, "selectors": {k: [k] for k in selectors},
                        "isolated": self.title}
        require(isinstance(settings, dict) and set(settings) == {"sources", "selectors", "isolated"}
                and settings["isolated"] == self.title, f"confirm isolated sources for {self.title}")
        self.sources = settings["sources"]
        values = settings["selectors"]
        require(isinstance(self.sources, dict) and self.sources.keys() == self.types.keys()
                and all(matches(UID, uid) and uid not in BUILTINS for uid in self.sources.values())
                and len(set(self.sources.values())) == len(self.sources)
                and isinstance(values, dict) and values.keys() == selectors.keys(), "invalid target mappings")
        self.rules: dict[tuple[str, str], list[str]] = {}
        for key, rule in selectors.items():
            require(matches(NAME, key) and isinstance(rule, dict) and set(rule) == {"label", "value"}
                    and matches(r"[a-zA-Z_]\w*", rule["label"]) and matches(r'[^"\\\n]+', rule["value"])
                    and isinstance(values[key], list) and values[key]
                    and all(matches(r"[A-Za-z0-9_./-]+", v) for v in values[key]), "invalid selector")
            self.rules[rule["label"], rule["value"]] = values[key]
        require(len(self.rules) == len(selectors), "duplicate selector")
        boards = discover(safe_path(root, cfg["directory"]))
        self.ids = {uid: identity(self.project, environment, uid) for uid in boards}
        self.boards = {uid: self.transform(effective(board)) for uid, board in boards.items()}
        for board in self.boards.values():
            board.setdefault("tags", []).append(self.folder)

    def source(self, value: Any) -> str:
        if value in BUILTINS:
            return str(value)
        require(value in self.sources, "unmapped data source")
        return str(self.sources[value])

    def selector(self, match: re.Match[str]) -> str:
        label, op, value = match.groups()
        if (label, value) in self.rules:
            items = self.rules[label, value]
        elif op == "=~" and any((label, part) in self.rules for part in value.split("|")):
            items = [item for part in value.split("|") for item in self.rules[label, part]]
        else:
            return match[0]
        require(op == "=~" or len(items) == 1, "multiple values for equality selector")
        replacement = "|".join(v.replace(".", "[.]") for v in items) if op == "=~" else items[0]
        return f'{label}{op}"{replacement}"'

    def link(self, url: str) -> str:
        parsed = urlsplit(url)
        if not parsed.path.startswith(("/explore", "/d/")) and "datasource" not in parsed.query:
            return url
        require(not parsed.netloc and not parsed.scheme, "use relative dashboard links")
        path = parsed.path.split("/")
        if parsed.path.startswith("/d/"):
            path[2] = self.ids[path[2]]
        query = []
        for key, value in parse_qsl(parsed.query, keep_blank_values=True):
            if key in ("panes", "left", "right"):
                value = json.dumps(self.transform(decode(value)), separators=(",", ":"))
            elif key in ("datasource", "datasourceUid"):
                value = self.source(value)
            query.append((key, value))
        return parsed._replace(path="/".join(path), query=urlencode(query, quote_via=quote, safe="$")).geturl()

    def transform(self, obj: Any) -> Any:
        if isinstance(obj, list):
            return [self.transform(v) for v in obj]
        if not isinstance(obj, dict):
            return obj
        result: Obj = {}
        for key, value in obj.items():
            if key in ("datasource", "datasourceUid") and value is not None:
                if isinstance(value, dict):
                    uid = value["uid"]
                    require(uid in BUILTINS or uid in self.types and value.get("type", self.types[uid]) == self.types[uid],
                            "unknown data source or type mismatch")
                    result[key] = dict(value, uid=self.source(uid))
                else:
                    result[key] = self.source(value)
            elif obj.get("type") == "datasource" and key in ("current", "options"):
                entries = value if isinstance(value, list) else [value]
                for entry in entries:
                    if entry.get("value") and entry["value"] != "$__all":
                        entry["value"] = self.source(entry["value"])
                        entry["text"] = entry["value"]
                result[key] = value
            elif key == "dashboardUid":
                result[key] = self.ids[value]
            elif key == "url" and isinstance(value, str):
                result[key] = self.link(value)
            elif key in ("query", "expr", "definition") and isinstance(value, str):
                result[key] = re.sub(r'\b(\w+)(=~?)"([^"]*)"', self.selector, value)
            elif key == "tags" and (obj.get("type") == "dashboards" or "panels" in obj):
                result[key] = [identity(self.folder, tag) for tag in value]
            else:
                result[key] = self.transform(value)
        if obj.get("type") == "dashboards" and not result.get("tags"):
            result["tags"] = [self.folder]
        return result


class Client:
    def __init__(self, host: str, token: str) -> None:
        require(token and token.isascii() and token.isprintable(), "missing or invalid credential")
        self.before_write: Callable[[], None] | None = None
        self.host = host
        self.headers = {"Authorization": "Bearer " + token, "Content-Type": "application/json",
                        "User-Agent": "dashboard-sync"}

    def request(self, path: str, method: str = "GET", body: Obj | None = None, *, missing: bool = False) -> Any:
        for attempt in range(3):
            if method != "GET" and self.before_write:
                try:
                    self.before_write()
                except Exception:
                    raise DeploymentChanged("active deployment could not be confirmed") from None
            delay = 2 ** attempt
            conn = http.client.HTTPSConnection(self.host, timeout=15)
            try:
                conn.request(method, path, json.dumps(body).encode() if body else None, self.headers)
                response = conn.getresponse()
                status = response.status
                if status == 404 and missing:
                    return None
                if status in (200, 201):
                    result = decode(response.read())
                    require(isinstance(result, (dict, list)), "invalid API response")
                    return result
                require(status in (408, 429, 500, 502, 503, 504), f"HTTP {status}")
                retry = response.getheader("Retry-After")
                if retry:
                    delay = int(retry) if retry.isdigit() else max(1, int(
                        (parsedate_to_datetime(retry) - datetime.now(timezone.utc)).total_seconds()) + 1)
                    require(delay <= 60, "retry window exceeded")
                message = f"HTTP {status}"
            except ssl.SSLError:
                raise Failure("TLS failure") from None
            except (OSError, http.client.HTTPException):
                message = "connection failure"
            finally:
                conn.close()
            if attempt == 2:
                raise Failure(message)
            time.sleep(delay)
        raise Failure("retry limit")


def active(api: Client, env: str, stack: str, workflow: str) -> str:
    """Accept only the latest deployment. Ambiguous, pending or failed evidence blocks writes."""
    repo = os.environ["GITHUB_REPOSITORY"]
    require(matches(NAME, env) and matches(NAME, stack) and matches(NAME, workflow), "invalid deployment inputs")
    base = f"/repos/{repo}"
    rows = api.request(f"{base}/deployments?environment={env}&per_page=1")
    require(rows and rows[0]["environment"] == env and rows[0]["ref"] in ("main", "refs/heads/main"), "no main deployment")
    deployment = rows[0]
    statuses = api.request(f"{base}/deployments/{int(deployment['id'])}/statuses?per_page=1")
    require(statuses and statuses[0]["state"] == "success", "latest deployment is not successful")
    link = re.fullmatch(re.escape(f"https://github.com/{repo}/actions/runs/") + r"(\d+)/job/(\d+)",
                        statuses[0]["log_url"])
    if not link:
        raise Failure("missing deployment job evidence")
    run_id, job_id = link.groups()
    run = api.request(f"{base}/actions/runs/{run_id}")
    job = api.request(f"{base}/actions/jobs/{job_id}")
    sha = deployment["sha"]
    require(matches("[a-f0-9]{40}", sha) and run["event"] == "push" and run["head_branch"] == "main"
            and run["path"] == f".github/workflows/{workflow}" and job["run_id"] == int(run_id)
            and job["conclusion"] == "success" and job["name"].split(" / ")[-1] == f"Deploy {stack} to {env}"
            and job["head_sha"] == run["head_sha"] == sha, "untrusted deployment evidence")
    if os.environ["GITHUB_EVENT_NAME"] == "push":
        require(sha == os.environ["GITHUB_SHA"], "stale deployment")
    return str(sha)


def checked(resource: Obj, name: str) -> Obj:
    meta = resource["metadata"]
    require(meta["name"] == name and meta["resourceVersion"] and isinstance(resource["spec"], dict),
            "invalid Grafana resource")
    return dict(meta)


def totals(counts: Counter[str]) -> str:
    return " | ".join(f"{k} {counts[k]}" for k in ("created", "updated", "unchanged", "failed"))


def sync(plan: Plan, api: Client, namespace: str, guard: Callable[[], None], report: list[str]) -> None:
    require(matches(r"stacks-[1-9]\d*", namespace), "invalid Cloud namespace")
    for local, uid in plan.sources.items():
        source = api.request("/api/datasources/uid/" + uid)
        require(source["uid"] == uid and source["type"] == plan.types[local], f"wrong data source for {local}")

    folders = f"/apis/folder.grafana.app/v1/namespaces/{namespace}/folders"
    dashboards = f"/apis/dashboard.grafana.app/v1/namespaces/{namespace}/dashboards"
    folder = api.request(f"{folders}/{plan.folder}", missing=True)
    if folder is not None:
        checked(folder, plan.folder)
        require(folder["spec"]["title"] == plan.title, "folder collision")

    # Read and check all ownership before writing anything. Preserve unrelated annotations on PUT.
    pending: dict[str, tuple[str, Obj]] = {}
    for local, spec in plan.boards.items():
        name = plan.ids[local]
        old = api.request(f"{dashboards}/{name}", missing=True)
        metadata: Obj = {"name": name, "annotations": {"grafana.app/folder": plan.folder}}
        if old is not None:
            meta = checked(old, name)
            require(meta.get("annotations", {}).get("grafana.app/folder") == plan.folder
                    and plan.folder in old["spec"].get("tags", []), f"unmanaged dashboard {local}")
            if effective(old["spec"]) == spec:
                continue
            metadata = meta
        pending[local] = ("POST" if old is None else "PUT", {
            "apiVersion": "dashboard.grafana.app/v1", "kind": "Dashboard", "metadata": metadata, "spec": spec})

    api.before_write = guard
    if folder is None:
        created = api.request(folders, "POST", {"apiVersion": "folder.grafana.app/v1", "kind": "Folder",
                              "metadata": {"name": plan.folder}, "spec": {"title": plan.title}})
        checked(created, plan.folder)
        require(created["spec"]["title"] == plan.title, "wrong folder returned")

    counts: Counter[str] = Counter()
    for local, name in plan.ids.items():
        status = "unchanged"
        if local in pending:
            method, body = pending[local]
            try:
                saved = api.request(dashboards + ("/" + name if method == "PUT" else ""), method, body)
                meta = checked(saved, name)
                require(meta["annotations"]["grafana.app/folder"] == plan.folder
                        and effective(saved["spec"]) == body["spec"], "unexpected saved definition")
                status = "created" if method == "POST" else "updated"
            except (Failure, KeyError, TypeError) as exc:
                status = "failed"
                reason = str(exc) if isinstance(exc, Failure) else "invalid response"
                report.append(f"- {local} failed ({reason})")
                if isinstance(exc, DeploymentChanged):
                    counts[status] += 1
                    report[1] = totals(counts)
                    raise
        if status != "failed":
            report.append(f"- [{local}](https://{api.host}/d/{name}) {status}")
        counts[status] += 1
        report[1] = totals(counts)
    require(not counts["failed"], "dashboard write failures")


def main(report: list[str]) -> None:
    mode = sys.argv[1]
    if mode == "validate":
        plan = Plan(Path("caller"), "validation", None)
        report.append(f"Validated {len(plan.boards)} dashboards for {plan.project}")
        return
    require(os.environ["GITHUB_EVENT_NAME"] in ("workflow_dispatch", "push")
            and os.environ["GITHUB_REF"] == "refs/heads/main", "untrusted event")
    github = Client("api.github.com", os.environ["GH_TOKEN"])
    env = os.environ["ENVIRONMENT"]

    def revision() -> str:
        return active(github, env, os.environ["STACK"], os.environ["DEPLOY_WORKFLOW"])

    sha = revision()
    if mode == "resolve":
        with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as out:
            print(f"sha={sha}", file=out)
        return

    def guard() -> None:
        require(revision() == sha, "active deployment changed")

    require(mode == "sync" and os.environ["RELEASE"] == sha, "stale checkout")
    plan = Plan(Path("caller"), env, decode(os.environ["TARGET"]))
    report.extend([totals(Counter()), f"{plan.title} / {plan.folder} / {sha} / discovered {len(plan.boards)}"])
    url = os.environ["GRAFANA_URL"].rstrip("/")
    require(matches(r"https://[a-z0-9][a-z0-9-]*\.grafana\.net", url), "invalid Grafana Cloud origin")
    api = Client(url[8:], os.environ["GRAFANA_TOKEN"])
    sync(plan, api, os.environ["NAMESPACE"], guard, report)


if __name__ == "__main__":
    summary = ["## Grafana dashboard synchronization"]
    try:
        main(summary)
    except Exception as error:
        summary.append(str(error) if isinstance(error, Failure) else "Invalid configuration, path or API response")
        sys.exit(1)
    finally:
        if len(summary) > 1:
            print("\n".join(summary))
            if os.getenv("GITHUB_STEP_SUMMARY"):
                with open(os.environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as stream:
                    print("\n".join(summary), file=stream)
