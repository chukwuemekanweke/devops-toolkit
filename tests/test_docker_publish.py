from __future__ import annotations

import json
import re
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from docker_publish import (
    aggregate_release, build_args_list, check_package_credentials, create_component_result, normalize_deployment_tag,
    parse_package_auth_components, parse_platforms, release_summary, validate_and_normalize_config, validate_credential_pair,
    validate_prepare_inputs,
)
from helpers.support import ROOT, SCRIPTS, contains, helper_environment, symlink_or_skip, write_file
from toolkit_common import stable_json
from validation.json_schema_validator import JsonSchemaValidator

DIGEST = f"sha256:{'a' * 64}"
API = {"component": "api", "image": "docker.io/example/api", "dockerfile": "apps/api/Dockerfile"}


@pytest.fixture
def workspace(tmp_path: Path) -> Path:
    write_file(tmp_path, "workspace/apps/api/Dockerfile", "FROM scratch\n")
    return tmp_path / "workspace"


def config(*images: dict[str, Any]) -> str:
    return json.dumps({"schemaVersion": 1, "images": list(images)})


def normalize(text: str, root: Path, **overrides: Any) -> dict[str, Any]:
    options = {"registry": "docker.io", "platforms": "linux/amd64", "package_auth_components": "", **overrides}
    return validate_and_normalize_config(text, workspace=str(root), **options)


# --- configuration ---


def test_normalizes_a_single_image_and_default_context(workspace: Path) -> None:
    for image in (API, {**API, "context": None}):
        assert contains(normalize(config(image), workspace)["images"][0], {"component": "api", "context": ".", "packageAuth": False})


def test_normalizes_multiple_images_deterministically(workspace: Path) -> None:
    write_file(workspace, "apps/worker/Dockerfile", "FROM scratch\n")
    text = config(
        {**API, "buildArgs": {"ZED": "z", "MODE": "release"}},
        {"component": "worker", "image": "docker.io/example/worker", "dockerfile": "apps/worker/Dockerfile"},
    )
    value = normalize(text, workspace)
    assert len(value["images"]) == 2
    assert value["images"][0]["buildArgsText"] == "MODE=release\nZED=z"
    assert stable_json(value) == stable_json(normalize(text, workspace))


@pytest.mark.parametrize("text", [
    pytest.param("{", id="malformed JSON"),
    pytest.param('{"schemaVersion":1,"schemaVersion":1,"images":[]}', id="duplicate property"),
    pytest.param('{"schemaVersion":2,"images":[]}', id="unsupported schema"),
    pytest.param(config(), id="empty images"),
    pytest.param(json.dumps({"schemaVersion": 1, "images": [API], "extra": True}), id="unknown property"),
    pytest.param(json.dumps({"schemaVersion": True, "images": [API]}), id="boolean schema version"),
    pytest.param(config(API, {**API, "image": "docker.io/example/api2"}), id="duplicate components"),
    pytest.param(config({**API, "image": "docker.io/example/api:latest"}), id="tagged repository"),
    pytest.param(config({**API, "image": f"docker.io/example/api@{DIGEST}"}), id="digest repository"),
    pytest.param(config({**API, "target": "build"}), id="unknown image field"),
    pytest.param(config({**API, "buildArgs": {"API_TOKEN": "x"}}), id="secret build argument key"),
    pytest.param(config({**API, "buildArgs": {"URL": "https://user:pass@example.com"}}), id="credential URL"),
    pytest.param(config({**API, "dockerfile": "../Dockerfile"}), id="Dockerfile traversal"),
    pytest.param(config({**API, "dockerfile": "/tmp/Dockerfile"}), id="absolute Dockerfile"),
    pytest.param(config({**API, "dockerfile": "missing/Dockerfile"}), id="missing Dockerfile"),
])
def test_rejects_invalid_configuration(workspace: Path, text: str) -> None:
    with pytest.raises(ValueError):
        normalize(text, workspace)


def test_rejects_a_symlink_escape(workspace: Path, tmp_path: Path) -> None:
    outside = write_file(tmp_path, "outside/Dockerfile", "FROM scratch\n").parent
    symlink_or_skip(outside, workspace / "escape")
    with pytest.raises(ValueError, match="escapes"):
        normalize(config({**API, "dockerfile": "escape/Dockerfile"}), workspace)


def test_rejects_unsupported_registry_and_platform_values(workspace: Path) -> None:
    with pytest.raises(ValueError, match="registry"):
        normalize(config(API), workspace, registry="ghcr.io")
    with pytest.raises(ValueError):
        parse_platforms("linux/386")


# --- package authentication and identity ---


