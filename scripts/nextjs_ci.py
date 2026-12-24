#!/usr/bin/env python3
"""GitHub Actions runner helper for nextjs-ci.yml."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from typing import Any

sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))

from toolkit_common import (  # noqa: E402
    WHITESPACE, configure_stdio, is_absolute_path, is_record, is_within, posix_relative, read_text, split_lines, to_text, write_text,
)

_VERSION = re.compile(r"[0-9A-Za-z][0-9A-Za-z.+_-]*")
_FILTER = re.compile(r"[A-Za-z0-9@._+*/?!^{}\[\](),=-]{1,256}")
_FORBIDDEN_ARTIFACT_PART = re.compile(
    r"(?:^|/)(?:\.env(?:\..*)?|\.npmrc|\.pnpmfile\.cjs|.*(?:credential|secret|token|private[-_.]?key).*)(?:/|\Z)", re.IGNORECASE
)
_SCRIPTS = ("lint", "typecheck", "test", "build")


@dataclass(frozen=True)
class CommandOutput:
    status: int
    stdout: str = ""


RunCommand = Callable[[str, list[str], str], CommandOutput]


@dataclass(frozen=True)
class NextjsInputs:
    artifact_inputs: list[str]
    filters: list[str]
    lockfile_relative: str
    node_version: str
    node_version_file: str
    pnpm_version: str
    retention_days: int
    working_directory: str
    working_directory_relative: str


def _boolean(value: Any) -> bool:
    return to_text(value).lower() == "true"


def _required(value: str | None, label: str) -> str:
    if not value:
        raise ValueError(f"{label} is required")
    return value


def _parse_json(value: str, label: str) -> Any:
    try:
        return json.loads(value)
    except (ValueError, RecursionError):
        raise ValueError(f"{label} is not valid JSON") from None


def _validate_relative_path(value: str, label: str, *, allow_dot: bool) -> None:
    if any(char in value for char in "\0\n\r\\"):
        raise ValueError(f"{label} contains prohibited characters")
    if is_absolute_path(value):
        raise ValueError(f"{label} must be repository-relative")
    if not allow_dot and value in ("", "."):
        raise ValueError(f"{label} must identify a path")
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


def parse_workspace_filters(value: str | None) -> list[str]:
    filters = split_lines(value)
    for item in filters:
        if not _FILTER.fullmatch(item) or item.startswith("-"):
            raise ValueError(f"workspace-filters contains an unsupported selector: {item}")
    return list(dict.fromkeys(filters))


def _parse_artifact_paths(value: str | None) -> list[str]:
    label = "build-artifact-paths"
    paths = split_lines(value)
    for path in paths:
        _validate_relative_path(path, label, allow_dot=False)
        if any(char in path for char in "*?[]"):
            raise ValueError(f"{label} does not support glob patterns")
        if _FORBIDDEN_ARTIFACT_PART.search(path):
            raise ValueError(f"{label} includes a prohibited sensitive path")
    return list(dict.fromkeys(paths))


def _filter_arguments(filters: Iterable[str]) -> list[str]:
    return [argument for item in filters for argument in ("--filter", item)]


def build_script_arguments(script: str, filters: Iterable[str]) -> list[str]:
    if script not in _SCRIPTS:
        raise ValueError(f"unsupported package script: {script}")
    return [*_filter_arguments(filters), "run", script]


def validate_inputs(environment: Mapping[str, str], workspace: str) -> NextjsInputs:
    root = os.path.realpath(workspace)
    working_input = environment.get("WORKING_DIRECTORY", ".")
    _validate_relative_path(working_input, "working-directory", allow_dot=True)
    working_directory = _resolve_existing(root, working_input, "working-directory")
    if not os.path.isdir(working_directory):
        raise ValueError("working-directory must identify a directory")

    package_path = _resolve_existing(working_directory, "package.json", "root package.json")
    lockfile_path = _resolve_existing(working_directory, "pnpm-lock.yaml", "pnpm lockfile")
    package_json = _parse_json(read_text(package_path), "root package.json")
    if not is_record(package_json):
        raise ValueError("root package.json must contain a JSON object")

    pnpm_version = environment.get("PNPM_VERSION", "11.20.0")
    if not _VERSION.fullmatch(pnpm_version):
        raise ValueError("pnpm-version has an invalid format")
    package_manager = package_json.get("packageManager")
    if package_manager != f"pnpm@{pnpm_version}":
        shown = "missing" if package_manager is None else to_text(package_manager)
        raise ValueError(f"pnpm-version {pnpm_version} does not match packageManager '{shown}'")

    node_version = environment.get("NODE_VERSION", "22.13.0")
    if not _VERSION.fullmatch(node_version):
        raise ValueError("node-version has an invalid format")
    node_version_file = environment.get("NODE_VERSION_FILE", "")
    if node_version_file:
        _validate_relative_path(node_version_file, "node-version-file", allow_dot=False)
        version_path = _resolve_existing(working_directory, node_version_file, "node-version-file")
        if not os.path.isfile(version_path):
            raise ValueError("node-version-file must identify a file")
        node_version_file = posix_relative(root, version_path)

    retention = environment.get("ARTIFACT_RETENTION_DAYS", "14")
    if not re.fullmatch(r"[0-9]{1,9}", retention):
        raise ValueError("expected an integer")
    if not 1 <= int(retention) <= 90:
        raise ValueError("artifact-retention-days must be between 1 and 90")

    filters = parse_workspace_filters(environment.get("WORKSPACE_FILTERS"))
    artifact_inputs = _parse_artifact_paths(environment.get("BUILD_ARTIFACT_PATHS"))
    if _boolean(environment.get("UPLOAD_BUILD_ARTIFACTS")) and not artifact_inputs:
        raise ValueError("build-artifact-paths is required when upload-build-artifacts is enabled")
    return NextjsInputs(
        artifact_inputs=artifact_inputs, filters=filters, lockfile_relative=posix_relative(root, lockfile_path),
        node_version=node_version, node_version_file=node_version_file, pnpm_version=pnpm_version, retention_days=int(retention),
        working_directory=working_directory, working_directory_relative=posix_relative(root, working_directory),
    )


def validate_package_scripts(working_directory: str, enabled_scripts: Iterable[str]) -> None:
    package_json = _parse_json(read_text(os.path.join(working_directory, "package.json")), "root package.json")
    scripts = package_json.get("scripts") if is_record(package_json) else None
    for script in enabled_scripts:
        command = scripts.get(script) if isinstance(scripts, dict) else None
        if not isinstance(command, str) or not command.strip(WHITESPACE):
            raise ValueError(f"enabled check requires a non-empty root '{script}' script")


def _run_captured(command: str, arguments: list[str], cwd: str) -> CommandOutput:
    result = subprocess.run([command, *arguments], cwd=cwd, check=False, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    return CommandOutput(result.returncode, result.stdout.decode("utf-8", "replace"))


def validate_selection(working_directory: str, filters: list[str], run_command: RunCommand = _run_captured) -> list[Any]:
    if not filters:
        return []
    result = run_command("pnpm", [*_filter_arguments(filters), "list", "--depth", "-1", "--json"], working_directory)
    if result.status != 0:
        raise ValueError(f"pnpm could not resolve workspace-filters (exit {result.status})")
    parsed = _parse_json(result.stdout, "pnpm workspace selection")
    if not isinstance(parsed, list) or not parsed:
        raise ValueError("workspace-filters did not resolve to any usable workspace")
    return parsed


def copy_build_config(working_directory: str, mapping_text: str) -> list[str]:
    mapping = _parse_json(mapping_text or "{}", "build-config-files")
    if not is_record(mapping):
        raise ValueError("build-config-files must be a JSON object")
    root = os.path.realpath(working_directory)
    copied: list[str] = []
    for destination_input, source_input in mapping.items():
        if not isinstance(source_input, str):
            raise ValueError(f"build config source for '{destination_input}' must be a string")
        _validate_relative_path(source_input, "build config source", allow_dot=False)
        _validate_relative_path(destination_input, "build config destination", allow_dot=False)
        source = _resolve_existing(root, source_input, "build config source")
        if not os.path.isfile(source):
            raise ValueError(f"build config source must be a file: {source_input}")
        destination = os.path.normpath(os.path.join(root, destination_input))
        _assert_within(root, destination, "build config destination")
        _resolve_existing(root, os.path.relpath(os.path.dirname(destination), root), "build config destination parent")
        if os.path.lexists(destination):
            raise ValueError(f"build config destination already exists: {destination_input}")
        shutil.copyfile(source, destination)
        copied.append(posix_relative(root, destination))
    return copied


def _assert_artifact_tree_safe(root: str, path: str) -> None:
    relative_path = posix_relative(root, path)
    if _FORBIDDEN_ARTIFACT_PART.search(relative_path):
        raise ValueError(f"build artifact selection contains a prohibited sensitive path: {relative_path}")
    if os.path.islink(path):
        raise ValueError(f"build artifact selection contains a symbolic link: {relative_path}")
    if os.path.isdir(path):
        for name in os.listdir(path):
            _assert_artifact_tree_safe(root, os.path.join(path, name))


def validate_artifact_paths(working_directory: str, paths_text: str) -> list[str]:
    root = os.path.realpath(working_directory)
    inputs = _parse_artifact_paths(paths_text)
    if not inputs:
        raise ValueError("build-artifact-paths must not be empty")
    result: list[str] = []
    for item in inputs:
        absolute = _resolve_existing(root, item, "build artifact path")
        if os.path.islink(os.path.normpath(os.path.join(root, item))):
            raise ValueError(f"build artifact path must not be a symbolic link: {item}")
        _assert_artifact_tree_safe(root, absolute)
        result.append(posix_relative(root, absolute))
    return result


def calculate_summary(
    *, artifact_name: str, artifact_outcome: str, outcomes: Mapping[str, tuple[bool, str]], upload_artifacts: bool,
) -> dict[str, Any]:
    """The workflow outputs. `outcomes` maps each script to (enabled, step outcome)."""
    results: dict[str, str] = {}
    for script in _SCRIPTS:
        enabled, outcome = outcomes[script]
        known = outcome if outcome in ("success", "failure", "cancelled", "skipped") else "failure"
        results[script] = known if enabled else "skipped"
    checks_passed = all(results[script] == "success" for script in _SCRIPTS if outcomes[script][0])
    uploaded = upload_artifacts and artifact_outcome == "success"
    return {
        "lint-result": results["lint"],
        "typecheck-result": results["typecheck"],
        "test-result": results["test"],
        "build-result": results["build"],
        "verification-passed": checks_passed and (uploaded or not upload_artifacts),
        "build-artifact": artifact_name if uploaded else "",
    }


def _environment(name: str) -> str:
    return _required(os.environ.get(name), name)


def _write_output(name: str, value: Any) -> None:
    text = to_text(value)
    if "\n" in text:
        delimiter = f"nextjs_ci_{name}"
        entry = f"{name}<<{delimiter}\n{text}\n{delimiter}\n"
    else:
        entry = f"{name}={text}\n"
    write_text(_environment("GITHUB_OUTPUT"), entry, append=True)


def _validate_command(_: list[str]) -> None:
    result = validate_inputs(os.environ, _environment("GITHUB_WORKSPACE"))
    _write_output("working-directory", result.working_directory_relative)
    _write_output("lockfile", result.lockfile_relative)
    _write_output("node-version-file", result.node_version_file)
    _write_output("retention-days", result.retention_days)
    _write_output("filters", "\n".join(result.filters))


def _preflight_command(_: list[str]) -> None:
    working_directory = _environment("WORKING_DIRECTORY_ABSOLUTE")
    flags = {"lint": "RUN_LINT", "typecheck": "RUN_TYPECHECK", "test": "RUN_TESTS", "build": "RUN_BUILD"}
    validate_package_scripts(working_directory, [script for script, flag in flags.items() if _boolean(os.environ.get(flag))])
    validate_selection(working_directory, parse_workspace_filters(os.environ.get("WORKSPACE_FILTERS")))


def _run_command(arguments: list[str]) -> None:
    working_directory = _environment("WORKING_DIRECTORY_ABSOLUTE")
    script = _required(arguments[0] if arguments else None, "script")
    command = ["pnpm", *build_script_arguments(script, parse_workspace_filters(os.environ.get("WORKSPACE_FILTERS")))]
    status = subprocess.run(command, cwd=working_directory, check=False).returncode
    if status != 0:
        raise ValueError(f"{script} failed with exit {status}")


def _copy_config_command(_: list[str]) -> None:
    copy_build_config(_environment("WORKING_DIRECTORY_ABSOLUTE"), os.environ.get("BUILD_CONFIG_FILES", "{}"))


def _artifacts_command(_: list[str]) -> None:
    working_directory = _environment("WORKING_DIRECTORY_ABSOLUTE")
    paths = validate_artifact_paths(working_directory, _environment("BUILD_ARTIFACT_PATHS"))
    _write_output("artifact-paths", "\n".join(os.path.abspath(os.path.join(working_directory, path)) for path in paths))


def _summary_command(_: list[str]) -> None:
    environment = os.environ
    names = {"lint": ("RUN_LINT", "LINT_OUTCOME"), "typecheck": ("RUN_TYPECHECK", "TYPECHECK_OUTCOME"),
             "test": ("RUN_TESTS", "TEST_OUTCOME"), "build": ("RUN_BUILD", "BUILD_OUTCOME")}
    summary = calculate_summary(
        artifact_name=_environment("ARTIFACT_NAME"), artifact_outcome=environment.get("ARTIFACT_OUTCOME", "skipped"),
        outcomes={script: (_boolean(environment.get(flag)), environment.get(outcome, "skipped")) for script, (flag, outcome) in names.items()},
        upload_artifacts=_boolean(environment.get("UPLOAD_BUILD_ARTIFACTS")),
    )
    for name, value in summary.items():
        _write_output(name, value)


_COMMANDS = {
    "validate": _validate_command,
    "preflight": _preflight_command,
    "run": _run_command,
    "copy-config": _copy_config_command,
    "artifacts": _artifacts_command,
    "summary": _summary_command,
}


def main(argv: list[str]) -> int:
    configure_stdio()
    try:
        name = argv[0] if argv else "(missing)"
        if name not in _COMMANDS:
            raise ValueError(f"unknown command: {name}")
        _COMMANDS[name](argv[1:])
        return 0
    except Exception as error:  # noqa: BLE001 - report one line, never a traceback
        print(f"nextjs-ci: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
