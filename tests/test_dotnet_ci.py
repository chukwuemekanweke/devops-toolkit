from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from dotnet_ci import TestRun as Run
from dotnet_ci import calculate_summary, discover_projects, execute_test_projects, inspect_coverage, stage_build_outputs, validate_inputs
from helpers.support import contains, write_file

Command = Callable[[str, list[str], str], int]


# --- input validation ---


def test_accepts_template_defaults_and_a_custom_solution_under_a_working_directory(tmp_path: Path) -> None:
    write_file(tmp_path, "backend/Custom Solution.slnx")
    inputs = validate_inputs({
        "SOLUTION_PATH": "Custom Solution.slnx", "WORKING_DIRECTORY": "backend", "BUILD_CONFIGURATION": "Release", "DOTNET_VERSION": "10.0.x",
        "FORMAT_DIAGNOSTICS": "IDE0005", "ARTIFACT_RETENTION_DAYS": "14",
    }, str(tmp_path))
    assert (inputs.configuration, inputs.solution_relative, inputs.working_directory_relative) == ("Release", "Custom Solution.slnx", "backend")


@pytest.mark.parametrize(("environment", "message"), [
    pytest.param({"SOLUTION_PATH": "missing.slnx"}, "does not exist", id="missing solution"),
    pytest.param({"SOLUTION_PATH": "../outside.slnx"}, "traversal", id="path traversal"),
    pytest.param({"SOLUTION_PATH": "app.slnx", "ARTIFACT_RETENTION_DAYS": "91"}, "between 1 and 90", id="invalid retention"),
    pytest.param({"SOLUTION_PATH": "app.slnx", "NUGET_USERNAME": "user"}, "supplied together", id="unpaired credentials"),
])
def test_rejects_invalid_inputs(tmp_path: Path, environment: dict[str, str], message: str) -> None:
    write_file(tmp_path, "app.slnx")
    with pytest.raises(ValueError, match=message):
        validate_inputs(environment, str(tmp_path))


def test_allows_public_restores_with_no_package_credentials(tmp_path: Path) -> None:
    write_file(tmp_path, "app.slnx")
    validate_inputs({"SOLUTION_PATH": "app.slnx"}, str(tmp_path))


# --- test project discovery and execution ---


def execute(root: Path, *projects: str, run_command: Command = lambda command, arguments, cwd: 0, **overrides: Any) -> Run:
    for project in projects:
        write_file(root, f"source/{project}")
    (root / "source").mkdir(exist_ok=True)
    options: dict[str, Any] = {
        "category": "unit", "collect_coverage": False, "configuration": "Release", "fail_on_empty": True,
        "patterns": "tests/unit/**/*.UnitTests.csproj", "results_root": str(root / "results"), "working_directory": str(root / "source"),
        **overrides,
    }
    return execute_test_projects(run_command=run_command, **options)


def writes(name: str, content: str) -> Command:
    """A successful test command that leaves one file in its results directory."""

    def run(command: str, arguments: list[str], cwd: str) -> int:
        write_file(arguments[arguments.index("--results-directory") + 1], name, content)
        return 0

    return run


def test_discovers_multiple_projects_deterministically_including_paths_with_spaces(tmp_path: Path) -> None:
    write_file(tmp_path, "tests/unit/Zeta.UnitTests/Zeta.UnitTests.csproj")
    write_file(tmp_path, "tests/unit/Alpha Tests/Alpha.UnitTests.csproj")
    assert discover_projects(str(tmp_path), "tests/unit/**/*.UnitTests.csproj") == [
        "tests/unit/Alpha Tests/Alpha.UnitTests.csproj", "tests/unit/Zeta.UnitTests/Zeta.UnitTests.csproj",
    ]


def test_rejects_invalid_patterns_and_optionally_permits_an_empty_test_set(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="traversal"):
        discover_projects(str(tmp_path), "../**/*.csproj")
    assert execute(tmp_path, fail_on_empty=False).projects == []
    with pytest.raises(ValueError):
        execute(tmp_path)


def test_does_not_allow_a_later_successful_project_to_hide_an_earlier_failure(tmp_path: Path) -> None:
    codes = [1, 0]
    result = execute(
        tmp_path, "tests/unit/First.UnitTests.csproj", "tests/unit/Second.UnitTests.csproj",
        run_command=lambda command, arguments, cwd: codes.pop(0),
    )
    assert result.failed_projects == ["tests/unit/First.UnitTests.csproj"]
    assert codes == []


def test_accepts_successful_tests_with_coverage(tmp_path: Path) -> None:
    command = writes("run/coverage.cobertura.xml", "<coverage />")
    assert execute(tmp_path, "tests/unit/App.UnitTests.csproj", run_command=command, collect_coverage=True).failed_projects == []


def test_flags_missing_expected_coverage(tmp_path: Path) -> None:
    result = execute(tmp_path, "tests/unit/App.UnitTests.csproj", collect_coverage=True)
    assert "coverage missing" in result.failed_projects[0]


def test_turns_a_docker_unavailable_integration_skip_recorded_in_trx_into_a_failure_signal(tmp_path: Path) -> None:
    result = execute(
        tmp_path, "tests/integration/App.IntegrationTests.csproj", category="integration",
        patterns="tests/integration/**/*.IntegrationTests.csproj",
        run_command=writes("results.trx", "<StdOut>Docker is unavailable. Testcontainers required.</StdOut>"),
    )
    assert result.infrastructure_failure is True


# --- artifacts and outputs ---


def test_stages_release_build_outputs_while_preserving_repository_relative_paths(tmp_path: Path) -> None:
    write_file(tmp_path, "source/src/App/bin/Release/net10.0/App.dll", "binary")
    destination = tmp_path / "build"
    assert stage_build_outputs(str(tmp_path / "source"), "Release", str(destination)) == 1
    assert (destination / "src/App/bin/Release/net10.0/App.dll").read_text() == "binary"
    with pytest.raises(ValueError, match="no coverage files"):
        inspect_coverage(str(destination), True)


def summary(**overrides: Any) -> dict[str, Any]:
    return calculate_summary(**{
        "build_result": "success", "unit_result": "success", "integration_result": "skipped", "coverage_result": "success",
        "run_unit_tests": True, "run_integration_tests": False, "collect_coverage": True, "coverage_expected": True, "coverage_uploaded": True,
        "test_results_uploaded": True, "coverage_artifact_name": "coverage", "test_results_artifact_name": "tests", **overrides,
    })


def test_reports_disabled_categories_as_skipped_without_failing_verification() -> None:
    result = summary(
        unit_result="skipped", coverage_result="skipped", run_unit_tests=False, collect_coverage=False, coverage_expected=False,
        coverage_uploaded=False, test_results_uploaded=False,
    )
    assert contains(result, {"verification-passed": True, "coverage-artifact": "", "test-results-artifact": ""})


def test_keeps_failed_tests_and_missing_expected_coverage_visible_in_outputs() -> None:
    result = summary(
        unit_result="failure", integration_result="success", coverage_result="failure", run_integration_tests=True, coverage_uploaded=False,
    )
    assert result == {
        "build-result": "success", "coverage-artifact": "", "integration-test-result": "success", "test-results-artifact": "tests",
        "unit-test-result": "failure", "verification-passed": False,
    }


def test_does_not_require_coverage_when_an_allowed_empty_test_set_discovers_no_projects() -> None:
    assert summary(coverage_result="skipped", coverage_expected=False, coverage_uploaded=False)["verification-passed"] is True
    assert summary(coverage_result="skipped", coverage_uploaded=False)["verification-passed"] is False
