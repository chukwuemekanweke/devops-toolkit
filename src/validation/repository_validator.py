from __future__ import annotations

import os
import re
from collections.abc import Callable, Iterator
from functools import partial
from typing import Any

from toolkit_common import is_record, posix_relative, read_text

from .json_schema_validator import JsonSchemaValidator
from .validation_error import ValidationError
from .workflow_contract_validator import WorkflowContractValidator
from .workflow_security_validator import WorkflowSecurityValidator
from .yaml_validator import YamlValidator

_PLANNED_WORKFLOWS = (
    "grafana-dashboard-sync.yml",
    "dotnet-ci.yml", "nextjs-ci.yml", "docker-publish.yml", "vps-deploy.yml", "release-config-check.yml", "vps-rollback.yml",
)
_SCAN_EXTENSIONS = (".md", ".py", ".toml", ".in", ".json", ".yml", ".yaml", ".txt", ".service", ".mount", ".sudoers", ".sh")
_EXCLUDED_DIRECTORIES = (".git", ".mypy_cache", ".pytest_cache", ".venv", "__pycache__", "coverage", "dist", "node_modules")
_SECRET_PATTERNS = (
    ("private key", re.compile(r"-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----")),
    ("GitHub token", re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{20,}\b|\bgithub_pat_[A-Za-z0-9_]{20,}\b", re.ASCII)),
    ("AWS access key", re.compile(r"\b(?:AKIA|ASIA)[A-Z0-9]{16}\b", re.ASCII)),
)
# (document, schema) pairs, relative to examples/ and docs/schemas/.
_EXAMPLE_DOCUMENTS = (
    ("dotnet/docker-images.json", "docker-images.schema.json"),
    ("nextjs/docker-images.json", "docker-images.schema.json"),
    ("runtime-secrets/example-backend-prd-webapi.instance.json", "runtime-secrets-instance.schema.json"),
    ("runtime-secrets/example-backend-webapi.keys.json", "runtime-secrets-key-manifest.schema.json"),
    ("dotnet/vps-deploy-stack.json", "vps-deploy-stack.schema.json"),
    ("nextjs/vps-deploy-stack.json", "vps-deploy-stack.schema.json"),
    ("dotnet/vps-deploy-config.json", "vps-deploy-config.schema.json"),
    ("nextjs/vps-deploy-config.json", "vps-deploy-config.schema.json"),
)


class RepositoryValidator:
    def __init__(self) -> None:
        self._yaml = YamlValidator()
        self._json = JsonSchemaValidator()
        self._contract = WorkflowContractValidator()
        self._security = WorkflowSecurityValidator()

    def validate(self, repository_root: str) -> list[str]:
        """Return every violation instead of stopping at the first one."""
        errors: list[str] = []
        files = sorted(_enumerate_files(repository_root))
        yaml_paths = [path for path in files if path.lower().endswith((".yml", ".yaml"))]
        workflows_path = os.path.join(repository_root, ".github", "workflows")
        workflows: dict[str, dict[str, Any]] = {}

        def check_yaml(path: str) -> None:
            document = self._yaml.load(path)
            if os.path.dirname(path) == workflows_path:
                workflows[path] = document
                self._security.validate(path, document)

        for path in yaml_paths:
            _capture(errors, partial(check_yaml, path))

        contracts = read_text(os.path.join(repository_root, "docs", "workflow-contracts.md"))
        for path, workflow in workflows.items():
            _capture(errors, partial(self._contract.validate, path, workflow, contracts))
            triggers = workflow.get("on")
            callable_workflow = is_record(triggers) and is_record(triggers.get("workflow_call"))
            if os.path.basename(path) in _PLANNED_WORKFLOWS and not callable_workflow:
                errors.append(f"{os.path.basename(path)}: planned capability exists without a workflow_call contract")

        for document, schema in _EXAMPLE_DOCUMENTS:
            document_path = os.path.join(repository_root, "examples", *document.split("/"))
            schema_path = os.path.join(repository_root, "docs", "schemas", schema)
            _capture(errors, partial(self._json.validate_document, document_path, schema_path))

        for path in files:
            if path.lower().endswith(_SCAN_EXTENSIONS):
                errors += [
                    f"{posix_relative(repository_root, path)}: possible committed {label}" for label in find_secret_signatures(read_text(path))
                ]

        if not errors:
            print(
                f"Validated {len(workflows)} workflow(s), {len(yaml_paths)} YAML file(s), "
                "documented contracts, schemas, and security policy."
            )
        return errors


def find_repository_root(start_path: str) -> str:
    current = os.path.abspath(start_path)
    if os.path.isfile(current):
        current = os.path.dirname(current)
    while True:
        if os.path.exists(os.path.join(current, "AGENTS.md")) and os.path.exists(os.path.join(current, "docs", "workflow-contracts.md")):
            return current
        parent = os.path.dirname(current)
        if parent == current:
            raise ValidationError(f"Could not locate repository root from {start_path}")
        current = parent


def find_secret_signatures(text: str) -> list[str]:
    return [label for label, pattern in _SECRET_PATTERNS if pattern.search(text)]


def _enumerate_files(root: str) -> Iterator[str]:
    for directory, directories, names in os.walk(root):
        directories[:] = [name for name in directories if name not in _EXCLUDED_DIRECTORIES]
        for name in names:
            path = os.path.join(directory, name)
            if not os.path.islink(path):
                yield path


def _capture(errors: list[str], action: Callable[[], object]) -> None:
    try:
        action()
    except Exception as error:  # noqa: BLE001 - report every problem in one run
        errors.append(str(error) or type(error).__name__)