def test_accepts_unique_known_selections_and_a_complete_pair() -> None:
    assert parse_package_auth_components("api\nworker", ["api", "worker"]) == ["api", "worker"]
    validate_credential_pair(True, "user", "token")


def test_rejects_unknown_duplicate_and_incomplete_selections() -> None:
    with pytest.raises(ValueError, match="unknown"):
        parse_package_auth_components("unknown", ["api"])
    with pytest.raises(ValueError, match="duplicate"):
        parse_package_auth_components("api\napi", ["api"])
    with pytest.raises(ValueError):
        validate_credential_pair(True, "user", "")
    with pytest.raises(ValueError):
        validate_credential_pair(False, "", "token")


def test_creates_deterministic_release_tags_and_build_arguments() -> None:
    assert normalize_deployment_tag("ABC_123") == "release-abc_123"
    assert build_args_list({"Z": "2", "A": "1"}) == "A=1\nZ=2"
    assert len(normalize_deployment_tag("a" * 128)) == 128
    with pytest.raises(ValueError):
        normalize_deployment_tag("bad value")


# --- secret-free preparation ---

# Mirrors the backend template whose run 45027735800 lost its matrix: the package username
# also appears in the source repository, the Docker Hub namespace, and every image name.
OVERLAPPING = "chukwuemekanweke"
COMPONENTS = ("webapi", "consumer", "jobs", "migrator")
ENVIRONMENT = {
    "DEPLOYMENT_ID": "1" * 40,
    "IMAGE_CONFIG_PATH": ".github/docker-images.json",
    "PACKAGE_AUTH_COMPONENTS": "webapi\nconsumer\njobs\nmigrator\n",
    "SOURCE_REPOSITORY": "",
    "SOURCE_COMMIT": "",
    "BUILD_REFERENCE": "",
    "REGISTRY": "docker.io",
    "PLATFORMS": "linux/amd64",
    "ARTIFACT_RETENTION_DAYS": "30",
    "CALLER_REPOSITORY": f"{OVERLAPPING}/dotnet-core-project-template",
    "CALLER_SHA": "a" * 40,
    "DEFAULT_BUILD_REFERENCE": f"https://github.com/{OVERLAPPING}/dotnet-core-project-template/actions/runs/45027735800",
}


@pytest.fixture
def backend(tmp_path: Path) -> Path:
    root = tmp_path / "backend"
    for component in COMPONENTS:
        write_file(root, f"src/{component}/Dockerfile", "FROM scratch\n")
    write_file(root, ".github/docker-images.json", config(*(
        {
            "component": component, "image": f"docker.io/{OVERLAPPING}/backendprojecttemplate-{component}",
            "dockerfile": f"src/{component}/Dockerfile",
        }
        for component in COMPONENTS
    )))
    return root


def test_prepares_package_auth_components_without_any_package_credentials(workspace: Path) -> None:
    value = normalize(config(API), workspace, package_auth_components="api")
    assert contains(value["images"][0], {"component": "api", "packageAuth": True})


def test_builds_the_full_matrix_from_metadata_that_overlaps_the_package_username(backend: Path) -> None:
    prepared = validate_prepare_inputs(ENVIRONMENT, str(backend))
    assert prepared.source_repository == f"{OVERLAPPING}/dotnet-core-project-template"
    assert prepared.build_reference == ENVIRONMENT["DEFAULT_BUILD_REFERENCE"]
    assert prepared.tag == f"release-{'1' * 40}"
    assert prepared.matrix["include"] == [
        {
            "component": component,
            "image": f"docker.io/{OVERLAPPING}/backendprojecttemplate-{component}",
            "dockerfile": f"src/{component}/Dockerfile",
            "context": ".",
            "buildArgsText": "",
            "packageAuth": True,
        }
        for component in COMPONENTS
    ]


def test_ignores_package_credentials_during_preparation(backend: Path) -> None:
    without = validate_prepare_inputs(ENVIRONMENT, str(backend))
    half_pair = validate_prepare_inputs({**ENVIRONMENT, "PACKAGE_USERNAME": OVERLAPPING}, str(backend))
    assert stable_json(half_pair.matrix) == stable_json(without.matrix)


def test_marks_only_selected_components_for_package_authentication(backend: Path) -> None:
    prepared = validate_prepare_inputs({**ENVIRONMENT, "PACKAGE_AUTH_COMPONENTS": "webapi\nmigrator"}, str(backend))
    assert [(item["component"], item["packageAuth"]) for item in prepared.matrix["include"]] == [
        ("webapi", True), ("consumer", False), ("jobs", False), ("migrator", True),
    ]


def run_helper(*arguments: str, **environment: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-I", str(SCRIPTS / "docker_publish.py"), *arguments], capture_output=True, encoding="utf-8",
        env=helper_environment(**environment), check=False, timeout=60,
    )


