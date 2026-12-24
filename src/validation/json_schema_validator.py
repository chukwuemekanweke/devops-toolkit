from __future__ import annotations

from collections import Counter
from typing import Any

from jsonschema import Draft202012Validator, FormatChecker, SchemaError

from toolkit_common import DuplicateKeyError, StrictJsonError, is_record, parse_json_strict, read_text

from .validation_error import ValidationError

# Keywords the checked-in schemas may use. JSON Schema ignores unknown keywords,
# so a misspelled constraint would otherwise silently validate nothing.
_KEYWORDS = frozenset((
    "$defs", "$id", "$ref", "$schema", "additionalProperties", "allOf", "anyOf", "const", "default", "description", "enum", "examples",
    "exclusiveMaximum", "exclusiveMinimum", "format", "if", "then", "else", "items", "maxItems", "maxLength", "maxProperties", "maximum",
    "minItems", "minLength", "minProperties", "minimum", "multipleOf", "not", "oneOf", "pattern", "patternProperties", "prefixItems",
    "properties", "propertyNames", "required", "title", "type", "uniqueItems",
))
_SCHEMA_MAPS = ("$defs", "patternProperties", "properties")
_SCHEMA_LISTS = ("allOf", "anyOf", "oneOf", "prefixItems")
_SCHEMA_VALUES = ("additionalProperties", "else", "if", "items", "not", "propertyNames", "then")


class JsonSchemaValidator:
    def parse_document(self, path: str) -> Any:
        try:
            return parse_json_strict(read_text(path), "document")
        except DuplicateKeyError as error:
            raise ValidationError(f"{path}: duplicate JSON property '{error.key}'") from error
        except StrictJsonError as error:
            raise ValidationError(f"{path}: invalid JSON: {error}") from error

    def validate_document(self, document_path: str, schema_path: str) -> None:
        document = self.parse_document(document_path)
        schema = self.parse_document(schema_path)
        if not is_record(schema):
            raise ValidationError(f"{schema_path}: JSON Schema root must be an object")
        try:
            Draft202012Validator.check_schema(schema)
        except SchemaError as error:
            raise ValidationError(f"{schema_path}: invalid JSON Schema: {error.message}") from error
        _check_keywords(schema, schema_path, "$")
        validator = Draft202012Validator(schema, format_checker=FormatChecker())
        errors = sorted(validator.iter_errors(document), key=lambda error: error.json_path)
        if errors:
            details = "; ".join(f"{error.json_path}: {error.message}" for error in errors)
            raise ValidationError(f"{document_path}: schema validation failed: {details}")
        _validate_unique_components(document_path, document)


def _check_keywords(schema: Any, path: str, location: str) -> None:
    if not is_record(schema):  # boolean schemas have no keywords
        return
    unknown = sorted(set(schema) - _KEYWORDS)
    if unknown:
        raise ValidationError(f"{path}: invalid JSON Schema: unknown keyword(s) {', '.join(unknown)} at {location}")
    if "format" in schema and schema["format"] not in FormatChecker.checkers:
        raise ValidationError(f"{path}: invalid JSON Schema: format '{schema['format']}' cannot be checked at {location}")
    for keyword in _SCHEMA_MAPS:
        for name, child in schema.get(keyword, {}).items():
            _check_keywords(child, path, f"{location}.{keyword}.{name}")
    for keyword in _SCHEMA_LISTS:
        for index, child in enumerate(schema.get(keyword, [])):
            _check_keywords(child, path, f"{location}.{keyword}[{index}]")
    for keyword in _SCHEMA_VALUES:
        if keyword in schema:
            _check_keywords(schema[keyword], path, f"{location}.{keyword}")


def _validate_unique_components(path: str, document: Any) -> None:
    """Component identity is unique across a document, which JSON Schema cannot express."""
    if not is_record(document):
        return
    for collection, identity in (("images", "component"), ("components", "name")):
        items = document.get(collection)
        if not isinstance(items, list):
            continue
        names = Counter(item[identity] for item in items if is_record(item) and isinstance(item.get(identity), str))
        duplicates = sorted(name for name, count in names.items() if count > 1)
        if duplicates:
            raise ValidationError(f"{path}: duplicate {identity} values: {', '.join(duplicates)}")
        return
