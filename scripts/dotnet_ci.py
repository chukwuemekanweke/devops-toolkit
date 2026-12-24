#!/usr/bin/env python3
"""GitHub Actions runner helper for dotnet-ci.yml."""

from __future__ import annotations

import os
import re
import shutil
import stat
import subprocess
import sys
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass
from typing import Any

sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))

from toolkit_common import (  # noqa: E402
    WHITESPACE, configure_stdio, is_absolute_path, is_within, posix_relative, read_text, split_lines, to_text, write_text,
)

_DOCKER_UNAVAILABLE = re.compile(r"DockerUnavailableException|Docker is unavailable", re.IGNORECASE)
_CONFIGURATION = re.compile(r"[A-Za-z0-9_.-]+")
_DIAGNOSTIC = re.compile(r"[A-Za-z]{1,12}[0-9]{4}")
_DOTNET_VERSION = re.compile(r"[0-9A-Za-z][0-9A-Za-z.*+_-]*")

RunCommand = Callable[[str, list[str], str], int]


@dataclass(frozen=True)
class DotnetInputs:
    configuration: str
    diagnostics: str
    dotnet_version: str
    retention_days: int
    solution_path: str
    solution_relative: str
    working_directory: str
    working_directory_relative: str


@dataclass(frozen=True)
class TestRun:
    __test__ = False  # not a pytest class

    failed_projects: list[str]
    infrastructure_failure: bool
    projects: list[str]
    results_root: str


def _boolean(value: Any) -> bool:
    return to_text(value).lower() == "true"


def _required(value: str | None, label: str) -> str:
    if not value:
        raise ValueError(f"{label} is required")
    return value


def _parse_integer(value: str) -> int:
    if not re.fullmatch(r"[0-9]{1,9}", value):
        raise ValueError("expected an integer")
    return int(value)


def _validate_relative_path(value: str, label: str, *, allow_dot: bool) -> None:
    if any(char in value for char in "\0\n\r"):
        raise ValueError(f"{label} contains prohibited control characters")
    if "\\" in value:
        raise ValueError(f"{label} must use '/' separators")
    if is_absolute_path(value):
        raise ValueError(f"{label} must be repository-relative")
    if not allow_dot and value in ("", "."):
        raise ValueError(f"{label} must identify a file")
    if ".." in value.split("/"):
        raise ValueError(f"{label} must not contain '..' traversal")


def _assert_within(root: str, candidate: str, label: str) -> None:
    if not is_within(root, candidate):
        raise ValueError(f"{label} escapes its allowed root")


def _resolve_existing(root: str, candidate: str, label: str) -> str:
    absolute = os.path.normpath(os.path.join(root, candidate))
    _assert_within(root, absolute, label)
    if not os.path.exists(absolute):
        raise ValueError(f"{label} does not exist: {candidate}")
    real = os.path.realpath(absolute)
    _assert_within(root, real, label)
    return real


