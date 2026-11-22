"""Publish self-contained fragments of the approved Core research contract."""

from __future__ import annotations

import json
from copy import deepcopy
from functools import cache
from importlib.resources import files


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


def tool_schema(name: str, side: str) -> dict:
    return standalone_schema(_contract()["x-tools"][name][side])
