from __future__ import annotations

import json
from copy import deepcopy
from functools import cache
from importlib.resources import files
from itertools import count
from uuid import UUID

import anyio
from mcp.client import Client
from mcp.types import Tool

from thesistrace.research_agent import (
    ResearchAgentAuthority,
    ResearchAgentCapabilityRegistry,
    ResearchAgentModules,
    ResearchAgentScope,
    create_research_agent_mcp_server,
)


@cache
def examples():
    return json.loads(files("thesistrace").joinpath("research-api.schema.json").read_bytes())[
        "x-tools"
    ]


def example(name, index=0):
    entry = deepcopy(examples()[name]["x-examples"][index])
    return entry["arguments"], entry["result"]


class _UnusedModule:
    def __getattr__(self, name: str):
        raise AssertionError(f"trajectory contract discovery called module method: {name}")


def trajectory_registry(
    scopes: frozenset[ResearchAgentScope],
) -> ResearchAgentCapabilityRegistry:
    unused = _UnusedModule()
    return ResearchAgentCapabilityRegistry(
        authority=ResearchAgentAuthority(
            subject="trajectory-agent",
            researcher_id=UUID("018f6f7e-8342-7c9a-a4df-9a86147d2e01"),
            scopes=scopes,
        ),
        modules=ResearchAgentModules(
            results=unused,
            experiments=unused,
            plans=unused,
            catalog=unused,
            research_folders=unused,
            research_batches=unused,
            forward_tests=unused,
        ),
    )


def discover_public_tools(registry: ResearchAgentCapabilityRegistry) -> tuple[Tool, ...]:
    async def discover() -> tuple[Tool, ...]:
        trace_ids = count()
        server = create_research_agent_mcp_server(
            lambda _context: registry,
            event_sink=lambda _event: None,
            monotonic_ns=lambda: 0,
            subject_factory=lambda _context: registry.authority.subject,
            trace_id_factory=lambda: f"trace_discovery_{next(trace_ids)}",
            transport="stdio",
        )
        async with Client(server) as client:
            listed = await client.list_tools()
        return tuple(listed.tools)

    return anyio.run(discover)
