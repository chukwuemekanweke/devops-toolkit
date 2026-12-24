from __future__ import annotations

from typing import Any

from strict_yaml import StrictYamlError, load_yaml_strict
from toolkit_common import is_record, read_text

from .validation_error import ValidationError


class YamlValidator:
    """Loads YAML with the same strict YAML 1.2 rules the deployment host applies."""

    def load(self, path: str) -> dict[str, Any]:
        return self.parse(read_text(path), path)

    def parse(self, source: str, source_name: str = "<yaml>") -> dict[str, Any]:
        try:
            value = load_yaml_strict(source)
        except StrictYamlError as error:
            raise ValidationError(f"{source_name}: invalid YAML: {error}") from error
        if not is_record(value):
            raise ValidationError(f"{source_name}: YAML root must be a mapping")
        return dict(value)