def test_keeps_the_prepare_cli_free_of_credentials_and_writes_the_expected_outputs(backend: Path) -> None:
    output_file = write_file(backend, "github-output")
    result = run_helper(
        "prepare", **ENVIRONMENT, GITHUB_WORKSPACE=str(backend), GITHUB_OUTPUT=str(output_file), PREPARED_DIRECTORY=str(backend / "prepared"),
    )
    assert result.stderr == ""
    assert result.returncode == 0
    outputs = dict(line.split("=", 1) for line in output_file.read_text("utf-8").splitlines())
    assert list(outputs) == [
        "matrix", "deployment-id", "tag", "source-repository", "source-commit", "build-reference", "retention-days",
    ]
    assert len(json.loads(outputs["matrix"])["include"]) == 4
    assert outputs["source-repository"] == f"{OVERLAPPING}/dotnet-core-project-template"


@pytest.mark.parametrize(("override", "message"), [
    ({"image": "docker.io/Invalid/Name"}, "image"), ({"dockerfile": "../Dockerfile"}, "dockerfile"), ({"context": "missing"}, "context"),
])
def test_still_rejects_invalid_images_without_credentials(backend: Path, override: dict[str, str], message: str) -> None:
    image = {"component": "webapi", "image": "docker.io/example/api", "dockerfile": "src/webapi/Dockerfile", **override}
    write_file(backend, ".github/docker-images.json", config(image))
    with pytest.raises(ValueError, match=message):
        validate_prepare_inputs({**ENVIRONMENT, "PACKAGE_AUTH_COMPONENTS": ""}, str(backend))


@pytest.mark.parametrize(("override", "message"), [
    ({"PACKAGE_AUTH_COMPONENTS": "web"}, "unknown component"), ({"DEPLOYMENT_ID": "bad id"}, "deployment-id"),
    ({"DEPLOYMENT_ID": "release-1\n"}, "deployment-id"), ({"REGISTRY": "ghcr.io"}, "registry"),
])
def test_still_rejects_invalid_inputs_without_credentials(backend: Path, override: dict[str, str], message: str) -> None:
    with pytest.raises(ValueError, match=message):
        validate_prepare_inputs({**ENVIRONMENT, **override}, str(backend))


# --- per-component package credential check ---

USERNAME = {"PACKAGE_USERNAME": "package-user"}
TOKEN = {"PACKAGE_TOKEN": "package-token-value"}


@pytest.mark.parametrize(("required", "credentials", "message"), [
    ("true", {**USERNAME, **TOKEN}, None),
    ("true", USERNAME, "complete pair"),
    ("true", TOKEN, "complete pair"),
    ("true", {}, "package-auth-components requires GitHub Packages credentials"),
    ("true", {"PACKAGE_USERNAME": "", "PACKAGE_TOKEN": ""}, "requires GitHub Packages credentials"),  # unset GitHub secrets
    ("false", {**USERNAME, **TOKEN}, None),
    ("false", USERNAME, "complete pair"),
    ("false", TOKEN, "complete pair"),
    ("false", {}, None),
    # Any non-empty string counts as present, including whitespace.
    ("true", {"PACKAGE_USERNAME": " ", "PACKAGE_TOKEN": " "}, None),
    ("false", {"PACKAGE_USERNAME": " "}, "complete pair"),
])
def test_checks_package_credentials(required: str, credentials: dict[str, str], message: str | None) -> None:
    environment = {"PACKAGE_AUTH_REQUIRED": required, **credentials}
    if message is None:
        check_package_credentials(environment)
    else:
        with pytest.raises(ValueError, match=message):
            check_package_credentials(environment)


@pytest.mark.parametrize("flag", [None, "", "TRUE", "False", "1", "0", "yes", " true", "null"])
def test_rejects_a_non_boolean_requirement_flag(flag: str | None) -> None:
    environment = {**USERNAME, **TOKEN, **({} if flag is None else {"PACKAGE_AUTH_REQUIRED": flag})}
    with pytest.raises(ValueError, match="PACKAGE_AUTH_REQUIRED must be 'true' or 'false'"):
        check_package_credentials(environment)


@pytest.mark.parametrize(("required", "credentials"), [
    ("true", {"PACKAGE_USERNAME": "overlapping-user-value"}), ("false", {"PACKAGE_TOKEN": "synthetic-token-value-123"}),
])
def test_fails_through_the_cli_without_printing_credential_values(required: str, credentials: dict[str, str]) -> None:
    result = run_helper("check-credentials", PACKAGE_AUTH_REQUIRED=required, **credentials)
    assert result.returncode == 1
    assert "docker-publish: GitHub Packages credentials must be supplied as a complete pair" in result.stderr
    assert not any(value in result.stdout + result.stderr for value in credentials.values())


