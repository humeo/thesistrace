"""Publish self-contained fragments of the approved Core research contract."""

from __future__ import annotations

import json
from copy import deepcopy
from functools import cache
from importlib.resources import files

from jsonschema import Draft202012Validator, FormatChecker
from pydantic import ValidationError
from starlette.routing import compile_path


@cache
def _contract() -> dict:
    return json.loads(files("thesistrace").joinpath("research-api.schema.json").read_bytes())


def _referenced_definitions(schema: object):
    if isinstance(schema, dict):
        ref = schema.get("$ref")
        if isinstance(ref, str):
            yield ref.removeprefix("#/$defs/")
        for value in schema.values():
            yield from _referenced_definitions(value)
    elif isinstance(schema, list):
        for value in schema:
            yield from _referenced_definitions(value)


def standalone_schema(root: dict) -> dict:
    """Attach only reachable definitions, including recursive JSON values."""
    definitions = _contract()["$defs"]
    reachable = {}
    pending = list(_referenced_definitions(root))
    while pending:
        name = pending.pop()
        if name not in reachable:
            item = definitions[name]
            reachable[name] = item
            pending.extend(_referenced_definitions(item))
    return deepcopy({**root, "$defs": reachable})


def tool_names() -> frozenset[str]:
    return frozenset(_contract()["x-tools"])


def tool_schema(name: str, side: str) -> dict:
    return standalone_schema(_contract()["x-tools"][name][side])


def shared_rest_contracts():
    operations = _contract()["x-acceptance"]["operations"].values()
    return [deepcopy(op) for op in operations if "mcp" in op]


@cache
def _shared_rest_routes():
    routes = []
    for operation in shared_rest_contracts():
        method, path = operation["rest"].split(" ", 1)
        pattern, _, _ = compile_path(path)
        routes.append((method, pattern, operation["mcp"]))
    return routes


def shared_rest_tool(method, path):
    return next(
        (
            name
            for verb, pattern, name in _shared_rest_routes()
            if method == verb and pattern.fullmatch(path)
        ),
        None,
    )


def owner_rest_contracts():
    return deepcopy(_contract()["x-acceptance"]["owner_rest_only"])


@cache
def owner_rest_input_fields(method: str, route: str) -> frozenset[str] | None:
    for op in _contract()["x-acceptance"]["owner_rest_only"].values():
        if op["rest"] == f"{method} {route}":
            schema = op["inputSchema"]
            if "$ref" in schema:
                schema = _contract()["$defs"][schema["$ref"].removeprefix("#/$defs/")]
            return frozenset(schema.get("properties", {})) | frozenset(op.get("header_args", {}))
    return None


@cache
def input_validator(name: str) -> Draft202012Validator:
    return Draft202012Validator(tool_schema(name, "inputSchema"), format_checker=FormatChecker())


def validate_tool_input(name: str, arguments: object) -> None:
    """Validate the JSON as transmitted, before Python coerces numbers or inserts defaults."""
    error = next(input_validator(name).iter_errors(arguments), None)
    if error is not None:
        location = list(error.absolute_path)
        if error.validator == "required" and isinstance(error.instance, dict):
            location.append(next(key for key in error.validator_value if key not in error.instance))
        raise ValidationError.from_exception_data(name, [{
            "type": "value_error", "loc": tuple(location), "input": None,
            "ctx": {"error": ValueError("Input does not satisfy the research contract")},
        }])

@cache
def input_field_names(tool: str) -> frozenset[str]:
    fields = set()

    def collect(node):
        if isinstance(node, dict):
            fields.update(node.get("properties", {}))
            for value in node.values():
                collect(value)
        elif isinstance(node, list):
            for value in node:
                collect(value)

    collect(tool_schema(tool, "inputSchema"))
    return frozenset(fields)


@cache
def partial_definition_validator(name: str) -> Draft202012Validator:
    """In a draft only the supplied fields and their values must be well formed."""
    def partial(node):
        if isinstance(node, list):
            return [partial(value) for value in node]
        if isinstance(node, dict):
            return {
                ("anyOf" if key == "oneOf" else key): partial(value)
                for key, value in node.items() if key != "required"
            }
        return node
    return Draft202012Validator(partial(standalone_schema({"$ref": f"#/$defs/{name}"})))


def canonical_json_numbers(value):
    """Represent integral JSON numbers identically for validation, indexing and hashing."""
    if isinstance(value, dict):
        return {key: canonical_json_numbers(item) for key, item in value.items()}
    if isinstance(value, list):
        return [canonical_json_numbers(item) for item in value]
    if isinstance(value, float) and value.is_integer():
        return int(value)
    return value
