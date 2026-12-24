from __future__ import annotations

import os
import re
from typing import Any

from toolkit_common import is_record

from .validation_error import ValidationError

_FULL_SHA = re.compile(r"[0-9a-f]{40}")
_INPUT_INTERPOLATION = re.compile(r"\$\{\{\s*inputs\.")


class WorkflowSecurityValidator:
    def validate(self, path: str, workflow: dict[str, Any]) -> None:
        file_name = os.path.basename(path)
        triggers = workflow.get("on")
        if triggers == "pull_request_target" or (isinstance(triggers, (dict, list)) and "pull_request_target" in triggers):
            raise ValidationError(f"{file_name}: pull_request_target is prohibited")
        if "permissions" not in workflow:
            raise ValidationError(f"{file_name}: declare top-level least-privilege permissions")
        _reject_secrets_inherit(file_name, workflow)
        jobs = workflow.get("jobs")
        for job_name, job in (jobs.items() if is_record(jobs) else ()):
            if not is_record(job):
                continue
            _validate_node(file_name, job_name, job)
            steps = job.get("steps")
            for step in steps if isinstance(steps, list) else ():
                if is_record(step):
                    _validate_node(file_name, job_name, step)


def _validate_node(file_name: str, job_name: str, node: dict[str, Any]) -> None:
    uses = node.get("uses")
    if isinstance(uses, str) and not uses.startswith("./"):
        _, separator, reference = uses.rpartition("@")
        if not separator or not _FULL_SHA.fullmatch(reference):
            raise ValidationError(f"{file_name}:{job_name}: third-party action '{uses}' is not pinned to a full SHA")
    run = node.get("run")
    if isinstance(run, str) and _INPUT_INTERPOLATION.search(run):
        raise ValidationError(f"{file_name}:{job_name}: do not interpolate workflow inputs directly into run scripts")


def _reject_secrets_inherit(file_name: str, value: Any) -> None:
    if isinstance(value, list):
        for item in value:
            _reject_secrets_inherit(file_name, item)
    elif isinstance(value, dict):
        for key, child in value.items():
            if key == "secrets" and child == "inherit":
                raise ValidationError(f"{file_name}: secrets: inherit is prohibited")
            _reject_secrets_inherit(file_name, child)
