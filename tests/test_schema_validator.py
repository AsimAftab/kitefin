from __future__ import annotations

import pytest

from kitefin.exceptions import SchemaValidationError
from kitefin.schema_validator import (
    order_result_properties,
    validate_output_schema,
    validate_result_against_schema,
)


def test_valid_schema_and_result_pass() -> None:
    schema = {
        "type": "object",
        "properties": {
            "products": {
                "type": "array",
                "minItems": 1,
                "items": {
                    "type": "object",
                    "properties": {
                        "name": {"type": "string"},
                        "release_date": {"type": "string", "format": "date", "nullable": True},
                        "price": {"type": "number", "minimum": 0, "maximum": 10000, "nullable": True},
                    },
                    "required": ["name"],
                    "propertyOrdering": ["name", "release_date", "price"],
                },
            }
        },
        "required": ["products"],
    }
    validate_output_schema(schema)

    data = {
        "products": [
            {"price": 299.99, "release_date": "2026-10-01", "name": "Kitefin Pro Sensor"},
        ]
    }
    valid, errors = validate_result_against_schema(data, schema)
    assert valid is True
    assert errors == []

    ordered = order_result_properties(data, schema)
    assert list(ordered["products"][0].keys()) == ["name", "release_date", "price"]


@pytest.mark.parametrize(
    "bad_schema,expected_fragment",
    [
        ({"type": "array", "items": {"type": "string"}}, 'must be "object"'),
        ({"anyOf": [{"type": "object"}]}, 'top-level "anyOf"'),
        ({"type": "object", "additionalProperties": False}, "additionalProperties"),
        ({"type": "object", "properties": {"a": {"oneOf": [{"type": "string"}]}}}, "oneOf"),
        ({"type": "object", "properties": {"a": {"type": ["string", "null"]}}}, "type arrays"),
        ({"type": "object", "properties": {"a": {"type": "integer", "enum": ["1"]}}}, '"enum" requires type "string"'),
        ({"type": "object", "properties": {"a": {"type": "string"}}, "required": ["missing"]}, 'not declared in "properties"'),
    ],
)
def test_invalid_schemas_rejected(bad_schema: dict, expected_fragment: str) -> None:
    with pytest.raises(SchemaValidationError) as exc_info:
        validate_output_schema(bad_schema)
    assert expected_fragment in str(exc_info.value)


def test_result_validation_catches_type_and_format_errors() -> None:
    schema = {
        "type": "object",
        "properties": {
            "count": {"type": "integer", "minimum": 1},
            "due": {"type": "string", "format": "date"},
        },
        "required": ["count", "due"],
    }
    valid, errors = validate_result_against_schema({"count": 0, "due": "not-a-date"}, schema)
    assert valid is False
    assert len(errors) == 2
