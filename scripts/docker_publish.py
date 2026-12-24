#!/usr/bin/env python3
"""GitHub Actions runner helper for docker-publish.yml."""

from __future__ import annotations

import hashlib
import os
import re
import stat
import sys
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any

sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))

from toolkit_common import (  # noqa: E402
    WHITESPACE, configure_stdio, has_duplicates, is_absolute_path, is_record, is_version, is_within, iso_timestamp, parse_json_strict,
    parse_timestamp, posix_relative, read_text, split_lines, stable_json, to_text, utc_now, utf8_length, write_text,
)

COMPONENT = re.compile(r"[a-z0-9][a-z0-9._-]*")
DOCKER_HUB_REPOSITORY = re.compile(
    r"docker\.io/[a-z0-9]+(?:[._-][a-z0-9]+)*/[a-z0-9]+(?:[._-][a-z0-9]+)*(?:/[a-z0-9]+(?:[._-][a-z0-9]+)*)*"
)
SOURCE_REPOSITORY = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+")
COMMIT = re.compile(r"[0-9a-fA-F]{40}")
DEPLOYMENT_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}")
DIGEST = re.compile(r"sha256:[0-9a-f]{64}")
_PLATFORM = re.compile(r"linux/(?:amd64|arm64)")
_BUILD_ARG_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_SUSPICIOUS_NAME = re.compile(r"auth|credential|key|password|private|secret|token", re.IGNORECASE)
_SUSPICIOUS_VALUE = re.compile(
    r"-----BEGIN|https?://[^\s/@:]+:[^\s/@]+@|github_pat_|(?<![A-Za-z0-9_])gh[pousr]_[A-Za-z0-9]", re.IGNORECASE
)
_TOP_FIELDS = ("schemaVersion", "images")
_IMAGE_FIELDS = ("component", "image", "dockerfile", "context", "buildArgs")
_RESULT_FIELDS = ("component", "image", "digest", "immutableReference", "tag", "platforms", "scan", "sbom", "provenance")
MANIFEST_OUTPUT_LIMIT = 256 * 1024
CONFIG_LIMIT = 256 * 1024


def _matches(pattern: re.Pattern[str], value: Any) -> bool:
    return isinstance(value, str) and pattern.fullmatch(value) is not None


def _reject_unknown(value: Mapping[str, Any], allowed: Iterable[str], label: str) -> None:
    for key in value:
        if key not in allowed:
            raise ValueError(f"{label} contains unknown property '{key}'")


def validate_deployment_id(value: Any) -> str:
    if not _matches(DEPLOYMENT_ID, value):
        raise ValueError("deployment-id has an invalid format")
    return str(value)


def normalize_deployment_tag(deployment_id: str) -> str:
    validate_deployment_id(deployment_id)
    candidate = f"release-{deployment_id.lower()}"
    if len(candidate) <= 128:
        return candidate
    suffix = hashlib.sha256(deployment_id.encode()).hexdigest()[:8]
    return f"{candidate[:119]}-{suffix}"


def parse_platforms(value: str | None) -> list[str]:
    entries = [item.strip(WHITESPACE) for item in ("linux/amd64" if value is None else value).split(",")]
    entries = [item for item in entries if item]
    if not 1 <= len(entries) <= 2 or has_duplicates(entries) or not all(_matches(_PLATFORM, item) for item in entries):
        raise ValueError("platforms must be a unique comma-separated selection of linux/amd64 and linux/arm64")
    return entries


def parse_package_auth_components(value: str | None, known_components: Iterable[str]) -> list[str]:
    entries = split_lines(value)
    if has_duplicates(entries):
        raise ValueError("package-auth-components contains a duplicate component")
    known = set(known_components)
    for entry in entries:
        if not _matches(COMPONENT, entry) or entry not in known:
            raise ValueError(f"package-auth-components contains unknown component '{entry}'")
    return entries


def validate_credential_pair(required: bool, username: str | None, token: str | None) -> None:
    if bool(username) != bool(token):
        raise ValueError("GitHub Packages credentials must be supplied as a complete pair")
    if required and not username:
        raise ValueError("package-auth-components requires GitHub Packages credentials")


