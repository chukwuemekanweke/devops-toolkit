from __future__ import annotations

import json
from pathlib import Path

import pytest
from helpers.support import ROOT, write_file

from validation.json_schema_validator import JsonSchemaValidator
from validation.repository_validator import RepositoryValidator, find_secret_signatures
from validation.validation_error import ValidationError
from validation.workflow_contract_validator import WorkflowContractValidator
from validation.workflow_security_validator import WorkflowSecurityValidator
from validation.yaml_validator import YamlValidator

SCHEMAS = ROOT / "docs" / "schemas"
EXAMPLES = ROOT / "examples"
JSON = JsonSchemaValidator()
YAML = YamlValidator()

# --- JSON Schema ---------------------------------------------------------------


@pytest.mark.parametrize("contract", ["docker-images", "deployment-manifest"])
def test_accepts_valid_and_rejects_invalid_fixtures(contract: str) -> None:
    fixtures, schema = ROOT / "tests" / "fixtures" / contract, str(SCHEMAS / f"{contract}.schema.json")
    valid, invalid = sorted((fixtures / "valid").glob("*.json")), sorted((fixtures / "invalid").glob("*.json"))
    assert valid and invalid
    for path in valid:
        JSON.validate_document(str(path), schema)
    for path in invalid:
        with pytest.raises(ValidationError):
            JSON.validate_document(str(path), schema)
            pytest.fail(f"{path.name} was accepted")


@pytest.mark.parametrize(("document", "schema"), [
    ("runtime-secrets/example-backend-prd-webapi.instance.json", "runtime-secrets-instance"),
    ("runtime-secrets/example-backend-webapi.keys.json", "runtime-secrets-key-manifest"),
    ("dotnet/vps-deploy-stack.json", "vps-deploy-stack"),
    ("nextjs/vps-deploy-stack.json", "vps-deploy-stack"),
])
def test_accepts_the_example_host_documents(document: str, schema: str) -> None:
    JSON.validate_document(str(EXAMPLES / document), str(SCHEMAS / f"{schema}.schema.json"))


def test_rejects_host_stack_registries_with_unknown_fields(tmp_path: Path) -> None:
    document = json.loads((EXAMPLES / "nextjs" / "vps-deploy-stack.json").read_text(encoding="utf-8"))
    path = write_file(tmp_path, "stack.json", json.dumps({**document, "command": "id"}))
    with pytest.raises(ValidationError, match="(?i)additional"):
        JSON.validate_document(str(path), str(SCHEMAS / "vps-deploy-stack.schema.json"))


@pytest.mark.parametrize(("example", "count"), [("dotnet", 4), ("nextjs", 3)])
def test_preserves_the_reference_topologies(example: str, count: int) -> None:
    path = str(EXAMPLES / example / "docker-images.json")
    JSON.validate_document(path, str(SCHEMAS / "docker-images.schema.json"))
    assert len(JSON.parse_document(path)["images"]) == count


@pytest.mark.parametrize(("text", "message"), [
    ('{"outer":{"value":1,"value":2}}', "duplicate JSON property 'value'"),
    ('{"value":', "invalid JSON"),
])
def test_rejects_ambiguous_and_malformed_json(tmp_path: Path, text: str, message: str) -> None:
    with pytest.raises(ValidationError, match=message):
        JSON.parse_document(str(write_file(tmp_path, "document.json", text)))


@pytest.mark.parametrize("schema", [
    {"type": "object", "additionalPropertees": False},
    {"properties": {"a": {"maxLenght": 1}}},
    {"$defs": {"a": {"anyOf": [{"patern": "x"}]}}},
    {"properties": {"a": {"format": "no-such-format"}}},
    {"type": "no-such-type"},
])
def test_rejects_schemas_whose_constraints_would_be_ignored(tmp_path: Path, schema: object) -> None:
    document = write_file(tmp_path, "document.json", "{}")
    with pytest.raises(ValidationError, match="invalid JSON Schema"):
        JSON.validate_document(str(document), str(write_file(tmp_path, "schema.json", json.dumps(schema))))


# --- YAML ----------------------------------------------------------------------


def test_preserves_actions_trigger_keys_and_yaml_1_2_booleans() -> None:
    assert YAML.parse("on: workflow_dispatch\nenabled: true\nlegacy: yes\n") == {"on": "workflow_dispatch", "enabled": True, "legacy": "yes"}


@pytest.mark.parametrize(("source", "message"), [
    ("jobs: {}\njobs: {}\n", "(?i)duplicate"),
    ("jobs: [\n", "invalid YAML"),
    ("- item\n", "root must be a mapping"),
])
def test_rejects_duplicate_keys_malformed_documents_and_other_roots(source: str, message: str) -> None:
    with pytest.raises(ValidationError, match=message):
        YAML.parse(source, "sample.yml")


# --- workflow contract ---------------------------------------------------------

