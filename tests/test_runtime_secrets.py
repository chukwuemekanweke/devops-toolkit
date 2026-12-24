from __future__ import annotations

import itertools
import json
import os
import stat
import subprocess
import sys
from collections.abc import Iterator
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pytest

from helpers.support import SCRIPTS, helper_environment, write_file
from runtime_secrets.config import SecretRule, validate_instance, validate_manifest, validate_payload
from runtime_secrets.errors import ExitCode, RuntimeSecretsError
from runtime_secrets.provider import ProviderProcessError, classify_provider_failure, retrieve_doppler, run_download
from runtime_secrets.store import GenerationStore
from runtime_secrets.strict_json import parse_strict_json

linux_only = pytest.mark.skipif(sys.platform == "win32", reason="generation permissions and pointers need a POSIX host")
SCOPE = {"DOPPLER_PROJECT": "example", "DOPPLER_CONFIG": "prd_webapi"}


def instance_document(root: str, **overrides: Any) -> dict[str, Any]:
    return {
        "version": 1,
        "application": "example",
        "environment": "prd",
        "service": "webapi",
        "expectedDopplerProject": "example",
        "expectedDopplerConfig": "prd_webapi",
        "outputDirectory": os.path.join(root, "example", "prd", "webapi"),
        "serviceGroupId": max(os.getgid() if hasattr(os, "getgid") else 1, 1),
        "keyManifestPath": os.path.join(root, "keys.json"),
        "providerRetries": 0,
        **overrides,
    }


def instance(root: str | Path, **overrides: Any) -> Any:
    absolute = os.path.abspath(root)
    return validate_instance(instance_document(absolute, **overrides), generation_root=absolute, manifest_root=absolute)


@pytest.fixture
def rules() -> list[SecretRule]:
    return validate_manifest({
        "version": 1,
        "secrets": [
            {"name": "DATABASE__PASSWORD", "required": True, "allowEmpty": False, "maxBytes": 32},
            {"name": "OPTIONAL__TOKEN", "required": False, "allowEmpty": True, "maxBytes": 32},
        ],
    })


# --- contracts ---


def test_accepts_a_scoped_string_payload_and_removes_metadata(tmp_path: Path, rules: list[SecretRule]) -> None:
    payload = {**SCOPE, "DOPPLER_ENVIRONMENT": "prd", "DATABASE__PASSWORD": "synthetic"}
    assert validate_payload(payload, instance(tmp_path), rules) == {"DATABASE__PASSWORD": "synthetic"}


@pytest.mark.parametrize(("payload", "message"), [
    pytest.param(SCOPE, "missing", id="missing required"),
    pytest.param({**SCOPE, "DATABASE__PASSWORD": "x", "EXTRA": "x"}, "unapproved", id="unknown key"),
    pytest.param({**SCOPE, "DATABASE__PASSWORD": ""}, "empty", id="empty rejected"),
    pytest.param({**SCOPE, "DATABASE__PASSWORD": "x" * 33}, "byte limit", id="oversized"),
    pytest.param({**SCOPE, "DOPPLER_PROJECT": "other", "DATABASE__PASSWORD": "x"}, "project", id="wrong project"),
    pytest.param({**SCOPE, "DOPPLER_CONFIG": "prd_jobs", "DATABASE__PASSWORD": "x"}, "config", id="wrong config"),
    pytest.param({**SCOPE, "DATABASE__PASSWORD": 2}, "not a string", id="non-string"),
    pytest.param({**SCOPE, "DOPPLER_TOKEN": "x", "DATABASE__PASSWORD": "x"}, "reserved", id="reserved metadata"),
])
def test_rejects_unapproved_payloads(tmp_path: Path, rules: list[SecretRule], payload: dict[str, Any], message: str) -> None:
    with pytest.raises(RuntimeSecretsError, match=message):
        validate_payload(payload, instance(tmp_path), rules)