def check_package_credentials(environment: Mapping[str, str]) -> None:
    """Validate the package credential pair for one matrix component. Never reports credential values."""
    flag = environment.get("PACKAGE_AUTH_REQUIRED")
    if flag not in ("true", "false"):
        raise ValueError("PACKAGE_AUTH_REQUIRED must be 'true' or 'false'")
    validate_credential_pair(flag == "true", environment.get("PACKAGE_USERNAME"), environment.get("PACKAGE_TOKEN"))


def _resolve_contained(root: str, value: Any, label: str, kind: str) -> tuple[str, str]:
    """Resolve a caller path inside the repository; returns (absolute, posix relative)."""
    if (
        not isinstance(value, str) or not 1 <= len(value) <= 512 or is_absolute_path(value)
        or "\0" in value or "\\" in value or ".." in value.split("/")
    ):
        raise ValueError(f"{label} must be a safe repository-relative path")
    candidate = os.path.normpath(os.path.join(root, value))
    if not os.path.exists(candidate):
        raise ValueError(f"{label} does not exist")
    if stat.S_ISLNK(os.lstat(candidate).st_mode):
        raise ValueError(f"{label} must not be a symbolic link")
    actual = os.path.realpath(candidate)
    if not is_within(root, actual):
        raise ValueError(f"{label} escapes the repository")
    if not (os.path.isfile(actual) if kind == "file" else os.path.isdir(actual)):
        raise ValueError(f"{label} must identify a {kind}")
    return actual, posix_relative(root, actual)


def _validate_build_args(value: Any, component: str) -> dict[str, str]:
    if not is_record(value) or len(value) > 50:
        raise ValueError(f"{component}.buildArgs must be an object with at most 50 entries")
    result: dict[str, str] = {}
    for key in sorted(value):
        item = value[key]
        if not _matches(_BUILD_ARG_NAME, key) or _SUSPICIOUS_NAME.search(key):
            raise ValueError(f"{component}.buildArgs contains a prohibited key '{key}'")
        if not isinstance(item, str) or len(item) > 4096 or _SUSPICIOUS_VALUE.search(item):
            raise ValueError(f"{component}.buildArgs value for '{key}' is invalid or appears sensitive")
        result[key] = item
    return result


def _normalize_image(entry: Any, index: int, workspace: str, components: set[str]) -> dict[str, Any]:
    label = f"images[{index}]"
    if not is_record(entry):
        raise ValueError(f"{label} must be an object")
    _reject_unknown(entry, _IMAGE_FIELDS, label)
    component: Any = entry.get("component")
    if not _matches(COMPONENT, component):
        raise ValueError(f"{label}.component has an invalid format")
    if component in components:
        raise ValueError(f"duplicate component '{component}'")
    components.add(component)
    image: Any = entry.get("image")
    if not _matches(DOCKER_HUB_REPOSITORY, image) or len(image) > 255:
        raise ValueError(f"{component}.image must be an untagged docker.io repository")
    dockerfile, dockerfile_relative = _resolve_contained(workspace, entry.get("dockerfile"), f"{component}.dockerfile", "file")
    context, context_relative = _resolve_contained(workspace, "." if entry.get("context") is None else entry["context"], f"{component}.context", "directory")
    if not is_within(context, dockerfile):
        raise ValueError(f"{component}.dockerfile must be inside its build context")
    build_args = _validate_build_args(entry.get("buildArgs", {}), component)
    return {
        "component": component, "image": image, "dockerfile": dockerfile_relative, "context": context_relative, "buildArgs": build_args,
    }


def build_args_list(build_args: Mapping[str, str]) -> str:
    return "\n".join(f"{key}={build_args[key]}" for key in sorted(build_args))


