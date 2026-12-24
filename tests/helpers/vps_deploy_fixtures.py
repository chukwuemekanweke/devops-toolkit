from __future__ import annotations

from typing import Any

repository = "example/backend"
commit = "0123456789abcdef0123456789abcdef01234567"


def digest(char: str) -> str:
    return f"sha256:{char * 64}"


def manifest_object(**overrides: Any) -> dict[str, Any]:
    return {
        "schema_version": "1.0",
        "deployment_id": commit,
        "source_repository": repository,
        "source_commit": commit,
        "build_reference": f"https://github.com/{repository}/actions/runs/1",
        "created_at": "2026-11-21T12:00:00.000Z",
        "components": [
            {"name": "webapi", "image": "docker.io/example/backend-webapi", "digest": digest("a")},
            {"name": "migrator", "image": "docker.io/example/backend-migrator", "digest": digest("b")},
        ],
        **overrides,
    }


def workflow() -> dict[str, str]:
    return {
        "repository": repository, "ref": f"{repository}/.github/workflows/ci.yml@refs/heads/main", "sha": commit, "runId": "42", "runAttempt": "1",
        "actor": "octocat", "eventName": "push", "toolkitRepository": "example/devops-toolkit", "toolkitSha": commit,
        "runUrl": f"https://github.com/{repository}/actions/runs/42",
    }


def request_object(**overrides: Any) -> dict[str, Any]:
    return {
        "version": 1,
        "environment": "production",
        "deploymentId": commit,
        "stackName": "example-backend-production",
        "remoteDeploymentPath": "/srv/example-backend/production",
        "composeFiles": [{"path": "deploy/compose.yml", "content": "services: {}\n"}],
        "componentServiceMap": {"migrator": "database-migrator"},
        "migrationService": "database-migrator",
        "migrationTimeoutSeconds": 600,
        "healthServices": [],
        "healthChecks": [{"name": "api", "url": "http://127.0.0.1:8080/health"}],
        "healthTimeoutSeconds": 300,
        "rollbackOnHealthFailure": True,
        "workflow": workflow(),
        **overrides,
    }
