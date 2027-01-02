import json
from copy import deepcopy
from pathlib import Path
from unittest.mock import Mock
from urllib.parse import parse_qs, quote, urlsplit

import pytest

import grafana_sync as g


@pytest.fixture
def root(tmp_path, monkeypatch):
    monkeypatch.setenv("CONFIG", "config.json")
    cfg = {"project": "Example", "directory": "boards",
           "sources": {"Logs": "loki", "Metrics": "prometheus", "Traces": "tempo", "Profiles": "grafana-pyroscope-datasource"},
           "selectors": {"service": {"label": "job", "value": "local"}}}
    (tmp_path / "config.json").write_text(json.dumps(cfg))
    folder = tmp_path / "boards"
    folder.mkdir()
    (folder / "other.json").write_text('{"unrelated": true}')
    for name in ("two", "one"):
        board = {"uid": name, "title": name, "panels": [], "tags": ["group"]}
        (folder / f"{name}.json").write_text(json.dumps(board))
    return tmp_path


@pytest.fixture
def plan(root):
    return g.Plan(root, "dev", {"isolated": "Example - dev",
                  "sources": {"Logs": "L", "Metrics": "M", "Traces": "T", "Profiles": "P"},
                  "selectors": {"service": ["App.Api"]}})


@pytest.mark.parametrize("name", ["../boards", "/tmp", "a/../boards", "C:/boards", "a\\b", ".", ""])
def test_paths(root, name):
    with pytest.raises(g.Failure):
        g.safe_path(root, name)


def test_discovery(root):
    folder = root / "boards"
    assert list(g.discover(folder)) == ["one", "two"]
    for path in (root / "absent", root / "empty"):
        if path.name == "empty":
            path.mkdir()
        with pytest.raises(g.Failure):
            g.discover(path)
    for data in ("{", '{"uid":"one","uid":"x"}', '{"uid":"bad"}', (folder / "one.json").read_text()):
        (folder / "bad.json").write_text(data)
        with pytest.raises(g.Failure):
            g.discover(folder)


def test_symlink(root):
    try:
        (root / "boards" / "escaped.json").symlink_to(root / "config.json")
    except OSError:
        pytest.skip("symlink privilege required")
    with pytest.raises(g.Failure):
        g.discover(root / "boards")


def test_transform(plan, root):
    state = quote(json.dumps({"p": {"datasource": "Traces", "queries": [{"datasource": {"uid": "Logs"}}]}}))
    obj = {"panels": [{"datasource": "-- Mixed --", "panels": [{"datasource": "Metrics",
            "targets": [{"datasource": "Logs", "expr": 'sum(x{job=~"local"})'}]}]}],
           "links": [{"type": "dashboards", "tags": ["group"]}, {"url": "/d/two/view"},
                     {"url": "/explore?panes=" + state}],
           "annotations": [{"datasource": "-- Grafana --"}, {"datasourceUid": "Profiles"}],
           "templating": [{"datasource": "Logs"}, {"type": "datasource", "current": {"value": "Traces"}}],
           "title": "Logs"}
    out = plan.transform(obj)
    nested = out["panels"][0]["panels"][0]
    assert nested["datasource"] == "M"
    assert nested["targets"] == [{"datasource": "L", "expr": 'sum(x{job=~"App[.]Api"})'}]
    assert out["panels"][0]["datasource"] == "-- Mixed --"
    assert out["annotations"] == [{"datasource": "-- Grafana --"}, {"datasourceUid": "P"}]
    assert out["title"] == "Logs" and out["templating"][0]["datasource"] == "L"
    assert out["templating"][1]["current"]["value"] == "T"
    assert out["links"][0]["tags"] == plan.boards["one"]["tags"][:1]
    assert out["links"][1]["url"] == "/d/" + plan.ids["two"] + "/view"
    pane = json.loads(parse_qs(urlsplit(out["links"][2]["url"]).query)["panes"][0])["p"]
    assert pane["datasource"] == "T" and pane["queries"][0]["datasource"]["uid"] == "L"
    with pytest.raises(g.Failure):
        plan.transform({"datasource": "missing"})
    assert g.Plan(root, "dev", None).ids == plan.ids
    assert g.Plan(root, "prod", None).ids != plan.ids
    assert g.identity("A.B", "dev", "x"*80) != g.identity("A-B", "dev", "x"*80)
    assert len(g.identity("app", "x"*80)) <= 40
    with pytest.raises(g.Failure):
        g.Plan(root, "prod", {"isolated": "Example - dev"})


class Fake:
    host = "test.grafana.net"

    def __init__(self, plan):
        self.resources = {"/api/datasources/uid/" + uid: {"uid": uid, "type": plan.types[key]}
                          for key, uid in plan.sources.items()}
        self.writes = []
        self.fail = None

    def request(self, path, method="GET", body=None, **kwargs):
        if method == "GET":
            return deepcopy(self.resources.get(path))
        self.before_write()
        name = body["metadata"]["name"]
        if self.fail == name:
            raise g.Failure("HTTP 403")
        if method == "POST":
            path += "/" + name
            assert path not in self.resources
        else:
            assert body["metadata"]["resourceVersion"] == "7"
        self.writes.append((method, name))
        saved = deepcopy(body)
        saved["metadata"]["resourceVersion"] = "7"
        saved["spec"].update(id=55, version=3, uid=name)
        self.resources[path] = saved
        return saved