def validate_and_normalize_config(
    config_text: str, *, workspace: str, registry: str, platforms: str | None, package_auth_components: str | None,
) -> dict[str, Any]:
    root = os.path.realpath(workspace)
    if utf8_length(config_text) > CONFIG_LIMIT:
        raise ValueError("image configuration exceeds 256 KiB")
    if registry != "docker.io":
        raise ValueError("registry must be docker.io")
    selected_platforms = parse_platforms(platforms)
    config = parse_json_strict(config_text, "image configuration")
    if not is_record(config):
        raise ValueError("image configuration must be an object")
    _reject_unknown(config, _TOP_FIELDS, "image configuration")
    if not is_version(config.get("schemaVersion"), 1):
        raise ValueError("image configuration schemaVersion must be 1")
    images = config.get("images")
    if not isinstance(images, list) or not 1 <= len(images) <= 100:
        raise ValueError("image configuration images must contain between 1 and 100 entries")
    components: set[str] = set()
    normalized = [_normalize_image(entry, index, root, components) for index, entry in enumerate(images)]
    # Credential presence is checked per component in build_publish (check-credentials), never here.
    package_auth = parse_package_auth_components(package_auth_components, [item["component"] for item in normalized])
    return {
        "schemaVersion": 1,
        "registry": "docker.io",
        "platforms": selected_platforms,
        "images": [
            {**item, "buildArgsText": build_args_list(item["buildArgs"]), "packageAuth": item["component"] in package_auth}
            for item in normalized
        ],
    }


@dataclass(frozen=True)
class PreparedRelease:
    build_reference: str
    config_path: str
    deployment_id: str
    matrix: dict[str, Any]
    normalized: dict[str, Any]
    retention_days: int
    source_commit: str
    source_repository: str
    tag: str


def validate_prepare_inputs(environment: Mapping[str, str], workspace: str) -> PreparedRelease:
    deployment_id = validate_deployment_id(environment.get("DEPLOYMENT_ID"))
    source_repository = environment.get("SOURCE_REPOSITORY") or environment.get("CALLER_REPOSITORY") or ""
    source_commit = environment.get("SOURCE_COMMIT") or environment.get("CALLER_SHA") or ""
    build_reference = environment.get("BUILD_REFERENCE") or environment.get("DEFAULT_BUILD_REFERENCE") or ""
    if not _matches(SOURCE_REPOSITORY, source_repository):
        raise ValueError("source-repository must use owner/repository format")
    if not _matches(COMMIT, source_commit):
        raise ValueError("source-commit must be a full 40-character commit SHA")
    if not 1 <= len(build_reference) <= 2048 or re.search(r"[\0\r\n]", build_reference):
        raise ValueError("build-ref has an invalid format")
    retention = environment.get("ARTIFACT_RETENTION_DAYS", "")
    if not re.fullmatch(r"[0-9]{1,9}", retention) or not 1 <= int(retention) <= 90:
        raise ValueError("artifact-retention-days must be between 1 and 90")
    config_absolute, config_relative = _resolve_contained(
        os.path.realpath(workspace), environment.get("IMAGE_CONFIG_PATH", ".github/docker-images.json"), "image-config-path", "file",
    )
    normalized = validate_and_normalize_config(
        read_text(config_absolute),
        workspace=workspace,
        registry=environment.get("REGISTRY", "docker.io"),
        platforms=environment.get("PLATFORMS", "linux/amd64"),
        package_auth_components=environment.get("PACKAGE_AUTH_COMPONENTS"),
    )
    matrix = {"include": [{key: value for key, value in image.items() if key != "buildArgs"} for image in normalized["images"]]}
    return PreparedRelease(
        build_reference=build_reference, config_path=config_relative, deployment_id=deployment_id, matrix=matrix, normalized=normalized,
        retention_days=int(retention), source_commit=source_commit.lower(), source_repository=source_repository,
        tag=normalize_deployment_tag(deployment_id),
    )