def validate_inputs(environment: Mapping[str, str], workspace: str) -> DotnetInputs:
    root = os.path.realpath(workspace)
    working_input = environment.get("WORKING_DIRECTORY", ".")
    _validate_relative_path(working_input, "working-directory", allow_dot=True)
    working_directory = _resolve_existing(root, working_input, "working-directory")
    if not os.path.isdir(working_directory):
        raise ValueError("working-directory must identify a directory")

    solution_input = _required(environment.get("SOLUTION_PATH"), "solution-path")
    _validate_relative_path(solution_input, "solution-path", allow_dot=False)
    solution_path = _resolve_existing(working_directory, solution_input, "solution-path")
    if not os.path.isfile(solution_path):
        raise ValueError("solution-path must identify a file")

    configuration = environment.get("BUILD_CONFIGURATION", "Release")
    if not _CONFIGURATION.fullmatch(configuration):
        raise ValueError("build-configuration may contain only letters, numbers, '.', '_' and '-'")
    dotnet_version = environment.get("DOTNET_VERSION", "10.0.x")
    if not _DOTNET_VERSION.fullmatch(dotnet_version):
        raise ValueError("dotnet-version has an invalid format")
    diagnostics = environment.get("FORMAT_DIAGNOSTICS", "IDE0005")
    if diagnostics and not all(_DIAGNOSTIC.fullmatch(value.strip(WHITESPACE)) for value in diagnostics.split(",")):
        raise ValueError("format-diagnostics must be a comma-separated list of diagnostic IDs")
    retention_days = _parse_integer(environment.get("ARTIFACT_RETENTION_DAYS", "14"))
    if not 1 <= retention_days <= 90:
        raise ValueError("artifact-retention-days must be between 1 and 90")

    def present(name: str) -> bool:
        flag = environment.get(f"{name}_PRESENT")
        return bool(environment.get(name)) if flag is None else _boolean(flag)

    if present("NUGET_USERNAME") != present("NUGET_TOKEN"):
        raise ValueError("nuget-username and nuget-token must be supplied together")
    return DotnetInputs(
        configuration=configuration, diagnostics=diagnostics, dotnet_version=dotnet_version, retention_days=retention_days,
        solution_path=solution_path, solution_relative=posix_relative(working_directory, solution_path),
        working_directory=working_directory, working_directory_relative=posix_relative(root, working_directory),
    )


def _validate_glob(pattern: str) -> None:
    _validate_relative_path(pattern, "test project pattern", allow_dot=False)
    if not pattern.endswith(".csproj"):
        raise ValueError("test project patterns must end with .csproj")
    if any(char in pattern for char in "[]{}"):
        raise ValueError("test project patterns support only '*', '**' and '?' wildcards")


def _compile_glob(pattern: str) -> re.Pattern[str]:
    """`**/` matches any number of directories, `*` and `?` never cross a separator."""
    translate = {"**/": "(?:.*/)?", "**": ".*", "*": "[^/]*", "?": "[^/]"}
    tokens = re.split(r"(\*\*/|\*\*|\*|\?)", pattern)
    return re.compile("".join(translate.get(token) or re.escape(token) for token in tokens))


def _walk_files(root: str, directory: str) -> Iterator[str]:
    with os.scandir(directory) as entries:
        for entry in sorted(entries, key=lambda item: item.name):
            if entry.is_symlink():
                real = os.path.realpath(entry.path)
                _assert_within(root, real, "discovered test path")
                if os.path.isfile(real):
                    yield real
            elif entry.is_dir(follow_symlinks=False):
                yield from _walk_files(root, entry.path)
            elif entry.is_file(follow_symlinks=False):
                yield entry.path


def discover_projects(root: str, patterns_text: str) -> list[str]:
    patterns = split_lines(patterns_text)
    if not patterns:
        raise ValueError("at least one test project pattern is required")
    for pattern in patterns:
        _validate_glob(pattern)
    matchers = [_compile_glob(pattern) for pattern in patterns]
    real_root = os.path.realpath(root)
    candidates = {posix_relative(real_root, path) for path in _walk_files(real_root, real_root)}
    projects = [path for path in candidates if any(matcher.fullmatch(path) for matcher in matchers)]
    return sorted(projects, key=lambda path: (path.casefold(), path))


def _find_files(root: str, suffix: str) -> list[str]:
    return sorted(
        os.path.join(directory, name) for directory, _, names in os.walk(root) for name in names
        if name.endswith(suffix) and not os.path.islink(os.path.join(directory, name))
    )


def _reset_owned_directory(path: str) -> None:
    if not os.path.isabs(path):
        raise ValueError("workflow-owned output directory must be absolute")
    if os.path.lexists(path):
        if not stat.S_ISDIR(os.lstat(path).st_mode):
            raise ValueError("workflow-owned output path must be a non-symlink directory")
        shutil.rmtree(path)
    os.makedirs(path)


def _run(command: str, arguments: list[str], cwd: str) -> int:
    return subprocess.run([command, *arguments], cwd=cwd, check=False).returncode