@pytest.mark.parametrize(("text", "message"), [
    ('{"A":"sentinel","A":"other-sentinel"}', "duplicate key 'A'"),
    ('{"A":"sentinel"', "valid JSON"),
    ('{"A":sentinel}', "valid JSON"),
    ('\ufeff{"A":"sentinel"}', "valid JSON"),
    ('\u00a0{"A":"sentinel"}', "valid JSON"),
])
def test_rejects_malformed_and_duplicate_json_without_retaining_values(text: str, message: str) -> None:
    with pytest.raises(RuntimeSecretsError, match=message) as caught:
        parse_strict_json(text, "payload")
    assert "sentinel" not in str(caught.value)
    # json.JSONDecodeError carries the whole document; it must not travel with the error.
    assert caught.value.__context__ is None
    assert caught.value.__cause__ is None


@pytest.mark.parametrize(("secrets", "message"), [
    ([{"name": "../TOKEN", "required": True, "allowEmpty": False}], "safe"),
    ([{"name": "TOKEN\n", "required": True, "allowEmpty": False}], "safe"),
    ([{"name": "TOKEN", "required": True, "allowEmpty": False}, {"name": "TOKEN", "required": False, "allowEmpty": True}], "duplicate"),
])
def test_rejects_unsafe_and_duplicate_manifest_keys(secrets: list[Any], message: str) -> None:
    with pytest.raises(RuntimeSecretsError, match=message):
        validate_manifest({"version": 1, "secrets": secrets})


def test_rejects_traversal_unknown_fields_and_boolean_numbers(tmp_path: Path) -> None:
    escaping = os.path.join(os.path.abspath(tmp_path), "example", "prd", "..", "jobs")
    for overrides, message in (
        ({"outputDirectory": escaping}, "outputDirectory"), ({"surprise": True}, "unknown"), ({"version": True}, "version"),
        ({"serviceGroupId": True}, "serviceGroupId"), ({"application": "example\n"}, "application"),
        ({"dopplerExecutable": "/tmp/doppler"}, "pinned"),
    ):
        with pytest.raises(RuntimeSecretsError, match=message):
            instance(tmp_path, **overrides)


# --- generation lifecycle ---


@pytest.fixture
def root(tmp_path: Path) -> Iterator[Path]:
    (tmp_path / "example" / "prd").mkdir(parents=True, mode=0o755)
    yield tmp_path
    output = tmp_path / "example" / "prd" / "webapi"
    if output.is_dir():
        for entry in output.iterdir():  # published generations are read-only
            if entry.is_dir() and not entry.is_symlink():
                entry.chmod(0o700)


def store_for(root: Path, **options: Any) -> GenerationStore:
    # Lifecycle tests exercise an unprivileged fixture below /tmp. Production callers
    # retain the default root-owned ancestor validation.
    counter = itertools.count(1)
    return GenerationStore(instance(root), **{
        "now": lambda: datetime(2026, 11, 21, 12, tzinfo=timezone.utc), "random": lambda: f"{next(counter):08x}",
        "validate_ancestors": lambda path: None, **options,
    })


@linux_only
def test_renders_exact_bytes_atomically_activates_restores_discards_and_prunes(root: Path) -> None:
    store = store_for(root)
    output = Path(store.output)
    first = store.render({"DATABASE__PASSWORD": "first"})["generation"]
    secret = output / first / "DATABASE__PASSWORD"
    assert secret.read_bytes() == b"first"
    assert stat.S_IMODE(secret.stat().st_mode) == 0o440
    assert stat.S_IMODE((output / first).stat().st_mode) == 0o550
    store.activate()
    second = store.render({"DATABASE__PASSWORD": "second\r\ninside"})["generation"]
    store.activate()
    assert os.readlink(output / "current") == second
    assert (output / "current" / "DATABASE__PASSWORD").read_bytes() == b"second\r\ninside"
    store.restore()
    assert os.readlink(output / "current") == first
    third = store.render({"DATABASE__PASSWORD": "third"})["generation"]
    store.discard()
    assert (output / third).is_dir()
    store.render({"DATABASE__PASSWORD": "fourth"})
    store.activate()
    assert store.prune([second])["removed"] == [second]
    assert store.prune([third])["removed"] == [third]


