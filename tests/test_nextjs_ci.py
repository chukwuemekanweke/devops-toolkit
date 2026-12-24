from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from helpers.support import contains, symlink_or_skip, write_file
from nextjs_ci import (
    CommandOutput, build_script_arguments, calculate_summary, copy_build_config, parse_workspace_filters, validate_artifact_paths,
    validate_inputs, validate_package_scripts, validate_selection,
)

MAPPING = '{"apps/app/.env.local":"apps/app/.env.example"}'


@pytest.fixture
def monorepo(tmp_path: Path) -> Path:
    root = tmp_path / "monorepo"
    scripts = {name: f"turbo {name}" for name in ("build", "lint", "test", "typecheck")}
    write_file(root, "package.json", json.dumps({"packageManager": "pnpm@11.20.0", "scripts": scripts}))
    write_file(root, "pnpm-lock.yaml", "lockfileVersion: '9.0'\n")
    write_file(root, ".node-version", "22.13.0\n")
    return root


# --- input and package validation ---


def test_accepts_defaults_a_version_file_filters_and_artifact_configuration(monorepo: Path) -> None:
    inputs = validate_inputs({
        "NODE_VERSION_FILE": ".node-version", "PNPM_VERSION": "11.20.0", "WORKSPACE_FILTERS": "@template/user-portal...\n@template/config",
        "UPLOAD_BUILD_ARTIFACTS": "true", "BUILD_ARTIFACT_PATHS": "apps/user-portal/.next", "ARTIFACT_RETENTION_DAYS": "30",
    }, str(monorepo))
    assert inputs.filters == ["@template/user-portal...", "@template/config"]
    assert (inputs.node_version_file, inputs.retention_days) == (".node-version", 30)


@pytest.mark.parametrize(("environment", "message"), [
    ({"PNPM_VERSION": "10.0.0"}, "does not match"),
    ({"ARTIFACT_RETENTION_DAYS": "91"}, "between 1 and 90"),
    ({"NODE_VERSION_FILE": "../version"}, "traversal"),
    ({"UPLOAD_BUILD_ARTIFACTS": "true"}, "required"),
])
def test_rejects_invalid_inputs(monorepo: Path, environment: dict[str, str], message: str) -> None:
    with pytest.raises(ValueError, match=message):
        validate_inputs(environment, str(monorepo))


def test_requires_every_enabled_root_script_to_be_non_empty(monorepo: Path) -> None:
    validate_package_scripts(str(monorepo), ["lint", "build"])
    with pytest.raises(ValueError, match="requires a non-empty"):
        validate_package_scripts(str(monorepo), ["missing"])


# --- workspace filtering ---


def test_supports_empty_single_and_multiple_discrete_selectors() -> None:
    assert parse_workspace_filters("") == []
    filters = ["@scope/app...", "./packages/*"]
    assert parse_workspace_filters("\n".join(filters)) == filters
    assert build_script_arguments("test", filters) == ["--filter", "@scope/app...", "--filter", "./packages/*", "run", "test"]


@pytest.mark.parametrize("selector", ["@scope/app; touch owned", "--config=/tmp/evil"])
def test_rejects_shell_fragments_and_option_injection(selector: str) -> None:
    with pytest.raises(ValueError, match="unsupported"):
        parse_workspace_filters(selector)


def test_fails_an_empty_selection_and_keeps_filters_as_separate_process_arguments(monorepo: Path) -> None:
    captured: list[list[str]] = []

    def select(output: str) -> Any:
        def run(command: str, arguments: list[str], cwd: str) -> CommandOutput:
            captured.append(arguments)
            return CommandOutput(0, output)

        return run

    with pytest.raises(ValueError, match="did not resolve"):
        validate_selection(str(monorepo), ["@scope/missing"], select("[]"))
    assert captured == [["--filter", "@scope/missing", "list", "--depth", "-1", "--json"]]
    assert len(validate_selection(str(monorepo), ["@scope/app..."], select('[{"name":"@scope/app"}]'))) == 1


# --- safe build configuration ---


def test_copies_an_existing_repository_contained_source_to_a_new_destination(monorepo: Path) -> None:
    source = write_file(monorepo, "apps/app/.env.example", "NEXT_PUBLIC_API_URL=https://example.invalid\n")
    assert copy_build_config(str(monorepo), MAPPING) == ["apps/app/.env.local"]
    assert (monorepo / "apps/app/.env.local").read_bytes() == source.read_bytes()


@pytest.mark.parametrize(("mapping", "message"), [
    ("{", "not valid JSON"), ('{"apps/app/.env.local":"missing"}', "does not exist"),
    ('{"../outside":"apps/app/.env.example"}', "traversal"), (MAPPING, "already exists"),
])
def test_rejects_unsafe_build_configuration(monorepo: Path, mapping: str, message: str) -> None:
    write_file(monorepo, "apps/app/.env.example", "safe=true\n")
    write_file(monorepo, "apps/app/.env.local", "existing=true\n")
    with pytest.raises(ValueError, match=message):
        copy_build_config(str(monorepo), mapping)


def test_rejects_a_source_symlink_that_escapes_the_repository(monorepo: Path, tmp_path: Path) -> None:
    symlink_or_skip(write_file(tmp_path, "outside/secret", "not safe"), monorepo / "apps" / "app" / ".env.example")
    with pytest.raises(ValueError, match="escapes"):
        copy_build_config(str(monorepo), MAPPING)


# --- artifacts and result calculation ---


def test_accepts_existing_artifact_output(monorepo: Path) -> None:
    write_file(monorepo, "apps/app/.next/build.txt", "ok")
    assert validate_artifact_paths(str(monorepo), "apps/app/.next") == ["apps/app/.next"]


@pytest.mark.parametrize(("path", "message"), [
    ("../outside", "traversal"), ("missing", "does not exist"), ("apps/*/.next", "glob"), ("apps/app/.env.local", "sensitive"),
    ("diagnostics", "sensitive"),
])
def test_rejects_unsafe_artifact_paths(monorepo: Path, path: str, message: str) -> None:
    write_file(monorepo, "diagnostics/npm-token.txt", "do not upload")
    with pytest.raises(ValueError, match=message):
        validate_artifact_paths(str(monorepo), path)


def summary(*, upload: bool, **outcomes: tuple[bool, str]) -> dict[str, Any]:
    disabled = {name: (False, "skipped") for name in ("lint", "typecheck", "test", "build")}
    return calculate_summary(
        artifact_name="nextjs-build-1-1", artifact_outcome="failure" if upload else "skipped", outcomes={**disabled, **outcomes},
        upload_artifacts=upload,
    )


def test_marks_disabled_checks_skipped() -> None:
    passed = (True, "success")
    result = summary(upload=False, build=passed, test=passed, typecheck=passed)
    assert contains(result, {"lint-result": "skipped", "verification-passed": True, "build-artifact": ""})


def test_requires_every_enabled_check_plus_artifact_upload() -> None:
    result = summary(upload=True, lint=(True, "failure"), build=(True, "skipped"))
    assert contains(result, {"lint-result": "failure", "build-result": "skipped", "verification-passed": False, "build-artifact": ""})
    assert summary(upload=True, lint=(True, "success"), build=(True, "success"))["verification-passed"] is False