def execute_test_projects(
    *, category: str, collect_coverage: bool, configuration: str, fail_on_empty: bool, patterns: str, results_root: str,
    working_directory: str, run_command: RunCommand = _run,
) -> TestRun:
    projects = discover_projects(working_directory, patterns)
    _reset_owned_directory(results_root)
    write_text(os.path.join(results_root, ".artifact-marker"), f"{category} test diagnostics\n")
    if collect_coverage:
        write_text(os.path.join(results_root, ".coverage-marker"), f"{category} raw coverage transport\n")
    if not projects:
        if fail_on_empty:
            raise ValueError(f"no {category} test projects matched the configured patterns")
        return TestRun([], False, projects, results_root)

    failed: list[str] = []
    for index, project in enumerate(projects, start=1):
        name = re.sub(r"[^A-Za-z0-9_.-]", "-", project.rsplit("/", 1)[-1].removesuffix(".csproj"))
        project_results = os.path.join(results_root, f"{index:02d}-{name}")
        os.makedirs(project_results, exist_ok=True)
        arguments = [
            "test", project, "--configuration", configuration, "--no-build", "--no-restore",
            "--results-directory", project_results, "--logger", f"trx;LogFileName={name}-results.trx",
        ]
        if collect_coverage:
            arguments += ["--collect", "XPlat Code Coverage"]
        if run_command("dotnet", arguments, working_directory) != 0:
            failed.append(project)
        elif collect_coverage and not _find_files(project_results, "coverage.cobertura.xml"):
            failed.append(f"{project} (coverage missing)")

    # Testcontainers skips tests when Docker is unavailable; a skip must not pass as success.
    infrastructure_failure = category == "integration" and any(
        _DOCKER_UNAVAILABLE.search(read_text(path)) for path in _find_files(results_root, ".trx")
    )
    return TestRun(failed, infrastructure_failure, projects, results_root)


def stage_build_outputs(working_directory: str, configuration: str, destination: str) -> int:
    _reset_owned_directory(destination)
    root = os.path.realpath(working_directory)
    copied = 0
    for directory, names, _ in os.walk(root):
        names[:] = sorted(name for name in names if not os.path.islink(os.path.join(directory, name)))
        if directory != root and os.path.basename(directory) == "bin" and configuration in names:
            source = os.path.join(directory, configuration)
            shutil.copytree(source, os.path.join(destination, os.path.relpath(source, root)), symlinks=True)
            names.remove(configuration)
            copied += 1
    if copied == 0:
        raise ValueError(f"build produced no bin/{configuration} directories")
    return copied


def inspect_coverage(root: str, expected: bool) -> list[str]:
    files = _find_files(root, "coverage.cobertura.xml")
    if expected and not files:
        raise ValueError("enabled successful tests produced no coverage files")
    return files


def calculate_summary(
    *, build_result: str, collect_coverage: bool, coverage_expected: bool, coverage_artifact_name: str, coverage_result: str,
    coverage_uploaded: bool, integration_result: str, run_integration_tests: bool, run_unit_tests: bool,
    test_results_artifact_name: str, test_results_uploaded: bool, unit_result: str,
) -> dict[str, Any]:
    """The workflow outputs, keyed by their public names."""
    unit_okay = not run_unit_tests or unit_result == "success"
    integration_okay = not run_integration_tests or integration_result == "success"
    coverage_okay = not (collect_coverage and coverage_expected) or coverage_result == "success"
    return {
        "build-result": build_result,
        "unit-test-result": unit_result,
        "integration-test-result": integration_result,
        "verification-passed": build_result == "success" and unit_okay and integration_okay and coverage_okay,
        "test-results-artifact": test_results_artifact_name if test_results_uploaded else "",
        "coverage-artifact": coverage_artifact_name if coverage_uploaded else "",
    }


def _environment(name: str) -> str:
    return _required(os.environ.get(name), name)


def _write_output(name: str, value: Any) -> None:
    write_text(_environment("GITHUB_OUTPUT"), f"{name}={to_text(value)}\n", append=True)


