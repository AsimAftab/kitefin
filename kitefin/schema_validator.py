from __future__ import annotations

from datetime import date, datetime, time as dt_time
import json
import re
from typing import Any

from kitefin.exceptions import SchemaValidationError

ALLOWED_KEYWORDS = frozenset(
    {
        "anyOf",
        "enum",
        "format",
        "items",
        "maxItems",
        "maximum",
        "minItems",
        "minimum",
        "nullable",
        "properties",
        "propertyOrdering",
        "required",
        "type",
    }
)
SUPPORTED_TYPES = frozenset({"object", "array", "string", "number", "integer", "boolean"})
SUPPORTED_FORMATS = frozenset({"date", "date-time", "duration", "time"})
MAX_SCHEMA_BYTES = 65_536
MAX_NESTING_DEPTH = 10
DURATION_PATTERN = re.compile(
    r"^P(?=\d|T\d)(?:\d+Y)?(?:\d+M)?(?:\d+W)?(?:\d+D)?(?:T(?:\d+H)?(?:\d+M)?(?:\d+(?:\.\d+)?S)?)?$"
)


def validate_output_schema(schema: dict[str, Any]) -> None:
    """Validate an output_schema against the supported structured-output subset."""
    if not isinstance(schema, dict):
        raise SchemaValidationError("output_schema must be a JSON object")

    encoded = json.dumps(schema, ensure_ascii=False).encode("utf-8")
    if len(encoded) > MAX_SCHEMA_BYTES:
        raise SchemaValidationError(f"output_schema exceeds maximum size of {MAX_SCHEMA_BYTES} bytes")

    if "anyOf" in schema:
        raise SchemaValidationError(
            'output_schema top-level "anyOf" is not supported at #. Top-level schema must declare "type": "object".'
        )
    if "type" in schema and schema["type"] != "object":
        raise SchemaValidationError('output_schema top-level "type" must be "object" at #.')

    _validate_node(schema, path="#", depth=1, in_any_of=False)