def test_succeeds_silently_through_the_cli_with_a_complete_pair() -> None:
    result = run_helper("check-credentials", PACKAGE_AUTH_REQUIRED="true", **USERNAME, **TOKEN)
    assert (result.returncode, result.stdout, result.stderr) == (0, "", "")


# --- release aggregation ---

NORMALIZED = {
    "schemaVersion": 1, "registry": "docker.io", "platforms": ["linux/amd64"], "images": [{"component": "api", "image": "docker.io/example/api"}],
}


def component_result(component: str = "api", image: str = "docker.io/example/api", digest: str = DIGEST) -> dict[str, Any]:
    return create_component_result(
        component=component, image=image, digest=digest, tag="release-test", platforms="linux/amd64", scan_enabled=True, sbom_enabled=True,
        provenance_enabled=True,
    )


RESULT = component_result()


def aggregate(**overrides: Any) -> Any:
    return aggregate_release(**{
        "normalized": NORMALIZED, "results": [RESULT], "deployment_id": "release-1", "source_repository": "example/app",
        "source_commit": "1" * 40, "build_reference": "https://github.com/example/app/actions/runs/1", "created_at": "2026-11-21T12:00:00Z",
        "scan_images": True, **overrides,
    })


def test_creates_a_deterministic_manifest_and_published_image_mapping(tmp_path: Path) -> None:
    release = aggregate()
    assert contains(release.manifest, {"schema_version": "1.0", "deployment_id": "release-1", "created_at": "2026-11-21T12:00:00.000Z"})
    assert json.loads(release.published_images) == {"api": f"docker.io/example/api@{DIGEST}"}
    assert release.manifest_json == aggregate().manifest_json
    path = write_file(tmp_path, "deployment-manifest.json", release.manifest_json)
    JsonSchemaValidator().validate_document(str(path), str(ROOT / "docs" / "schemas" / "deployment-manifest.schema.json"))


@pytest.mark.parametrize("results", [
    pytest.param([], id="missing result"),
    pytest.param([RESULT, RESULT], id="duplicate result"),
    pytest.param([component_result("other", "docker.io/example/other")], id="unexpected result"),
    pytest.param([component_result(image="docker.io/example/wrong")], id="wrong image"),
    pytest.param(
        [{**RESULT, "digest": "sha256:bad", "immutableReference": "docker.io/example/api@sha256:bad"}], id="invalid digest",
    ),
    pytest.param([{**RESULT, "scan": "failed"}], id="failed scan"),
])
def test_rejects_incomplete_or_inconsistent_results(results: list[Any]) -> None:
    with pytest.raises(ValueError):
        aggregate(results=results)


def test_summarizes_the_release_with_one_immutable_reference_per_component() -> None:
    summary = release_summary(aggregate().manifest)
    assert "### Release release-1" in summary
    assert f"Source `example/app@{'1' * 40}`" in summary
    assert f"| api | `docker.io/example/api@{DIGEST}` |" in summary


def test_permits_explicit_scan_disablement() -> None:
    aggregate(results=[{**RESULT, "scan": "disabled"}], scan_images=False)


def test_requires_enabled_sbom_and_provenance_evidence() -> None:
    with pytest.raises(ValueError, match="SBOM"):
        aggregate(results=[{**RESULT, "sbom": "disabled"}], generate_sbom=True)
    with pytest.raises(ValueError, match="provenance"):
        aggregate(results=[{**RESULT, "provenance": "disabled"}], generate_provenance=True)


def topology(*components: str) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    images = [{"component": component, "image": f"docker.io/example/{component}"} for component in components]
    results = [component_result(**image, digest=f"sha256:{index:064x}") for index, image in enumerate(images)]
    return {**NORMALIZED, "images": images}, results


@pytest.mark.parametrize("count", [4, 3])
def test_aggregates_a_complete_topology(count: int) -> None:
    normalized, results = topology(*(f"app-{index}" for index in range(count)))
    release = aggregate(normalized=normalized, results=results, generate_sbom=True, generate_provenance=True)
    assert len(release.manifest["components"]) == count


def test_refuses_a_release_manifest_when_one_component_of_four_failed() -> None:
    normalized, results = topology(*COMPONENTS)
    with pytest.raises(ValueError, match=re.escape("missing component result 'migrator'")):
        aggregate(normalized=normalized, results=results[:3])


def test_rejects_invalid_digest_creation() -> None:
    with pytest.raises(ValueError):
        component_result(digest="bad")