@linux_only
def test_leaves_current_unchanged_and_removes_an_interrupted_generation(root: Path) -> None:
    current = store_for(root).render({"DATABASE__PASSWORD": "stable"})["generation"]
    store_for(root).activate()

    def interrupt(generation: str, path: str) -> None:
        raise RuntimeError("simulated interruption")

    interrupted = store_for(root, before_publish=interrupt, random=lambda: "ffffffff")
    with pytest.raises(RuntimeError, match="interruption"):
        interrupted.render({"DATABASE__PASSWORD": "never-published"})
    status = interrupted.status()
    assert (status["current"], status["generations"]) == (current, [current])


@linux_only
def test_serializes_operations_and_rejects_unsafe_pointers_and_retained_pruning(root: Path) -> None:
    store = store_for(root)
    conflicts: list[str] = []

    def contend(generation: str, path: str) -> None:
        with pytest.raises(RuntimeSecretsError) as caught:
            store.activate()
        conflicts.append(str(caught.value))

    generation = store_for(root, before_publish=contend).render({"DATABASE__PASSWORD": "x"})["generation"]
    assert conflicts == ["Another runtime-secrets operation is active"]
    with pytest.raises(RuntimeSecretsError, match="retained"):
        store.prune([generation])
    pending = Path(store.output, "pending")
    pending.unlink()
    pending.symlink_to("../../unsafe")
    with pytest.raises(RuntimeSecretsError, match="Invalid generation"):
        store.status()


@linux_only
def test_recovers_a_lock_left_by_a_terminated_operation(root: Path) -> None:
    store = store_for(root)
    store.status()
    lock = Path(store.output, ".operation-lock")
    lock.mkdir(mode=0o700)
    (lock / "owner").write_text("2147483647\n")
    assert store.render({"DATABASE__PASSWORD": "x"})["pointer"] == "pending"
    assert not lock.exists()


@linux_only
def test_rejects_incorrect_existing_directory_permissions(root: Path) -> None:
    store = store_for(root)
    Path(store.output).mkdir()
    Path(store.output).chmod(0o755)
    with pytest.raises(RuntimeSecretsError, match="unsafe permissions"):
        store.status()


@linux_only
def test_keeps_root_owned_ancestor_validation_enabled_by_default(root: Path) -> None:
    # Unprivileged runs create a fixture the caller owns. A root run (for example in a
    # container) would create root-owned ancestors, so hand one to an unprivileged uid
    # to keep exercising the rejection rather than passing vacuously.
    if os.getuid() == 0:
        os.chown(root / "example" / "prd", 65534, 65534)
    with pytest.raises(RuntimeSecretsError, match="root-owned"):
        GenerationStore(instance(root)).status()


root_only = pytest.mark.skipif(not hasattr(os, "getuid") or os.getuid() != 0, reason="needs root; run by the container harness")


@pytest.fixture
def trusted_root() -> Iterator[Path]:
    """A generation root whose every ancestor is root-owned and not world-writable, unlike /tmp."""
    import shutil
    import tempfile

    path = Path(tempfile.mkdtemp(prefix="runtime-secrets-", dir="/var/lib"))
    path.chmod(0o755)
    (path / "example" / "prd").mkdir(parents=True, mode=0o755)
    yield path
    shutil.rmtree(path)


@root_only
def test_rejects_incorrect_ownership(trusted_root: Path) -> None:
    configured = instance(trusted_root)
    output = Path(configured["outputDirectory"])
    output.mkdir(mode=0o700)
    os.chown(output, 0, configured["serviceGroupId"] + 1)
    with pytest.raises(RuntimeSecretsError, match="incorrect ownership"):
        GenerationStore(configured).status()


@root_only
def test_rejects_symlinked_output_parents(trusted_root: Path) -> None:
    parent, target = trusted_root / "example" / "prd", trusted_root / "target"
    parent.rmdir()
    target.mkdir(mode=0o755)
    parent.symlink_to(target)
    with pytest.raises(RuntimeSecretsError, match="parent is unsafe"):
        GenerationStore(instance(trusted_root)).status()


# --- provider ---