def create_component_result(
    *, component: str, image: str, digest: str, tag: str | None, platforms: str | None,
    scan_enabled: bool, sbom_enabled: bool, provenance_enabled: bool,
) -> dict[str, Any]:
    if not _matches(COMPONENT, component):
        raise ValueError("component result has an invalid component")
    if not _matches(DOCKER_HUB_REPOSITORY, image):
        raise ValueError(f"{component}.image is invalid")
    if not _matches(DIGEST, digest):
        raise ValueError(f"{component}.digest is invalid")
    return {
        "component": component,
        "image": image,
        "digest": digest,
        "immutableReference": f"{image}@{digest}",
        "tag": tag,
        "platforms": parse_platforms(platforms),
        "scan": "passed" if scan_enabled else "disabled",
        "sbom": "registry-attestation" if sbom_enabled else "disabled",
        "provenance": "registry-attestation" if provenance_enabled else "disabled",
    }


@dataclass(frozen=True)
class AggregatedRelease:
    manifest: dict[str, Any]
    manifest_json: str
    published_images: str


def _validate_result(result: Any, expected: Mapping[str, Any], scan: bool, sbom: bool, provenance: bool) -> None:
    if not is_record(result):
        raise ValueError("component result must be an object")
    _reject_unknown(result, _RESULT_FIELDS, "component result")
    component = result.get("component")
    configured = expected.get(component) if isinstance(component, str) else None
    if configured is None:
        raise ValueError(f"unexpected component result '{component}'")
    if result.get("image") != configured["image"]:
        raise ValueError(f"{component}.image does not match configuration")
    digest = result.get("digest")
    if not _matches(DIGEST, digest) or result.get("immutableReference") != f"{result['image']}@{digest}":
        raise ValueError(f"{component}.digest or immutable reference is invalid")
    if scan and result.get("scan") != "passed":
        raise ValueError(f"{component} is missing required successful vulnerability scan evidence")
    if sbom and result.get("sbom") != "registry-attestation":
        raise ValueError(f"{component} is missing required SBOM evidence")
    if provenance and result.get("provenance") != "registry-attestation":
        raise ValueError(f"{component} is missing required provenance evidence")


def aggregate_release(
    *, normalized: str | dict[str, Any], results: Iterable[str | dict[str, Any]], deployment_id: str, source_repository: str,
    source_commit: str, build_reference: str, created_at: str | None = None, scan_images: bool = False,
    generate_sbom: bool = False, generate_provenance: bool = False,
) -> AggregatedRelease:
    config = parse_json_strict(normalized, "normalized configuration") if isinstance(normalized, str) else normalized
    if not is_record(config) or not isinstance(config.get("images"), list):
        raise ValueError("normalized configuration is invalid")
    images = config["images"]
    expected = {image["component"]: image for image in images}
    digests: dict[str, str] = {}
    for raw in results:
        result = parse_json_strict(raw, "component result") if isinstance(raw, str) else raw
        _validate_result(result, expected, scan_images, generate_sbom, generate_provenance)
        if result["component"] in digests:
            raise ValueError(f"duplicate component result '{result['component']}'")
        digests[result["component"]] = result["digest"]
    for component in expected:
        if component not in digests:
            raise ValueError(f"missing component result '{component}'")
    if (
        not _matches(SOURCE_REPOSITORY, source_repository) or not _matches(COMMIT, source_commit)
        or not isinstance(build_reference, str) or len(build_reference) > 2048
    ):
        raise ValueError("release source metadata is invalid")
    manifest = {
        "schema_version": "1.0",
        "deployment_id": validate_deployment_id(deployment_id),
        "source_repository": source_repository,
        "source_commit": source_commit,
        "build_reference": build_reference,
        "created_at": iso_timestamp(parse_timestamp(created_at) if created_at else utc_now()),
        "components": [
            {"name": image["component"], "image": image["image"], "digest": digests[image["component"]]} for image in images
        ],
    }
    manifest_json = stable_json(manifest)
    if utf8_length(manifest_json) > MANIFEST_OUTPUT_LIMIT:
        raise ValueError("manifest exceeds the 256 KiB workflow output limit")
    published = {image["component"]: f"{image['image']}@{digests[image['component']]}" for image in images}
    return AggregatedRelease(manifest=manifest, manifest_json=manifest_json, published_images=stable_json(published))