def test_recovery_and_ownership(plan):
    api = Fake(plan)
    api.fail = plan.ids["two"]
    report = ["", ""]

    def run():
        g.sync(plan, api, "stacks-12", lambda: None, report)

    with pytest.raises(g.Failure):
        run()
    assert "created 1" in report[1] and "failed 1" in report[1]
    api.fail = None
    run()
    run()
    assert "unchanged 2" in report[1] and len(api.writes) == 3
    plan.boards["one"]["panels"].append({"type": "stat", "expr": "changed"})
    run()
    assert api.writes[-1] == ("PUT", plan.ids["one"])
    del plan.boards["two"]
    run()
    assert len(api.writes) == 4
    saved = next(v for k, v in api.resources.items() if k.endswith(plan.ids["one"]))
    saved["spec"]["tags"] = []
    with pytest.raises(g.Failure, match="unmanaged"):
        run()


@pytest.mark.parametrize("status,attempts", [(301,1),(401,1),(403,1),(404,1),(409,1),(422,1),(429,3),(503,3),(500,3)])
def test_http(monkeypatch, status, attempts):
    connection = Mock()
    response = connection.getresponse.return_value
    response.status = status
    response.getheader.return_value = "2"
    monkeypatch.setattr(g.http.client, "HTTPSConnection", Mock(return_value=connection))
    monkeypatch.setattr(g.time, "sleep", Mock())
    with pytest.raises(g.Failure) as error:
        g.Client("example", "sentinel").request("/path")
    assert "sentinel" not in str(error.value)
    assert connection.request.call_count == attempts
    assert g.time.sleep.call_count == attempts - 1


def test_invalid_responses(monkeypatch):
    conn = Mock()
    monkeypatch.setattr(g.http.client, "HTTPSConnection", Mock(return_value=conn))
    monkeypatch.setattr(g.time, "sleep", Mock())
    client = g.Client("example", "test")
    conn.getresponse.side_effect = TimeoutError
    with pytest.raises(g.Failure):
        client.request("/")
    assert conn.request.call_count == 3
    conn.getresponse.side_effect = None
    conn.getresponse.return_value.status = 200
    conn.getresponse.return_value.read.return_value = b"private body"
    with pytest.raises(g.Failure, match="invalid JSON"):
        client.request("/")


def test_active(monkeypatch):
    monkeypatch.setenv("GITHUB_REPOSITORY", "org/repo")
    monkeypatch.setenv("GITHUB_EVENT_NAME", "push")
    monkeypatch.setenv("GITHUB_SHA", "a"*40)

    def active(env, sha, event="push"):
        api = Mock()
        api.request.side_effect = [
            [{"id": 1, "ref": "main", "sha": sha, "environment": env}],
            [{"state": "success", "log_url": "https://github.com/org/repo/actions/runs/2/job/3"}],
            {"event": event, "head_branch": "main", "path": ".github/workflows/ci.yml", "head_sha": sha},
            {"run_id": 2, "head_sha": sha, "conclusion": "success", "name": f"Deploy example to {env}"}]
        result = g.active(api, env, "example", "ci.yml")
        assert f"environment={env}&" in api.request.call_args_list[0].args[0]
        return result

    for _ in range(2):
        assert active("dev", "a"*40) == "a"*40
    with pytest.raises(g.Failure, match="stale"):
        active("prod", "b"*40)
    monkeypatch.setenv("GITHUB_EVENT_NAME", "workflow_dispatch")
    assert active("prod", "b"*40) == "b"*40
    with pytest.raises(g.Failure):
        active("prod", "b"*40, "pull_request")


@pytest.mark.parametrize("event", ["pull_request", "pull_request_target"])
def test_pr(monkeypatch, event):
    monkeypatch.setenv("GITHUB_EVENT_NAME", event)
    monkeypatch.setattr(g.sys, "argv", ["helper", "sync"])
    monkeypatch.setattr(g, "Client", Mock())
    with pytest.raises(g.Failure, match="untrusted"):
        g.main([])
    g.Client.assert_not_called()


def test_example(monkeypatch):
    monkeypatch.setenv("CONFIG", "config.json")
    example = Path(__file__).resolve().parents[1] / "examples" / "grafana"
    assert list(g.Plan(example, "validation", None).boards) == ["service-logs"]


def test_release_changes_during_retry(monkeypatch):
    conn = Mock()
    monkeypatch.setattr(g.http.client, "HTTPSConnection", Mock(return_value=conn))
    monkeypatch.setattr(g.time, "sleep", Mock())
    conn.getresponse.side_effect = TimeoutError
    client = g.Client("example", "test")
    client.before_write = Mock(side_effect=[None, g.Failure("stale deployment")])
    with pytest.raises(g.DeploymentChanged):
        client.request("/", "POST", {"test": True})
    assert conn.request.call_count == 1


def test_preflight_wrong_type(plan):
    api = Fake(plan)
    api.resources["/api/datasources/uid/L"]["type"] = "other"
    with pytest.raises(g.Failure, match="wrong data source"):
        g.sync(plan, api, "stacks-12", lambda: None, ["", ""])
    assert not api.writes