def _validate_node(node: Any, *, path: str, depth: int, in_any_of: bool) -> None:
    if isinstance(node, bool) or not isinstance(node, dict):
        raise SchemaValidationError(f"output_schema boolean or non-object schema nodes are not supported at {path}.")
    if depth > MAX_NESTING_DEPTH:
        raise SchemaValidationError(f"output_schema exceeds the maximum nesting depth of {MAX_NESTING_DEPTH}.")

    for key in node:
        if key not in ALLOWED_KEYWORDS:
            hint = ' Use "anyOf" instead.' if key == "oneOf" else ""
            raise SchemaValidationError(f'output_schema field "{key}" is not supported at {path}.{hint}')

    node_type = node.get("type")
    if node_type is not None:
        if isinstance(node_type, list):
            raise SchemaValidationError(
                f"output_schema type arrays are not supported at {path}. "
                'Use \'type: "<type>", nullable: true\' instead.'
            )
        if not isinstance(node_type, str) or node_type not in SUPPORTED_TYPES:
            raise SchemaValidationError(f'output_schema unsupported type "{node_type}" at {path}.')

    if "nullable" in node and not isinstance(node["nullable"], bool):
        raise SchemaValidationError(f'output_schema "nullable" must be a boolean at {path}.')

    if "enum" in node:
        if node_type != "string":
            raise SchemaValidationError(f'output_schema "enum" requires type "string" at {path}.')
        enum_values = node["enum"]
        if not isinstance(enum_values, list) or not enum_values or not all(isinstance(v, str) for v in enum_values):
            raise SchemaValidationError(f'output_schema "enum" must be a non-empty list of strings at {path}.')

    if "format" in node:
        if node_type != "string":
            raise SchemaValidationError(f'output_schema "format" requires type "string" at {path}.')
        if node["format"] not in SUPPORTED_FORMATS:
            raise SchemaValidationError(f'output_schema unsupported format "{node["format"]}" at {path}.')

    for bound_key in ("minimum", "maximum"):
        if bound_key in node:
            if node_type not in {"number", "integer"}:
                raise SchemaValidationError(
                    f'output_schema "{bound_key}" requires type "number" or "integer" at {path}.'
                )
            if isinstance(node[bound_key], bool) or not isinstance(node[bound_key], (int, float)):
                raise SchemaValidationError(f'output_schema "{bound_key}" must be numeric at {path}.')

    for array_key in ("items", "minItems", "maxItems"):
        if array_key in node and node_type != "array":
            raise SchemaValidationError(f'output_schema "{array_key}" requires type "array" at {path}.')

    if "minItems" in node and (isinstance(node["minItems"], bool) or not isinstance(node["minItems"], int) or node["minItems"] < 0):
        raise SchemaValidationError(f'output_schema "minItems" must be a non-negative integer at {path}.')
    if "maxItems" in node and (isinstance(node["maxItems"], bool) or not isinstance(node["maxItems"], int) or node["maxItems"] < 0):
        raise SchemaValidationError(f'output_schema "maxItems" must be a non-negative integer at {path}.')

    if "items" in node:
        _validate_node(node["items"], path=f"{path}/items", depth=depth + 1, in_any_of=in_any_of)

    properties = node.get("properties")
    if properties is not None:
        if not isinstance(properties, dict):
            raise SchemaValidationError(f'output_schema "properties" must be an object at {path}.')
        for prop_name, prop_schema in properties.items():
            _validate_node(prop_schema, path=f"{path}/properties/{prop_name}", depth=depth + 1, in_any_of=in_any_of)

    if "propertyOrdering" in node:
        if not isinstance(properties, dict):
            raise SchemaValidationError(f'output_schema "propertyOrdering" requires "properties" at {path}.')
        ordering = node["propertyOrdering"]
        if not isinstance(ordering, list) or not all(isinstance(k, str) for k in ordering):
            raise SchemaValidationError(f'output_schema "propertyOrdering" must be an array of strings at {path}.')
        if len(set(ordering)) != len(ordering):
            raise SchemaValidationError(f'output_schema "propertyOrdering" values must be unique at {path}.')
        for key in ordering:
            if key not in properties:
                raise SchemaValidationError(
                    f'output_schema "propertyOrdering" references unknown property "{key}" at {path}.'
                )

    if "required" in node:
        required = node["required"]
        if not isinstance(required, list) or not all(isinstance(k, str) for k in required):
            raise SchemaValidationError(f'output_schema "required" must be an array of strings at {path}.')
        if not in_any_of:
            if not isinstance(properties, dict):
                raise SchemaValidationError(f'output_schema "required" requires "properties" at {path}.')
            for key in required:
                if key not in properties:
                    raise SchemaValidationError(
                        f'output_schema "required" field "{key}" is not declared in "properties" at {path}.'
                    )

    if "anyOf" in node:
        branches = node["anyOf"]
        if not isinstance(branches, list) or not branches:
            raise SchemaValidationError(f'output_schema "anyOf" must be a non-empty array at {path}.')
        for idx, branch in enumerate(branches):
            _validate_node(branch, path=f"{path}/anyOf/{idx}", depth=depth + 1, in_any_of=True)


def validate_result_against_schema(data: Any, schema: dict[str, Any]) -> tuple[bool, list[str]]:
    """Validate an extracted JSON payload against a validated output_schema."""
    errors: list[str] = []
    _validate_value(data, schema, path="$", errors=errors)
    return len(errors) == 0, errors


