from __future__ import annotations

import json
from importlib.resources import files
from itertools import count
from threading import Event, Lock
from uuid import UUID

import anyio
import pytest
from jsonschema import Draft202012Validator
from mcp.client import Client
from mcp.shared.exceptions import MCPError
from mcp.types import TextContent
from mcp_types.version import LATEST_HANDSHAKE_VERSION

from thesistrace.entrypoints.http import create_app
from thesistrace.operational_events import OperationalEvent
from thesistrace.research_agent import (
    ResearchAgentAuthority,
    ResearchAgentCapabilityRegistry,
    ResearchAgentModules,
    ResearchAgentScope,
    create_research_agent_mcp_server,
    local_operator_authority,
)
from thesistrace.research_agent.mcp_server import (
    RESEARCH_AGENT_MAX_CALLS_PER_WINDOW,
    RESEARCH_AGENT_MAX_CONCURRENT_CALLS,
    RESEARCH_AGENT_MAX_WIRE_REQUEST_BYTES,
    RESEARCH_AGENT_MAX_WIRE_RESPONSE_BYTES,
    RESEARCH_AGENT_RATE_WINDOW_SECONDS,
    RESEARCH_AGENT_TOOL_OUTCOME_META_KEY,
)
from thesistrace.research_agent.pagination import ResearchAgentPagination
from thesistrace.research_authoring.catalog import ResearchCatalog
from thesistrace.research_contract import tool_schema

TEST_RESEARCHER_ID = UUID("018f6f7e-8342-7c9a-a4df-9a86147d2e01")


def _registry(authority=None, *, catalog_reader=None):
    return ResearchAgentCapabilityRegistry(
        authority=authority or local_operator_authority(researcher_id=TEST_RESEARCHER_ID),
        modules=ResearchAgentModules(
            catalog=catalog_reader
            or ResearchCatalog(_EmptySnapshots(), ResearchAgentPagination(b"p" * 32)),
            plans=None,
            experiments=None,
            results=None,
            research_folders=None,
            research_batches=None,
            forward_tests=None,
        ),
    )


class _Catalog:
    def lookup(self, owner, query):
        return ResearchCatalog(_EmptySnapshots(), ResearchAgentPagination(b"p" * 32)).lookup(
            owner, query
        )


class _BlockingCatalog(_Catalog):
    def __init__(self) -> None:
        self.started = Event()
        self.release = Event()
        self.finished = Event()
        self.released_by_event_loop = False

    def lookup(self, owner, query):
        try:
            self.started.set()
            self.released_by_event_loop = self.release.wait(timeout=1)
            return super().lookup(owner, query)
        finally:
            self.finished.set()


class _ConcurrentCatalog(_Catalog):
    def __init__(self) -> None:
        self.started = 0
        self.release = Event()
        self._lock = Lock()

    def lookup(self, owner, query):
        with self._lock:
            self.started += 1
        if not self.release.wait(timeout=2):
            raise RuntimeError("concurrency test did not release Core read")
        return super().lookup(owner, query)


class _EmptySnapshots:
    def current(self):
        return None


class _ExplodingCatalog:
    def lookup(self, owner, query):
        raise RuntimeError(
            "private-formula-canary private-hypothesis-canary "
            "SELECT private-sql-canary FROM secret_table "
            "/private/private-path-canary credential=private-credential-canary "
            "observation=private-observation-canary position=private-position-canary"
        )


