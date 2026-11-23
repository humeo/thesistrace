"""Exercise Python server and Agent SDK interoperability with published example values."""

import json
from importlib.resources import files
from itertools import count
from uuid import UUID

import anyio

from thesistrace.entrypoints.research_agent_mcp import _serve_stdio
from thesistrace.research_agent.mcp_server import create_research_agent_mcp_server
from thesistrace.research_agent.registry import (
    ResearchAgentCapabilityRegistry,
    ResearchAgentModules,
    local_operator_authority,
)
from thesistrace.research_errors import ResearchOperationError
from thesistrace.research_run.reports import ResultRead

tools = json.loads(files("thesistrace").joinpath("research-api.schema.json").read_bytes())[
    "x-tools"
]


class FixtureExperiments:
    def submit(self, actor, command):
        raise ResearchOperationError("INVALID_PLAN", "The requested plan cannot execute")


class FixtureReports:
    def read(self, actor, query):
        if query.result_ref != "R1" or query.table != "factor_daily_stats":
            raise ResearchOperationError("NOT_FOUND", "Requested table was not found")
        example = tools["read_result"]["x-examples"][1]["result"]
        second = query.cursor == "page2"
        return ResultRead(
            {
                **example,
                "rows": [example["rows"][int(second)]],
                "next_cursor": None if second else "page2",
            }
        )


registry = ResearchAgentCapabilityRegistry(
    authority=local_operator_authority(
        researcher_id=UUID(int=1), enable_research_cancel=True, enable_tracking_stop=True
    ),
    modules=ResearchAgentModules(
        catalog=None,
        plans=None,
        experiments=FixtureExperiments(),
        results=FixtureReports(),
        forward_tests=None,
        research_folders=None,
        research_batches=None,
    ),
)
trace_ids = count()
server = create_research_agent_mcp_server(
    lambda _context: registry,
    event_sink=lambda _event: None,
    monotonic_ns=lambda: 0,
    subject_factory=lambda _context: registry.authority.subject,
    trace_id_factory=lambda: f"trace_fixture_{next(trace_ids)}",
    transport="stdio",
)
anyio.run(_serve_stdio, server)