def _validate_value(value: Any, schema: dict[str, Any], *, path: str, errors: list[str]) -> None:
    if value is None:
        if schema.get("nullable") is True:
            return
        if "anyOf" in schema:
            for branch in schema["anyOf"]:
                branch_errors: list[str] = []
                _validate_value(value, branch, path=path, errors=branch_errors)
                if not branch_errors:
                    return
        errors.append(f"{path}: value is null but field is not nullable")
        return

    if "anyOf" in schema:
        for branch in schema["anyOf"]:
            branch_errors = []
            _validate_value(value, branch, path=path, errors=branch_errors)
            if not branch_errors:
                return
        errors.append(f"{path}: value does not match any allowed anyOf branch")
        return

    expected_type = schema.get("type")
    if expected_type == "object":
        if not isinstance(value, dict):
            errors.append(f"{path}: expected object, got {type(value).__name__}")
            return
        for req_key in schema.get("required") or []:
            if req_key not in value:
                errors.append(f"{path}.{req_key}: missing required field")
        properties = schema.get("properties") or {}
        for key, prop_schema in properties.items():
            if key in value:
                _validate_value(value[key], prop_schema, path=f"{path}.{key}", errors=errors)
    elif expected_type == "array":
        if not isinstance(value, list):
            errors.append(f"{path}: expected array, got {type(value).__name__}")
            return
        if "minItems" in schema and len(value) < schema["minItems"]:
            errors.append(f"{path}: array length {len(value)} < minItems {schema['minItems']}")
        if "maxItems" in schema and len(value) > schema["maxItems"]:
            errors.append(f"{path}: array length {len(value)} > maxItems {schema['maxItems']}")
        item_schema = schema.get("items")
        if isinstance(item_schema, dict):
            for idx, item in enumerate(value):
                _validate_value(item, item_schema, path=f"{path}[{idx}]", errors=errors)
    elif expected_type == "string":
        if not isinstance(value, str):
            errors.append(f"{path}: expected string, got {type(value).__name__}")
            return
        if "enum" in schema and value not in schema["enum"]:
            errors.append(f"{path}: value '{value}' not in enum {schema['enum']}")
        if "format" in schema and not _check_string_format(value, schema["format"]):
            errors.append(f"{path}: value '{value}' does not match format '{schema['format']}'")
    elif expected_type == "integer":
        if isinstance(value, bool) or not isinstance(value, int):
            errors.append(f"{path}: expected integer, got {type(value).__name__}")
            return
        _check_numeric_bounds(value, schema, path=path, errors=errors)
    elif expected_type == "number":
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            errors.append(f"{path}: expected number, got {type(value).__name__}")
            return
        _check_numeric_bounds(value, schema, path=path, errors=errors)
    elif expected_type == "boolean":
        if not isinstance(value, bool):
            errors.append(f"{path}: expected boolean, got {type(value).__name__}")


def _check_numeric_bounds(value: int | float, schema: dict[str, Any], *, path: str, errors: list[str]) -> None:
    if "minimum" in schema and value < schema["minimum"]:
        errors.append(f"{path}: {value} < minimum {schema['minimum']}")
    if "maximum" in schema and value > schema["maximum"]:
        errors.append(f"{path}: {value} > maximum {schema['maximum']}")


def _check_string_format(value: str, fmt: str) -> bool:
    try:
        if fmt == "date":
            date.fromisoformat(value)
            return True
        if fmt == "date-time":
            datetime.fromisoformat(value.replace("Z", "+00:00"))
            return True
        if fmt == "time":
            dt_time.fromisoformat(value.replace("Z", "+00:00"))
            return True
        if fmt == "duration":
            return bool(DURATION_PATTERN.match(value))
    except ValueError:
        return False
    return True


def order_result_properties(data: Any, schema: dict[str, Any] | None) -> Any:
    """Reorder object keys when schema declares propertyOrdering."""
    if not isinstance(schema, dict) or data is None:
        return data
    if schema.get("type") == "object" and isinstance(data, dict):
        props = schema.get("properties") or {}
        ordering = schema.get("propertyOrdering") or []
        ordered: dict[str, Any] = {}
        for key in ordering:
            if key in data:
                ordered[key] = order_result_properties(data[key], props.get(key))
        for key, value in data.items():
            if key not in ordered:
                ordered[key] = order_result_properties(value, props.get(key))
        return ordered
    if schema.get("type") == "array" and isinstance(data, list):
        item_schema = schema.get("items")
        return [order_result_properties(item, item_schema) for item in data]
    return data
