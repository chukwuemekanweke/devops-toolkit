"""Strict YAML 1.2 (core schema) loading on top of PyYAML.

PyYAML implements YAML 1.1, where `on`, `yes` and `22:22` are not strings. Only
its scanner and composer are used here: scalars are resolved with the YAML 1.2
core schema, duplicate keys are errors, merge keys are applied, and unknown
application tags (such as Compose's `!reset`) resolve to the underlying value.
Nothing is ever constructed as a Python object other than plain data.
"""

from __future__ import annotations

import re
from typing import Any

import yaml

_MAX_EXPANDED_NODES = 1_000_000
_NULL = "tag:yaml.org,2002:null"
_BOOL = "tag:yaml.org,2002:bool"
_INT = "tag:yaml.org,2002:int"
_FLOAT = "tag:yaml.org,2002:float"


class StrictYamlError(ValueError):
    """The text is not acceptable YAML."""


class _CoreSchemaLoader(yaml.SafeLoader):
    yaml_implicit_resolvers: dict[Any, Any] = {}


for _tag, _pattern in (
    (_NULL, r"(?:~|null|Null|NULL|)\Z"),
    (_BOOL, r"(?:true|True|TRUE|false|False|FALSE)\Z"),
    (_INT, r"(?:0o[0-7]+|0x[0-9a-fA-F]+|[-+]?[0-9]+)\Z"),
    (_FLOAT, r"(?:[-+]?(?:\.[0-9]+|[0-9]+(?:\.[0-9]*)?)(?:[eE][-+]?[0-9]+)?|[-+]?\.(?:inf|Inf|INF)|\.(?:nan|NaN|NAN))\Z"),
):
    _CoreSchemaLoader.add_implicit_resolver(_tag, re.compile(_pattern), None)


def load_yaml_strict(text: str) -> Any:
    try:
        loader = _CoreSchemaLoader(text)
        try:
            root = loader.get_single_node()
        finally:
            loader.dispose()
        return None if root is None else _Converter().convert(root)
    except yaml.YAMLError as error:
        raise StrictYamlError(" ".join(str(error).split())) from None
    except RecursionError:
        raise StrictYamlError("document is nested too deeply") from None


class _Converter:
    def __init__(self) -> None:
        self._active: set[int] = set()
        self._done: dict[int, tuple[Any, int]] = {}
        self._size = 0

    def convert(self, node: yaml.Node) -> Any:
        return self._visit(node)[0]

    def _visit(self, node: yaml.Node) -> tuple[Any, int]:
        """Return the value and its fully expanded size, so nested aliases cannot explode later."""
        identity = id(node)
        if identity in self._done:
            return self._done[identity]
        if identity in self._active:
            raise StrictYamlError("document contains a recursive alias")
        self._active.add(identity)
        if isinstance(node, yaml.ScalarNode):
            result = (_scalar(node), 1)
        elif isinstance(node, yaml.SequenceNode):
            items = [self._visit(child) for child in node.value]
            result = ([value for value, _ in items], 1 + sum(size for _, size in items))
        else:
            result = self._mapping(node)
        if result[1] > _MAX_EXPANDED_NODES:
            raise StrictYamlError("document expands to too many nodes")
        self._active.discard(identity)
        self._done[identity] = result
        return result

    def _mapping(self, node: yaml.Node) -> tuple[dict[str, Any], int]:
        own: dict[str, Any] = {}
        merged: dict[str, Any] = {}
        size = 1
        seen: set[str] = set()
        for key_node, value_node in node.value:
            line = key_node.start_mark.line + 1
            if not isinstance(key_node, yaml.ScalarNode):
                raise StrictYamlError(f"mapping keys must be scalars (line {line})")
            key = key_node.value
            if key in seen:
                raise StrictYamlError(f"duplicate mapping key '{key}' (line {line})")
            seen.add(key)
            value, value_size = self._visit(value_node)
            size += 1 + value_size
            if key == "<<" and key_node.style is None:
                sources = value if isinstance(value, list) else [value]
                if not all(isinstance(source, dict) for source in sources):
                    raise StrictYamlError(f"merge key must reference mappings (line {line})")
                for source in sources:
                    for name, item in source.items():
                        merged.setdefault(name, item)
            else:
                own[key] = value
        return {**merged, **own}, size


def _scalar(node: yaml.ScalarNode) -> Any:
    text = node.value
    try:
        if node.tag == _NULL:
            return None
        if node.tag == _BOOL:
            if text.lower() not in ("true", "false"):
                raise ValueError(text)
            return text.lower() == "true"
        if node.tag == _INT:
            base = {"0o": 8, "0x": 16}.get(text[:2], 10)
            return int(text[2:] if base != 10 else text, base)
        if node.tag == _FLOAT:
            return float(text.replace(".inf", "inf").replace(".Inf", "inf").replace(".INF", "inf").replace(".nan", "nan").replace(".NaN", "nan").replace(".NAN", "nan"))
    except ValueError:
        raise StrictYamlError(f"invalid {node.tag.rsplit(':', 1)[-1]} value (line {node.start_mark.line + 1})") from None
    return text
