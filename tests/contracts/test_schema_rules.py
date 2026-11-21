"""House rules every contract must follow; they guard the untrusted-input and portability rules."""

import json
import re
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from a2a_mesh.contracts import BASE_URI

CONTRACTS = Path(__file__).resolve().parents[2] / "contracts"
SCHEMAS = sorted(CONTRACTS.glob("*.schema.json"))
FILES = {path.name for path in SCHEMAS}

SCHEMA_MAPS = ("properties", "$defs", "patternProperties")
SCHEMA_VALUES = ("items", "additionalProperties", "not", "propertyNames", "contains")
SCHEMA_LISTS = ("allOf", "anyOf", "oneOf", "prefixItems")
CONDITIONALS = ("if", "then", "else")


def _subschemas(node: Any, *, conditional: bool = False) -> Iterator[tuple[dict[str, Any], bool]]:
    """Yield every subschema, flagging those under if/then/else (they only add constraints)."""
    if not isinstance(node, dict):
        return
    yield node, conditional
    for key in SCHEMA_MAPS:
        for child in node.get(key, {}).values():
            yield from _subschemas(child, conditional=conditional)
    for key in SCHEMA_VALUES:
        yield from _subschemas(node.get(key), conditional=conditional)
    for key in SCHEMA_LISTS:
        for child in node.get(key, []):
            yield from _subschemas(child, conditional=conditional)
    for key in CONDITIONALS:
        yield from _subschemas(node.get(key), conditional=True)


def _schema(path: Path) -> dict[str, Any]:
    schema = json.loads(path.read_text(encoding="utf-8"))
    assert isinstance(schema, dict)
    return schema


@pytest.mark.parametrize("path", SCHEMAS, ids=lambda path: path.name)
def test_schema_declares_draft_2020_12_and_its_own_id(path: Path) -> None:
    schema = _schema(path)

    assert schema["$schema"] == "https://json-schema.org/draft/2020-12/schema"
    assert schema["$id"] == BASE_URI + path.name
    assert re.fullmatch(r"[a-z0-9-]+\.v[1-9][0-9]*\.schema\.json", path.name)


@pytest.mark.parametrize("path", SCHEMAS, ids=lambda path: path.name)
def test_objects_are_closed_and_numbers_strings_and_arrays_bounded(path: Path) -> None:
    for node, conditional in _subschemas(_schema(path)):
        declared = node.get("type", [])
        types = {declared} if isinstance(declared, str) else set(declared)
        if any(key in node for key in ("maxLength", "maxItems", "maxProperties", "maximum")):
            assert types, f"bounds without a type: {node}"
        if "properties" in node and not conditional:
            assert node.get("additionalProperties") is False, node
        if "object" in types and node.get("additionalProperties") is not False:
            assert "maxProperties" in node, node
        if "string" in types:
            assert "maxLength" in node, node
        if "array" in types:
            assert "maxItems" in node, node
        if types & {"integer", "number"}:
            assert "maximum" in node, node
            assert "minimum" in node or "exclusiveMinimum" in node, node


@pytest.mark.parametrize("path", SCHEMAS, ids=lambda path: path.name)
def test_patterns_are_fully_anchored_once(path: Path) -> None:
    for node, _ in _subschemas(_schema(path)):
        pattern = node.get("pattern")
        if pattern is not None:
            assert pattern.startswith("^"), pattern
            assert pattern.endswith("$"), pattern
            assert pattern.count("$") == 1, pattern


@pytest.mark.parametrize("path", SCHEMAS, ids=lambda path: path.name)
def test_refs_stay_inside_the_contracts_directory(path: Path) -> None:
    for node, _ in _subschemas(_schema(path)):
        ref = node.get("$ref")
        if ref is not None:
            target = ref.split("#", 1)[0]
            assert target == "" or target in FILES, ref