class _OversizedCatalog:
    def lookup(self, owner, query):
        page = ResearchCatalog(_EmptySnapshots(), ResearchAgentPagination(b"p" * 32)).lookup(
            owner,
            query,
        )
        item = page.items[0].model_copy(
            update={
                "summary": "wire-response-canary-" * (RESEARCH_AGENT_MAX_WIRE_RESPONSE_BYTES // 10),
            }
        )
        return page.model_copy(update={"items": [item]})


def _server(
    registry: ResearchAgentCapabilityRegistry,
    *,
    events: list[OperationalEvent],
):
    trace_ids = count()
    return create_research_agent_mcp_server(
        lambda _context: registry,
        event_sink=events.append,
        monotonic_ns=lambda: 0,
        subject_factory=lambda _context: registry.authority.subject,
        trace_id_factory=lambda: f"trace_test_{next(trace_ids)}",
        transport="stdio",
    )


def test_local_operator_has_only_safe_default_scopes() -> None:
    authority = local_operator_authority(researcher_id=TEST_RESEARCHER_ID)

    assert authority.subject == "local_operator"
    assert authority.scopes == {
        ResearchAgentScope.RESEARCH_READ,
        ResearchAgentScope.RESEARCH_EXECUTE,
        ResearchAgentScope.TRACKING_READ,
        ResearchAgentScope.TRACKING_EXECUTE,
    }
    assert ResearchAgentScope.RESEARCH_CANCEL not in authority.scopes
    assert ResearchAgentScope.TRACKING_STOP not in authority.scopes

    cancel_authority = local_operator_authority(
        researcher_id=TEST_RESEARCHER_ID,
        enable_research_cancel=True,
    )
    assert cancel_authority.scopes == authority.scopes | {ResearchAgentScope.RESEARCH_CANCEL}

    stop_authority = local_operator_authority(
        researcher_id=TEST_RESEARCHER_ID,
        enable_tracking_stop=True,
    )
    assert stop_authority.scopes == authority.scopes | {ResearchAgentScope.TRACKING_STOP}


def test_unknown_tool_is_a_protocol_error_without_echoing_untrusted_input() -> None:
    async def exercise() -> None:
        events: list[OperationalEvent] = []
        async with Client(_server(_registry(), events=events)) as client:
            with pytest.raises(MCPError) as failure:
                await client.call_tool("unknown-private-name", {"secret": "private-value"})
            assert failure.value.code == -32602
            assert failure.value.message == "Unknown tool"
            valid = await client.call_tool("lookup_catalog", {"ids": ["close"]})
            assert valid.is_error is False
        assert events[0].context["outcome"] == "failed"
        assert "private" not in json.dumps([dict(event.context) for event in events])

    anyio.run(exercise)


async def _exercise_sanitized_failure() -> None:
    registry = _registry(catalog_reader=_ExplodingCatalog())
    events: list[OperationalEvent] = []
    async with Client(_server(registry, events=events)) as client:
        result = await client.call_tool("lookup_catalog", {})

    assert result.is_error is True
    assert len(result.content) == 1
    assert isinstance(result.content[0], TextContent)
    assert json.loads(result.content[0].text) == result.structured_content
    assert "private-formula-canary" not in result.content[0].text
    assert result.meta is not None
    assert result.meta[RESEARCH_AGENT_TOOL_OUTCOME_META_KEY] == "failed"
    assert result.structured_content == {"error": {
        "code": "EXECUTION_FAILED",
        "message": "Tool execution failed",
        "retryable": False,
        "trace_id": "trace_test_0",
    }}
    assert events[0].context["tool_name"] == "lookup_catalog"
    assert events[0].context["failure_code"] == "INTERNAL"
    assert events[0].context["trace_id"] == "trace_test_0"
    serialized_diagnostics = str(result.model_dump()) + str(events[0].context)
    for canary in (
        "private-formula-canary",
        "private-hypothesis-canary",
        "private-sql-canary",
        "private-path-canary",
        "private-credential-canary",
        "private-observation-canary",
        "private-position-canary",
    ):
        assert canary not in serialized_diagnostics


async def _exercise_event_sink_failure() -> None:
    def unavailable_sink(_event: OperationalEvent) -> None:
        raise RuntimeError("operational-event-sink-canary")

    server = create_research_agent_mcp_server(
        lambda _context: _registry(),
        event_sink=unavailable_sink,
        monotonic_ns=lambda: 0,
        subject_factory=lambda _context: "local_operator",
        trace_id_factory=lambda: "trace_sink_failure",
        transport="stdio",
    )
    async with Client(server) as client:
        result = await client.call_tool(
            "lookup_catalog",
            {"ids": ["close"]},
        )

    assert result.is_error is False
    assert result.structured_content["items"][0]["id"] == "close"


async def _exercise_registry_factory_failure() -> None:
    events: list[OperationalEvent] = []

    def unavailable_registry(_context: object) -> ResearchAgentCapabilityRegistry:
        raise RuntimeError("registry-private-credential-canary")

    server = create_research_agent_mcp_server(
        unavailable_registry,
        event_sink=events.append,
        monotonic_ns=lambda: 0,
        subject_factory=lambda _context: "local_operator",
        trace_id_factory=lambda: "trace_registry_failure",
        transport="stdio",
    )
    async with Client(server) as client:
        result = await client.call_tool("lookup_catalog", {})

    assert result.is_error is True
    assert result.structured_content["error"]["code"] == "EXECUTION_FAILED"
    assert events[0].context["tool_name"] == "lookup_catalog"
    assert len(events) == 1
    assert events[0].context["outcome"] == "failed"
    assert events[0].context["failure_code"] == "INTERNAL"
    assert events[0].context["subject"] == "local_operator"
    assert events[0].level == "ERROR"
    assert "registry-private-credential-canary" not in (
        str(result.structured_content) + str(events)
    )


async def _exercise_wire_response_ceiling() -> None:
    canary = "wire-response-canary-"
    events: list[OperationalEvent] = []
    async with Client(
        _server(
            _registry(catalog_reader=_OversizedCatalog()),
            events=events,
        )
    ) as client:
        result = await client.call_tool("lookup_catalog", {})

    assert result.is_error is True
    assert result.structured_content["error"]["code"] == "EXECUTION_FAILED"
    serialized = result.model_dump_json(by_alias=True, exclude_none=True)
    assert len(serialized.encode()) < RESEARCH_AGENT_MAX_WIRE_RESPONSE_BYTES
    assert canary not in serialized
    assert events[0].context["response_bytes"] < RESEARCH_AGENT_MAX_WIRE_RESPONSE_BYTES


async def _exercise_wire_request_ceiling() -> None:
    registry_calls = 0
    registry = _registry()

    def registry_factory(_context) -> ResearchAgentCapabilityRegistry:
        nonlocal registry_calls
        registry_calls += 1
        return registry

    server = create_research_agent_mcp_server(
        registry_factory,
        event_sink=lambda _event: None,
        monotonic_ns=lambda: 0,
        subject_factory=lambda _context: "request-boundary",
        trace_id_factory=lambda: "trace_request_boundary",
        transport="stdio",
    )
    async with Client(server) as client:
        result = await client.call_tool(
            "lookup_catalog",
            {"q": "request-size-canary" + "x" * RESEARCH_AGENT_MAX_WIRE_REQUEST_BYTES},
        )

    assert result.is_error is True
    assert result.structured_content["error"]["code"] == "INVALID_INPUT"
    assert registry_calls == 0
    assert "request-size-canary" not in result.model_dump_json()


async def _exercise_principal_rate_limit() -> None:
    selected_subject = "principal-a"
    registry = _registry()
    server = create_research_agent_mcp_server(
        lambda _context: registry,
        event_sink=lambda _event: None,
        monotonic_ns=lambda: 0,
        subject_factory=lambda _context: selected_subject,
        trace_id_factory=lambda: "trace_rate_limit",
        transport="stdio",
    )
    async with Client(server) as client:
        for _ in range(RESEARCH_AGENT_MAX_CALLS_PER_WINDOW):
            assert (await client.call_tool("lookup_catalog", {})).is_error is False
        limited = await client.call_tool("lookup_catalog", {})
        selected_subject = "principal-b"
        independent = await client.call_tool("lookup_catalog", {})

    assert limited.is_error is True
    assert limited.structured_content["error"]["code"] == "TEMPORARILY_UNAVAILABLE"
    assert limited.structured_content["error"]["retry_after_ms"] == 60000
    assert independent.is_error is False


async def _exercise_principal_concurrency_limit() -> None:
    reader = _ConcurrentCatalog()
    registry = _registry(catalog_reader=reader)
    results = []
    async with Client(_server(registry, events=[])) as client:
        async with anyio.create_task_group() as tasks:
            for _ in range(RESEARCH_AGENT_MAX_CONCURRENT_CALLS):
                tasks.start_soon(_collect_context_result, client, results)
            with anyio.fail_after(2):
                while reader.started < RESEARCH_AGENT_MAX_CONCURRENT_CALLS:
                    await anyio.sleep(0)
            limited = await client.call_tool("lookup_catalog", {})
            reader.release.set()

    assert limited.is_error is True
    assert limited.structured_content["error"]["code"] == "TEMPORARILY_UNAVAILABLE"
    assert limited.structured_content["error"]["retry_after_ms"] == 1000
    assert len(results) == RESEARCH_AGENT_MAX_CONCURRENT_CALLS
    assert all(result.is_error is False for result in results)


async def _exercise_concurrency_across_rate_window() -> None:
    now = 0
    reader = _ConcurrentCatalog()
    registry = _registry(catalog_reader=reader)
    trace_ids = count()
    server = create_research_agent_mcp_server(
        lambda _context: registry,
        event_sink=lambda _event: None,
        monotonic_ns=lambda: now,
        subject_factory=lambda _context: "window-principal",
        trace_id_factory=lambda: f"trace_window_{next(trace_ids)}",
        transport="stdio",
    )
    results = []
    async with Client(server) as client:
        async with anyio.create_task_group() as tasks:
            for _ in range(RESEARCH_AGENT_MAX_CONCURRENT_CALLS):
                tasks.start_soon(_collect_context_result, client, results)
            with anyio.fail_after(2):
                while reader.started < RESEARCH_AGENT_MAX_CONCURRENT_CALLS:
                    await anyio.sleep(0)
            now = (RESEARCH_AGENT_RATE_WINDOW_SECONDS + 1) * 1_000_000_000
            limited = await client.call_tool("lookup_catalog", {})
            reader.release.set()
        admitted_after_release = await client.call_tool("lookup_catalog", {})

    assert limited.is_error is True
    assert limited.structured_content["error"]["code"] == "TEMPORARILY_UNAVAILABLE"
    assert admitted_after_release.is_error is False
    assert len(results) == RESEARCH_AGENT_MAX_CONCURRENT_CALLS


async def _exercise_cancelled_calls_release_concurrency() -> None:
    reader = _ConcurrentCatalog()
    events: list[OperationalEvent] = []
    scopes: list[anyio.CancelScope] = []
    async with Client(_server(_registry(catalog_reader=reader), events=events)) as client:
        async with anyio.create_task_group() as tasks:
            for _ in range(RESEARCH_AGENT_MAX_CONCURRENT_CALLS):
                tasks.start_soon(_call_context_until_cancelled, client, scopes)
            with anyio.fail_after(2):
                while (
                    reader.started < RESEARCH_AGENT_MAX_CONCURRENT_CALLS
                    or len(scopes) < RESEARCH_AGENT_MAX_CONCURRENT_CALLS
                ):
                    await anyio.sleep(0)
            for scope in scopes:
                scope.cancel()
            reader.release.set()
        admitted_after_cancel = await client.call_tool("lookup_catalog", {})

    assert admitted_after_cancel.is_error is False
    assert len(events) == RESEARCH_AGENT_MAX_CONCURRENT_CALLS + 1
    assert sum(event.context["outcome"] == "cancelled" for event in events) == (
        RESEARCH_AGENT_MAX_CONCURRENT_CALLS
    )


async def _exercise_stale_discovery_authority() -> None:
    current = {"registry": _registry()}
    trace_ids = count()
    server = create_research_agent_mcp_server(
        lambda _context: current["registry"],
        event_sink=lambda _event: None,
        monotonic_ns=lambda: 0,
        subject_factory=lambda _context: current["registry"].authority.subject,
        trace_id_factory=lambda: f"trace_test_{next(trace_ids)}",
        transport="stdio",
    )
    async with Client(server) as client:
        discovered = await client.list_tools()
        assert "lookup_catalog" in {tool.name for tool in discovered.tools}

        current["registry"] = _registry(
            ResearchAgentAuthority(
                subject="reader",
                researcher_id=TEST_RESEARCHER_ID,
                scopes=frozenset(),
            )
        )
        denied = await client.call_tool("lookup_catalog", {})

    assert denied.is_error is True
    assert denied.structured_content["error"]["code"] == "FORBIDDEN"


async def _exercise_oauth_subject_event() -> None:
    raw_subject = f"auth0|{'a' * 194}"
    events: list[OperationalEvent] = []
    registry = _registry(
        ResearchAgentAuthority(
            subject=raw_subject,
            researcher_id=TEST_RESEARCHER_ID,
            scopes=frozenset({ResearchAgentScope.RESEARCH_READ}),
        )
    )
    trace_ids = count()
    server = create_research_agent_mcp_server(
        lambda _context: registry,
        event_sink=events.append,
        monotonic_ns=lambda: 0,
        subject_factory=lambda _context: registry.authority.subject,
        trace_id_factory=lambda: f"trace_test_{next(trace_ids)}",
        transport="streamable_http",
    )

    async with Client(server) as client:
        first = await client.call_tool("lookup_catalog", {})
        second = await client.call_tool("lookup_catalog", {})

    assert first.is_error is False
    assert second.is_error is False
    assert len(events) == 2
    event_subjects = [event.context["subject"] for event in events]
    assert event_subjects[0] == event_subjects[1]
    assert isinstance(event_subjects[0], str)
    assert event_subjects[0].startswith("oauth_")
    assert len(event_subjects[0]) == 38
    assert raw_subject not in str(events)


async def _exercise_non_blocking_core_read() -> None:
    reader = _BlockingCatalog()
    results = []
    async with Client(_server(_registry(catalog_reader=reader), events=[])) as client:
        async with anyio.create_task_group() as tasks:
            tasks.start_soon(_collect_context_result, client, results)
            with anyio.fail_after(2):
                while not reader.started.is_set():
                    await anyio.sleep(0)
            reader.release.set()

    assert reader.released_by_event_loop is True
    assert len(results) == 1
    assert results[0].is_error is False


async def _exercise_cancelled_core_read() -> None:
    reader = _BlockingCatalog()
    events: list[OperationalEvent] = []
    scopes: list[anyio.CancelScope] = []
    async with Client(_server(_registry(catalog_reader=reader), events=events)) as client:
        async with anyio.create_task_group() as tasks:
            tasks.start_soon(_call_context_until_cancelled, client, scopes)
            with anyio.fail_after(2):
                while not reader.started.is_set() or not scopes:
                    await anyio.sleep(0)
            scopes[0].cancel()
            await anyio.sleep(0)
            assert reader.finished.is_set() is False
            assert not any(event.context["outcome"] == "succeeded" for event in events)
            reader.release.set()

    assert reader.finished.is_set() is True
    assert len(events) == 1
    assert events[0].context["outcome"] == "cancelled"
    assert events[0].context["response_bytes"] == 0
    assert events[0].level == "INFO"


async def _collect_context_result(client: Client, results: list) -> None:
    results.append(await client.call_tool("lookup_catalog", {}))


async def _call_context_until_cancelled(
    client: Client,
    scopes: list[anyio.CancelScope],
) -> None:
    with anyio.CancelScope() as scope:
        scopes.append(scope)
        await client.call_tool("lookup_catalog", {})


def test_in_memory_protocol_sanitizes_unexpected_tool_failures() -> None:
    anyio.run(_exercise_sanitized_failure)


def test_in_memory_protocol_ignores_operational_event_sink_failure() -> None:
    anyio.run(_exercise_event_sink_failure)


def test_in_memory_protocol_maps_registry_factory_failure_to_internal() -> None:
    anyio.run(_exercise_registry_factory_failure)


def test_in_memory_protocol_rejects_oversized_wire_response_without_truncation() -> None:
    anyio.run(_exercise_wire_response_ceiling)


def test_in_memory_protocol_rejects_oversized_wire_request_before_registry() -> None:
    anyio.run(_exercise_wire_request_ceiling)


def test_in_memory_protocol_rate_limits_each_principal_independently() -> None:
    anyio.run(_exercise_principal_rate_limit)


def test_in_memory_protocol_caps_concurrent_calls_per_principal() -> None:
    anyio.run(_exercise_principal_concurrency_limit)


def test_concurrent_calls_remain_counted_across_rate_window_rollover() -> None:
    anyio.run(_exercise_concurrency_across_rate_window)


def test_cancelled_calls_release_concurrency_slots() -> None:
    anyio.run(_exercise_cancelled_calls_release_concurrency)


def test_in_memory_protocol_rechecks_request_authority_after_discovery() -> None:
    anyio.run(_exercise_stale_discovery_authority)


def test_http_protocol_pseudonymizes_oauth_subject_in_operational_events() -> None:
    anyio.run(_exercise_oauth_subject_event)


def test_in_memory_protocol_keeps_event_loop_responsive_during_core_read() -> None:
    anyio.run(_exercise_non_blocking_core_read)


def test_in_memory_protocol_waits_for_cancelled_core_read_without_success_event() -> None:
    anyio.run(_exercise_cancelled_core_read)


def test_negotiated_tools_and_rest_operations_match_the_packaged_contract():
    contract = json.loads(files("thesistrace").joinpath("research-api.schema.json").read_bytes())
    assert contract["$id"] == "urn:thesistrace:research-api:2"
    expected = contract["x-acceptance"]
    shared = {o["rest"] for o in expected["operations"].values() if o.get("mcp")}
    owner = {o["rest"] for o in expected["owner_rest_only"].values()}
    assert (len(shared), len(owner), len(contract["x-tools"])) == (19, 6, 18)
    endpoints = {
        f"{method} {r.path}"
        for r in create_app().routes
        if hasattr(r, "methods")
        and r.path.startswith(
            (
                "/api/catalog",
                "/api/research",
                "/api/experiments",
                "/api/results",
                "/api/evidence",
                "/api/forward-tests",
                "/api/daily-tracks",
                "/api/alpha",
            )
        )
        and r.path != "/api/researcher/bootstrap"
        for method in r.methods
    }
    assert endpoints == shared | owner
    document = create_app().openapi()
    for endpoint in shared:
        method, path = endpoint.split(" ")
        responses = document["paths"][path][method.lower()]["responses"]
        assert responses["422"]["content"]["application/json"]["schema"] == {
            "$ref": "#/components/schemas/ResearchAPI_ErrorResponse"
        }, endpoint

    async def exercise():
        registry = _registry(
            local_operator_authority(
                researcher_id=TEST_RESEARCHER_ID,
                enable_research_cancel=True,
                enable_tracking_stop=True,
            )
        )
        async with Client(_server(registry, events=[]), mode="legacy") as client:
            assert client.protocol_version == LATEST_HANDSHAKE_VERSION
            result = await client.list_tools()
            assert {tool.name for tool in result.tools} == set(contract["x-tools"])
            for tool in result.tools:
                assert tool.input_schema == tool_schema(tool.name, "inputSchema")
                assert tool.output_schema == tool_schema(tool.name, "outputSchema")
                Draft202012Validator.check_schema(tool.input_schema)
                Draft202012Validator.check_schema(tool.output_schema)
            denied = await client.call_tool("cancel_experiment", {"id": "x", "request_id": 3})
            assert denied.structured_content["error"]["code"] == "INVALID_INPUT"

    anyio.run(exercise)
