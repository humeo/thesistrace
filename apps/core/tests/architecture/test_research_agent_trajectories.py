from __future__ import annotations

import pytest
from research_agent_trajectory import (
    MAX_FAILURE_DIAGNOSTIC_BYTES,
    AuthorizationExpired,
    CallTool,
    ConnectionDropped,
    DeterministicTrajectoryHarness,
    Finish,
    RediscoverTools,
    RefreshAuthorization,
    ScriptedExchange,
    ScriptedFakeModel,
    ScriptedPublicMCP,
    TrajectoryFailure,
    WaitForRetry,
    public_tools,
)
from research_agent_trajectory_fixtures import discover_public_tools, example, trajectory_registry

from thesistrace.research_agent.models import ResearchAgentScope

SAFE_SCOPES = frozenset(
    {
        ResearchAgentScope.RESEARCH_READ,
        ResearchAgentScope.RESEARCH_EXECUTE,
        ResearchAgentScope.TRACKING_READ,
        ResearchAgentScope.TRACKING_EXECUTE,
    }
)


def _discovered_tools(scopes):
    return public_tools(discover_public_tools(trajectory_registry(scopes)))


def _error(code, trace):
    return {
        "error": {
            "code": code,
            "retryable": code == "TEMPORARILY_UNAVAILABLE",
            "message": "Tool request could not be completed",
            "trace_id": trace,
            **({"retry_after_ms": 5000} if code == "TEMPORARILY_UNAVAILABLE" else {}),
        }
    }


def _exercise(actions, exchanges, *, scopes=SAFE_SCOPES, refreshed=None, seed=42):
    grants = [_discovered_tools(scopes)]
    if refreshed is not None:
        grants.append(_discovered_tools(refreshed))
    transport = ScriptedPublicMCP(
        tools_by_grant=grants,
        exchanges=exchanges,
        mode="streamable_http" if refreshed is not None else "stdio",
    )
    return DeterministicTrajectoryHarness(
        model=ScriptedFakeModel(actions),
        transport=transport,
        seed=seed,
        fixed_uuid=f"00000000-0000-4000-8000-{seed:012d}",
    ).run()


def _ex(name, index=0, *, arguments=None, result=None):
    args, output = example(name, index)
    return ScriptedExchange(name, {**args, **(arguments or {})}, {**output, **(result or {})})


def _actions(exchanges):
    return [CallTool(e.tool_name, e.arguments) for e in exchanges]


def test_experiment_to_strategy_checks_published_identity_and_consumes_pages():
    factor = _ex("run_experiment")
    detail = _ex("get_experiment")
    first = _ex("read_result", 1, result={"next_cursor": "p2"})
    last = _ex("read_result", 1, arguments={"cursor": "p2"})
    derived = _ex("run_experiment", 2)
    strategy = _ex("get_experiment", 1)
    report = _ex("read_result", 2)
    preview = _ex("validate_plan")
    prefix = [_ex("lookup_catalog"), _ex("validate_plan", 1), preview, factor]
    exchanges = [*prefix, detail, first, last, derived, strategy, report]
    actions = [
        *_actions(prefix),
        WaitForRetry(1),
        *_actions([detail, first, last, derived]),
        WaitForRetry(1),
        *_actions([strategy, report]),
        Finish({"id": "E2"}, "research_results_ready"),
    ]
    output = _exercise(actions, exchanges)
    assert output.public_call_count == len(exchanges)
    assert output.poll_counts == {"get_experiment": 2}
    assert output.virtual_time_seconds == 2


def test_batch_replays_original_admission_and_reads_each_completed_child():
    admission = _ex("submit_research_batch")
    dropped = ScriptedExchange(
        admission.tool_name, admission.arguments, ConnectionDropped("reply lost")
    )
    replay = _ex("submit_research_batch", result={"replayed": True})
    detail = _ex("get_research_batch")
    report = _ex(
        "read_result",
        arguments={"result_ref": "R4"},
        result={"result_ref": "R4", "owner": {"kind": "experiment", "experiment_id": "E4"}},
    )
    exchanges = [dropped, replay, detail, report]
    actions = [
        *_actions([dropped, replay]),
        WaitForRetry(1),
        *_actions([detail, report]),
        Finish({"id": "B1"}, "batch_succeeded"),
    ]
    assert _exercise(actions, exchanges).product_state == "batch_succeeded"