@pytest.mark.parametrize(("text", "expected"), [
    pytest.param("403 revoked token", (True, False), id="invalid or revoked token"),
    pytest.param("503 connection unavailable", (False, True), id="provider outage"),
    pytest.param("429 rate limit", (False, True), id="rate limiting"),
    pytest.param("request timed out", (False, True), id="timeout"),
    pytest.param("bad request", (False, False), id="other failure"),
])
def test_classifies_provider_failures(text: str, expected: tuple[bool, bool]) -> None:
    assert classify_provider_failure(text) == expected


def test_fails_closed_when_the_service_token_credential_is_missing(tmp_path: Path) -> None:
    for credential in (None, str(tmp_path / "missing")):
        with pytest.raises(RuntimeSecretsError) as caught:
            retrieve_doppler(instance(tmp_path), credential)
        assert (caught.value.category, caught.value.exit_code) == ("authentication", ExitCode.AUTH)


@pytest.mark.parametrize(("transient", "authentication", "category", "attempts"), [
    (True, False, "provider", 3), (False, True, "authentication", 1),
])
def test_bounds_transient_retries_and_never_retries_authentication_failure(
    tmp_path: Path, transient: bool, authentication: bool, category: str, attempts: int,
) -> None:
    credential = write_file(tmp_path, "credential", "synthetic-token\n")
    tokens: list[str] = []

    def download(configured: Any, token: str) -> str:
        tokens.append(token)
        raise ProviderProcessError("failure", transient=transient, authentication=authentication)

    with pytest.raises(RuntimeSecretsError) as caught:
        retrieve_doppler(instance(tmp_path, providerRetries=2), str(credential), download=download, sleep=lambda seconds: None)
    assert caught.value.category == category
    assert tokens == ["synthetic-token"] * attempts


@linux_only
def test_downloads_through_a_bounded_process_that_receives_the_token_only_in_its_environment(tmp_path: Path) -> None:
    executable = write_file(tmp_path, "doppler", '#!/bin/sh\n[ "$DOPPLER_TOKEN" = synthetic ] || exit 9\nprintf \'{"args":"%s"}\' "$*"\n')
    executable.chmod(0o755)
    configured = {**instance(tmp_path), "dopplerExecutable": str(executable), "providerTimeoutSeconds": 1}
    assert json.loads(run_download(configured, "synthetic")) == {"args": "secrets download --no-file --no-fallback --format json"}

    write_file(tmp_path, "doppler", "#!/bin/sh\nexec sleep 30\n")
    with pytest.raises(ProviderProcessError, match="timeout"):
        run_download(configured, "synthetic")

    write_file(tmp_path, "doppler", "#!/bin/sh\nexec yes\n")
    with pytest.raises(RuntimeSecretsError, match="exceeds configured limit"):
        run_download(configured, "synthetic")

    write_file(tmp_path, "doppler", "#!/bin/sh\necho 'invalid token sentinel' >&2\nexit 1\n")
    with pytest.raises(ProviderProcessError) as caught:
        run_download(configured, "synthetic")
    assert caught.value.authentication
    assert "sentinel" not in str(caught.value)


# --- command line ---


@pytest.mark.parametrize(("arguments", "code", "category"), [
    ([], ExitCode.USAGE, "usage"),
    (["destroy", "--instance", "/x"], ExitCode.USAGE, "usage"),
    (["status"], ExitCode.USAGE, "usage"),
    (["status", "--instance"], ExitCode.USAGE, "usage"),
    (["status", "--instance", "/x", "--eligible", "gen"], ExitCode.USAGE, "usage"),
    (["prune", "--instance", "/x"], ExitCode.USAGE, "usage"),
    (["render", "--instance", "/x"], ExitCode.AUTH, "authentication"),
    (["status", "--instance", "/missing/instance.json"], ExitCode.CONFIG, "configuration"),
])
def test_cli_reports_stable_exit_codes_and_categories(arguments: list[str], code: ExitCode, category: str) -> None:
    result = subprocess.run(
        [sys.executable, "-I", str(SCRIPTS / "runtime_secrets_cli.py"), *arguments], capture_output=True, encoding="utf-8",
        env=helper_environment(), check=False, timeout=60,
    )
    assert (result.returncode, result.stdout) == (code, "")
    report = json.loads(result.stderr)
    assert (report["ok"], report["category"]) == (False, category)