def release_summary(manifest: Mapping[str, Any]) -> str:
    """Markdown job summary of a validated release manifest: one immutable reference per component."""
    rows = [f"| {item['name']} | `{item['image']}@{item['digest']}` |" for item in manifest["components"]]
    lines = [
        f"### Release {manifest['deployment_id']}", "", f"Source `{manifest['source_repository']}@{manifest['source_commit']}`", "",
        "| Component | Immutable reference |", "| --- | --- |", *rows, "",
    ]
    return "\n".join(lines) + "\n"


def _output(name: str, value: Any) -> None:
    path = os.environ.get("GITHUB_OUTPUT")
    if path:
        write_text(path, f"{name}={to_text(value)}\n", append=True)


def _required(name: str) -> str:
    value = os.environ.get(name)
    if not value:
        raise ValueError(f"{name} is required")
    return value


def _enabled(name: str) -> bool:
    return os.environ.get(name) == "true"


def _prepare_command() -> None:
    prepared = validate_prepare_inputs(os.environ, os.environ.get("GITHUB_WORKSPACE", os.getcwd()))
    directory = os.environ.get("PREPARED_DIRECTORY", os.path.join(os.getcwd(), ".docker-publish-prepared"))
    os.makedirs(directory, exist_ok=True)
    write_text(os.path.join(directory, "normalized.json"), f"{stable_json(prepared.normalized)}\n")
    _output("matrix", stable_json(prepared.matrix))
    _output("deployment-id", prepared.deployment_id)
    _output("tag", prepared.tag)
    _output("source-repository", prepared.source_repository)
    _output("source-commit", prepared.source_commit)
    _output("build-reference", prepared.build_reference)
    _output("retention-days", prepared.retention_days)


def _component_command() -> None:
    result = create_component_result(
        component=_required("COMPONENT"), image=_required("IMAGE"), digest=os.environ.get("DIGEST", ""), tag=_required("TAG"),
        platforms=os.environ.get("PLATFORMS"), scan_enabled=_enabled("SCAN_IMAGES"), sbom_enabled=_enabled("GENERATE_SBOM"),
        provenance_enabled=_enabled("GENERATE_PROVENANCE"),
    )
    directory = _required("RESULT_DIRECTORY")
    os.makedirs(directory, exist_ok=True)
    write_text(os.path.join(directory, f"{result['component']}.json"), f"{stable_json(result)}\n")


def _aggregate_command() -> None:
    result_directory = _required("RESULT_DIRECTORY")
    names = sorted(name for name in os.listdir(result_directory) if name.endswith(".json"))
    release = aggregate_release(
        normalized=read_text(os.path.join(_required("PREPARED_DIRECTORY"), "normalized.json")),
        results=[read_text(os.path.join(result_directory, name)) for name in names],
        deployment_id=_required("DEPLOYMENT_ID"), source_repository=_required("SOURCE_REPOSITORY"),
        source_commit=_required("SOURCE_COMMIT"), build_reference=_required("BUILD_REFERENCE"),
        created_at=os.environ.get("CREATED_AT"), scan_images=_enabled("SCAN_IMAGES"),
        generate_sbom=_enabled("GENERATE_SBOM"), generate_provenance=_enabled("GENERATE_PROVENANCE"),
    )
    manifest_directory = _required("MANIFEST_DIRECTORY")
    os.makedirs(manifest_directory, exist_ok=True)
    write_text(os.path.join(manifest_directory, "deployment-manifest.json"), f"{release.manifest_json}\n")
    _output("manifest-json", release.manifest_json)
    _output("published-images", release.published_images)
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        write_text(summary, release_summary(release.manifest), append=True)


_COMMANDS = {
    "prepare": _prepare_command,
    "check-credentials": lambda: check_package_credentials(os.environ),
    "component": _component_command,
    "aggregate": _aggregate_command,
}


def main(argv: list[str]) -> int:
    configure_stdio()
    try:
        command = _COMMANDS.get(argv[0]) if argv else None
        if command is None:
            raise ValueError("usage: docker_publish.py <prepare|check-credentials|component|aggregate>")
        command()
        return 0
    except Exception as error:  # noqa: BLE001 - report one line, never a traceback
        print(f"docker-publish: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