def test_manual_tracking_can_report_current_and_stop_only_with_the_grant():
    started = _ex("start_forward_test")
    refresh = _ex("refresh_forward_test", 3)
    stopped = _ex("stop_forward_test")
    actions = [
        *_actions([started, refresh]),
        CallTool("stop_forward_test", stopped.arguments),
        Finish({"id": "F1"}, "forward_current"),
    ]
    outcome = _exercise(actions, [started, refresh])
    assert any(event.get("code") == "FORBIDDEN" for event in outcome.trajectory)
    assert (
        _exercise(
            [*_actions([stopped]), Finish({"id": "F1"}, "forward_stopped")],
            [stopped],
            scopes=SAFE_SCOPES | {ResearchAgentScope.TRACKING_STOP},
        ).product_state
        == "forward_stopped"
    )


def test_authorized_batch_cancellation_requires_observed_terminal_state():
    cancel = _ex("cancel_research_batch")
    args, detail = example("get_research_batch")
    detail.update(batch_id="B2", state="cancelled")
    read = ScriptedExchange("get_research_batch", {"id": "B2"}, detail)
    output = _exercise(
        [*_actions([cancel, read]), Finish({"id": "B2"}, "batch_cancelled")],
        [cancel, read],
        scopes=SAFE_SCOPES | {ResearchAgentScope.RESEARCH_CANCEL},
    )
    assert output.product_state == "batch_cancelled"


def test_expired_grant_requires_rediscovery_and_transient_read_waits_before_retry():
    name = "list_research_folders"
    expired = ScriptedExchange(name, {}, AuthorizationExpired("expired"))
    unavailable = ScriptedExchange(name, {}, _error("TEMPORARILY_UNAVAILABLE", "trace_wait"))
    good = _ex(name)
    args, _ = example("validate_plan", 1)
    bad = ScriptedExchange("validate_plan", args, _error("INVALID_INPUT", "trace_refused"))
    actions = [
        *_actions([expired]),
        RefreshAuthorization(),
        RediscoverTools(),
        *_actions([unavailable]),
        WaitForRetry(5),
        *_actions([good, bad]),
        Finish({}, "authoring_input_rejected"),
    ]
    out = _exercise(actions, [expired, unavailable, good, bad], refreshed=SAFE_SCOPES)
    assert out.public_call_count == 4 and out.virtual_time_seconds == 5
    assert out.estimated_cost_units == 4.75


def test_unread_report_foreign_cursor_and_unrepaired_formula_cannot_finish():
    detail = _ex("get_experiment")
    with pytest.raises(TrajectoryFailure):
        _exercise([*_actions([detail]), Finish({"id": "E1"}, "research_results_ready")], [detail])
    first = _ex("read_result", 1, result={"next_cursor": "p2"})
    with pytest.raises(TrajectoryFailure):
        _exercise(
            [
                *_actions([first]),
                CallTool(
                    "read_result",
                    {"result_ref": "R2", "table": "portfolio_summary", "cursor": "p2"},
                ),
            ],
            [first],
        )
    invalid = _ex("validate_plan", 1)
    with pytest.raises(TrajectoryFailure):
        _exercise(
            [*_actions([invalid]), CallTool("run_experiment", example("run_experiment")[0])],
            [invalid],
        )


def test_budget_rejection_retains_safe_trace_and_omits_private_input():
    args = {"q": "private-formula-canary"}
    temporary = ScriptedExchange(
        "lookup_catalog", args, _error("TEMPORARILY_UNAVAILABLE", "trace_saved")
    )
    with pytest.raises(TrajectoryFailure) as error:
        _exercise(_actions([temporary, temporary]), [temporary])
    text = str(error.value)
    assert "trace_saved" in text and '"wait_required": ["lookup_catalog", 5]' in text
    assert "private-formula-canary" not in text


def test_schema_failures_and_model_strings_cannot_leak_or_bloat_diagnostics():
    canary = "private-schema-canary"
    unknown = "model-canary" * 70000
    for actions, exchanges in [
        ([CallTool("lookup_catalog", {"unexpected": canary})], []),
        (
            [CallTool("list_research_folders", {})],
            [ScriptedExchange("list_research_folders", {}, {"unexpected": canary})],
        ),
        ([CallTool(unknown, {})], []),
        ([Finish({}, unknown)], []),
    ]:
        with pytest.raises(TrajectoryFailure) as err:
            _exercise(actions, exchanges)
        text = str(err.value)
        assert canary not in text and "model-canary" not in text
        assert len(text.encode()) <= MAX_FAILURE_DIAGNOSTIC_BYTES


def test_tool_discovery_uses_official_mcp_envelopes():
    safe = _discovered_tools(SAFE_SCOPES)
    all_tools = _discovered_tools(
        SAFE_SCOPES | {ResearchAgentScope.RESEARCH_CANCEL, ResearchAgentScope.TRACKING_STOP}
    )
    assert len(safe) == 15 and len(all_tools) == 18
    assert all_tools.keys() - safe.keys() == {
        "cancel_experiment",
        "cancel_research_batch",
        "stop_forward_test",
    }
    assert all(t.output_schema for t in all_tools.values())