def _validate_command() -> None:
    result = validate_inputs(os.environ, _environment("GITHUB_WORKSPACE"))
    _write_output("working-directory", result.working_directory_relative)
    _write_output("solution-path", result.solution_relative)
    _write_output("configuration", result.configuration)
    _write_output("diagnostics", result.diagnostics)
    _write_output("retention-days", result.retention_days)


def _test_command() -> None:
    category = _environment("TEST_CATEGORY")
    result = execute_test_projects(
        category=category, collect_coverage=_boolean(os.environ.get("COLLECT_COVERAGE")), configuration=_environment("BUILD_CONFIGURATION"),
        fail_on_empty=_boolean(os.environ.get("FAIL_ON_EMPTY")), patterns=_environment("TEST_PROJECTS"),
        results_root=os.path.join(_environment("RUNNER_TEMP"), "dotnet-ci", category),
        working_directory=_environment("WORKING_DIRECTORY_ABSOLUTE"),
    )
    _write_output("results-root", result.results_root)
    _write_output("project-count", len(result.projects))
    if result.infrastructure_failure:
        raise ValueError("integration tests skipped because Docker became unavailable")
    if result.failed_projects:
        raise ValueError(f"failed test projects: {', '.join(result.failed_projects)}")


def _stage_build_command() -> None:
    destination = os.path.join(_environment("RUNNER_TEMP"), "dotnet-ci", "build")
    stage_build_outputs(_environment("WORKING_DIRECTORY_ABSOLUTE"), _environment("BUILD_CONFIGURATION"), destination)
    _write_output("build-root", destination)


def _coverage_command() -> None:
    files = inspect_coverage(_environment("COVERAGE_ROOT"), _boolean(os.environ.get("EXPECT_COVERAGE")))
    _write_output("coverage-count", len(files))
    if not files:
        return
    target = _environment("COVERAGE_REPORT_ROOT")
    executable = _environment("REPORTGENERATOR")
    _reset_owned_directory(target)
    status = _run(executable, [f"-reports:{';'.join(files)}", f"-targetdir:{target}", "-reporttypes:HtmlSummary;Cobertura"], os.getcwd())
    if status != 0:
        raise ValueError(f"ReportGenerator exited with status {status}")
    _write_output("coverage-report-root", target)


def _summary_command() -> None:
    environment = os.environ
    summary = calculate_summary(
        build_result=_environment("BUILD_RESULT"), collect_coverage=_boolean(environment.get("COLLECT_COVERAGE")),
        coverage_expected=_boolean(environment.get("EXPECT_COVERAGE")), coverage_artifact_name=_environment("COVERAGE_ARTIFACT_NAME"),
        coverage_result=environment.get("COVERAGE_RESULT", "skipped"), coverage_uploaded=environment.get("COVERAGE_UPLOAD_RESULT") == "success",
        integration_result=_environment("INTEGRATION_RESULT"), run_integration_tests=_boolean(environment.get("RUN_INTEGRATION_TESTS")),
        run_unit_tests=_boolean(environment.get("RUN_UNIT_TESTS")), test_results_artifact_name=_environment("TEST_RESULTS_ARTIFACT_NAME"),
        test_results_uploaded=environment.get("TEST_RESULTS_UPLOAD_RESULT") == "success", unit_result=_environment("UNIT_RESULT"),
    )
    for name, value in summary.items():
        _write_output(name, value)


_COMMANDS = {
    "validate": _validate_command,
    "test": _test_command,
    "stage-build": _stage_build_command,
    "coverage": _coverage_command,
    "summary": _summary_command,
}


def main(argv: list[str]) -> int:
    configure_stdio()
    try:
        name = argv[0] if argv else "(missing)"
        if name not in _COMMANDS:
            raise ValueError(f"unknown command: {name}")
        _COMMANDS[name]()
        return 0
    except Exception as error:  # noqa: BLE001 - report one line, never a traceback
        print(f"dotnet-ci: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