CONTRACT = """## `sample.yml`

### Inputs

| Name | Type | Required | Default | Meaning |
| --- | --- | --- | --- | --- |
| `name` | string | yes | — | Example name |
| `enabled` | boolean | no | `true` | Example switch |

### Secrets

| Name | Required | Purpose |
| --- | --- | --- |
| `token` | yes | Example token |

### Permissions

Minimum: `contents: read`.

### Outputs

| Name | Value |
| --- | --- |
| `result` | Example result |
"""

MATCHING_WORKFLOW = """on:
  workflow_call:
    inputs:
      name:
        type: string
        required: true
      enabled:
        type: boolean
        default: true
    secrets:
      token:
        required: true
    outputs:
      result:
        value: value
permissions:
  contents: read
jobs: {}
"""


def validate_contract(source: str, name: str = "sample.yml") -> None:
    WorkflowContractValidator().validate(name, YAML.parse(source), CONTRACT)


def test_accepts_an_interface_matching_the_authoritative_markdown() -> None:
    validate_contract(MATCHING_WORKFLOW)


@pytest.mark.parametrize(("old", "new", "message"), [
    ("default: true", "default: false", "default differs"),
    ("type: boolean", "type: string", "type/required metadata differs"),
    ("      name:\n", "      renamed:\n", "inputs differ"),
    ("      token:\n        required: true", "      token:\n        required: false", "required flag differs"),
    ("      result:\n", "      renamed:\n", "outputs differ"),
    ("  contents: read", "  contents: write", "permissions differ"),
    ("permissions:\n  contents: read", "permissions: {}", "minimum permissions"),
])
def test_rejects_contract_drift(old: str, new: str, message: str) -> None:
    assert old in MATCHING_WORKFLOW
    with pytest.raises(ValidationError, match=message):
        validate_contract(MATCHING_WORKFLOW.replace(old, new))


def test_ignores_maintenance_workflows_without_workflow_call() -> None:
    validate_contract("on: workflow_dispatch\npermissions: {}\njobs: {}\n", "validate.yml")


def test_parses_the_authoritative_repository_contract() -> None:
    document = (ROOT / "docs" / "workflow-contracts.md").read_text(encoding="utf-8")
    parsed = WorkflowContractValidator().parse_contract(document, "docker-publish.yml")
    assert (parsed.inputs["deployment-id"].type, parsed.inputs["deployment-id"].required) == ("string", True)
    assert parsed.secrets["registry-token"] is True
    assert "manifest-json" in parsed.outputs
    assert "contents:read" in parsed.minimum_permissions


# --- workflow security ---------------------------------------------------------

STEP = "on: workflow_dispatch\npermissions: {}\njobs:\n  test:\n    runs-on: ubuntu-latest\n    steps:\n      - "
PIN = "0123456789012345678901234567890123456789"


@pytest.mark.parametrize(("source", "message"), [
    (f"{STEP}uses: actions/checkout@v4\n", "not pinned to a full SHA"),
    (f"on: workflow_dispatch\npermissions: {{}}\njobs:\n  test:\n    uses: owner/repo/.github/workflows/test.yml@{PIN}\n    secrets: inherit\n",
     "secrets: inherit is prohibited"),
    ("on:\n  pull_request_target:\npermissions: {}\njobs: {}\n", "pull_request_target is prohibited"),
    ("on: pull_request_target\npermissions: {}\njobs: {}\n", "pull_request_target is prohibited"),
    ("on: [push, pull_request_target]\npermissions: {}\njobs: {}\n", "pull_request_target is prohibited"),
    ("on: workflow_dispatch\njobs: {}\n", "least-privilege permissions"),
    (f"{STEP}run: echo '${{{{ inputs.value }}}}'\n", "do not interpolate workflow inputs"),
], ids=["unpinned action", "inherited secrets", "privileged trigger", "string trigger", "list trigger", "permissions", "interpolation"])
def test_rejects_insecure_workflows(source: str, message: str) -> None:
    with pytest.raises(ValidationError, match=message):
        WorkflowSecurityValidator().validate("sample.yml", YAML.parse(source))


def test_accepts_sha_pinned_and_local_actions() -> None:
    WorkflowSecurityValidator().validate("sample.yml", YAML.parse(f"{STEP}uses: actions/checkout@{PIN}\n      - uses: ./actions/local\n"))


# --- repository ----------------------------------------------------------------


def test_validates_the_repository() -> None:
    assert RepositoryValidator().validate(str(ROOT)) == []


def test_finds_representative_committed_secret_signatures() -> None:
    # Assembled at run time so this file does not itself look like a leaked credential.
    assert find_secret_signatures("_".join(("ghp", "a" * 24))) == ["GitHub token"]
    assert find_secret_signatures("AKIA" + "A" * 16) == ["AWS access key"]
    assert find_secret_signatures(" ".join(("-----BEGIN", "PRIVATE KEY-----"))) == ["private key"]
