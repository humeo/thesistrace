from __future__ import annotations

import json
import math
import os
import subprocess
import sys
from base64 import urlsafe_b64decode
from collections.abc import AsyncIterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from decimal import Decimal
from multiprocessing import get_context
from pathlib import Path

import anyio
import pytest
from core_runtime import (
    TEST_RESEARCHER,
    create_initialized_test_app,
    drop_product_schemas,
    isolated_core_settings,
)
from fastapi.testclient import TestClient
from mcp.client import Client
from mcp.client.stdio import StdioServerParameters, stdio_client
from pydantic import TypeAdapter
from research_agent_mcp_runtime import (
    assert_worker_succeeded,
    core_environment,
    publish_current_data,
    run_research_worker_once,
)

from thesistrace._postgres import PostgresDatabase
from thesistrace.data import DatasetLifecycle, MountedGenerationStore
from thesistrace.entrypoints.research_agent_mcp import (
    RESEARCH_CANCEL_ENABLE_ENVIRONMENT,
)
from thesistrace.entrypoints.runtime import (
    CoreSettings,
    core_environment_is_configured,
    open_core_runtime,
)
from thesistrace.entrypoints.schema import initialize_core
from thesistrace.research_definition import default_simulation_costs
from thesistrace.research_run.execution import SupervisedResearchExecutor
from thesistrace.research_run.models import (
    ResearchRunAdmissionCommand,
    ResearchRunAdmissionRejectedOutcome,
)
from thesistrace.research_run.service import ResearchRunService


@pytest.mark.skipif(
    not core_environment_is_configured(),
    reason="the isolated Core PostgreSQL/RustFS runtime is not configured",
)
def test_stdio_research_runs_survive_disconnect_and_real_worker_restarts(
    tmp_path: Path,
) -> None:
    settings = isolated_core_settings(tmp_path / "data")
    settings.data_mount.mkdir(parents=True)
    settings.batch_attempt_control_directory.mkdir(parents=True)
    drop_product_schemas(settings)
    initialize_core(settings.database_url)
    try:
        sessions = publish_current_data(settings)
        _assert_concurrent_rejection_receipt(settings)
        anyio.run(_exercise_research_runs, settings, tmp_path, sessions[54])
    finally:
        drop_product_schemas(settings)


async def _exercise_research_runs(
    settings: CoreSettings,
    tmp_path: Path,
    long_strategy_end: str,
) -> None:
    factor_command = _command("mcp-factor", research_kind="factor_evaluation")
    strategy_command = {
        **_command("mcp-strategy", research_kind="strategy_backtest"),
        "end_date": long_strategy_end,
        "holdings_count": 51,
        "costs": {**default_simulation_costs().model_dump(),
                  "commission_min_cny": "2", "slippage_bps": "15"},
    }
    rejected_command = {**_command("mcp-rejected"), "formula": "unknown_alpha"}

    first_log = tmp_path / "mcp-first.stderr.log"
    async with _mcp_client(settings, first_log) as client:
        discovered = await client.list_tools()
        tool_names = {tool.name for tool in discovered.tools}
        assert {"list_research_runs", "get_research_run", "submit_research_run"} <= (
            tool_names
        )
        assert "cancel_experiment" not in tool_names
        assert "retry_research_run" not in tool_names
        assert all("delete" not in name for name in tool_names)

        factor = await client.call_tool("submit_research_run", factor_command)
        strategy = await client.call_tool("submit_research_run", strategy_command)
        rejected = await client.call_tool("submit_research_run", rejected_command)
        assert factor.is_error is False
        assert strategy.is_error is False
        assert rejected.is_error is True
        assert factor.structured_content == {
            "next_tool": "get_research_run",
            "outcome": "accepted",
            "run_id": factor.structured_content["run_id"],
            "status": "queued",
            "replayed": False,
            "retry_after_seconds": 2,
        }
        assert strategy.structured_content["outcome"] == "accepted"
        assert strategy.structured_content["replayed"] is False
        frozen = await client.call_tool(
            "get_research_run", {"run_id": strategy.structured_content["run_id"]},
        )
        assert frozen.is_error is False
        assert frozen.structured_content["input"]["costs"] == strategy_command["costs"]
        assert rejected.structured_content["outcome"] == "rejected"
        assert rejected.structured_content["issues"][0]["code"] == "UNKNOWN_IDENTIFIER"
        assert rejected.structured_content["replayed"] is False

        queued = await client.call_tool(
            "get_research_run",
            {"run_id": factor.structured_content["run_id"]},
        )
        assert queued.is_error is False
        assert queued.structured_content["status"] == "queued"
        assert queued.structured_content["input"]["formula"] == "close"
        assert queued.structured_content["result_available"] is False
        assert queued.structured_content["retry_after_seconds"] == 2
        _assert_compact_polling_payload(queued.structured_content)
        unavailable_result = await client.call_tool(
            "get_research_run_result",
            {"run_id": factor.structured_content["run_id"], "section": "factor"},
        )
        assert unavailable_result.is_error is True
        assert unavailable_result.structured_content["error"]["code"] == "STATE_CONFLICT"

    first_worker = await anyio.to_thread.run_sync(run_research_worker_once, settings)
    second_worker = await anyio.to_thread.run_sync(run_research_worker_once, settings)
    assert_worker_succeeded(first_worker)
    assert_worker_succeeded(second_worker)

    second_log = tmp_path / "mcp-second.stderr.log"
    async with _mcp_client(settings, second_log) as client:
        factor_replay = await client.call_tool("submit_research_run", factor_command)
        strategy_replay = await client.call_tool("submit_research_run", strategy_command)
        rejected_replay = await client.call_tool("submit_research_run", rejected_command)
        conflict = await client.call_tool(
            "submit_research_run",
            {**rejected_command, "formula": "close"},
        )

        assert factor_replay.structured_content["run_id"] == factor.structured_content["run_id"]
        assert strategy_replay.structured_content["run_id"] == (
            strategy.structured_content["run_id"]
        )
        assert factor_replay.structured_content["status"] == "succeeded"
        assert strategy_replay.structured_content["status"] == "succeeded"
        assert factor_replay.structured_content["replayed"] is True
        assert strategy_replay.structured_content["replayed"] is True
        assert factor_replay.structured_content["retry_after_seconds"] is None
        assert rejected_replay.structured_content["outcome"] == "rejected"
        assert rejected_replay.structured_content["replayed"] is True
        assert conflict.is_error is True
        assert conflict.structured_content["error"]["code"] == "IDEMPOTENCY_CONFLICT"
        assert conflict.structured_content["error"]["retryable"] is False

        factor_detail = await _poll_terminal(
            client,
            str(factor.structured_content["run_id"]),
        )
        strategy_detail = await _poll_terminal(
            client,
            str(strategy.structured_content["run_id"]),
        )
        assert factor_detail["result_available"] is True
        assert factor_detail["available_result_sections"] == [
            "factor", "factor_observations", "factor_periods", "provenance",
            "common_input_observations",
        ]
        assert strategy_detail["result_available"] is True
        assert strategy_detail["available_result_sections"] == [
            "strategy_history_reads",
            "strategy_framework", "strategy_targets", "strategy_orders", "strategy_child_orders",
            "strategy_fills", "strategy_adjustments", "strategy_execution_constraints",
            "daily_holdings_status", "daily_holdings",
            "strategy_summary",
            "strategy_observations",
            "terminal_strategy_state",
            "terminal_positions",
            "provenance",
            "common_input_observations",
        ]
        assert factor_detail["retry_after_seconds"] is None
        assert strategy_detail["retry_after_seconds"] is None
        _assert_compact_polling_payload(factor_detail)
        _assert_compact_polling_payload(strategy_detail)

        (
            observation_page,
            position_page,
            strategy_summary,
            terminal_state,
        ) = await _assert_first_semantic_result_pages(
            client,
            factor_run_id=str(factor.structured_content["run_id"]),
            strategy_run_id=str(strategy.structured_content["run_id"]),
            strategy_command=strategy_command,
        )
        observation_cursor = observation_page["next_cursor"]
        position_cursor = position_page["next_cursor"]
        assert isinstance(observation_cursor, str)
        assert isinstance(position_cursor, str)

        first_page = await client.call_tool("list_research_runs", {"limit": 1})
        assert first_page.is_error is False
        assert len(first_page.structured_content["items"]) == 1
        cursor = first_page.structured_content["next_cursor"]
        assert isinstance(cursor, str)
        second_page = await client.call_tool(
            "list_research_runs",
            {"limit": 1, "cursor": cursor},
        )
        assert second_page.is_error is False
        assert second_page.structured_content["items"][0]["id"] != (
            first_page.structured_content["items"][0]["id"]
        )
        wrong_filter = await client.call_tool(
            "list_research_runs",
            {
                "limit": 1,
                "cursor": cursor,
                "research_kind": "factor_evaluation",
            },
        )
        assert wrong_filter.is_error is True
        assert wrong_filter.structured_content["error"]["code"] == "INVALID_INPUT"

        missing = await client.call_tool(
            "get_research_run",
            {"run_id": "run_missing"},
        )
        assert missing.is_error is True
        assert missing.structured_content["error"]["code"] == "NOT_FOUND"

        recovery = await client.call_tool(
            "submit_research_run",
            _command("mcp-worker-recovery", research_kind="strategy_backtest"),
        )
        assert recovery.is_error is False
        assert recovery.structured_content["status"] == "queued"

    _assert_polling_does_not_read_result(
        settings,
        str(factor.structured_content["run_id"]),
    )
    lost_worker = await anyio.to_thread.run_sync(_run_worker_lost_after_claim, settings)
    assert lost_worker.returncode == 17, {
        "stdout": lost_worker.stdout[-4096:],
        "stderr": lost_worker.stderr[-4096:],
    }
    _expire_active_attempt(settings, str(recovery.structured_content["run_id"]))
    replacement_worker = await anyio.to_thread.run_sync(run_research_worker_once, settings)
    assert_worker_succeeded(replacement_worker)

    await anyio.to_thread.run_sync(_seed_pagination_runs, settings, 48)
    third_log = tmp_path / "mcp-third.stderr.log"
    async with _mcp_client(settings, third_log) as client:
        recovered = await _poll_terminal(
            client,
            str(recovery.structured_content["run_id"]),
        )
        assert recovered["status"] == "succeeded"

        observation_tail = await client.call_tool(
            "get_research_run_result",
            {
                "run_id": strategy.structured_content["run_id"],
                "section": "strategy_observations",
                "limit": 50,
                "cursor": observation_cursor,
            },
        )
        assert observation_tail.is_error is False
        assert len(observation_tail.structured_content["items"]) == 5
        assert observation_tail.structured_content["next_cursor"] is None
        observation_sessions = [
            item["session"]
            for item in observation_page["items"] + observation_tail.structured_content["items"]
        ]
        assert len(observation_sessions) == len(set(observation_sessions)) == 55
        assert observation_sessions == sorted(observation_sessions)
        last_observation = observation_tail.structured_content["items"][-1]
        assert terminal_state["session"] == last_observation["session"]
        assert terminal_state["net_nav"] == last_observation["net_nav"]
        comparison = strategy_summary["comparison"]
        assert comparison["status"] == "available"
        assert comparison["benchmark"]["id"] == "csi300-price-index-open"
        assert comparison["benchmark"]["display_name"] == "沪深300"
        assert comparison["entry"]["session"] == strategy_summary["entry_session"]
        assert comparison["terminal"]["session"] == terminal_state["session"]
        initial_cash = Decimal(strategy_summary["initial_cash_cny"])
        assert math.isclose(
            comparison["metrics"]["net_strategy_cumulative_return"],
            float(Decimal(last_observation["net_nav"]) / initial_cash - Decimal(1)),
            rel_tol=0,
            abs_tol=1e-12,
        )
        assert math.isclose(
            comparison["metrics"]["benchmark_cumulative_return"],
            float(
                Decimal(comparison["terminal"]["benchmark_open_level"])
                / Decimal(comparison["entry"]["benchmark_open_level"])
                - Decimal(1)
            ),
            rel_tol=0,
            abs_tol=1e-12,
        )

        position_tail = await client.call_tool(
            "get_research_run_result",
            {
                "run_id": strategy.structured_content["run_id"],
                "section": "terminal_positions",
                "limit": 50,
                "cursor": position_cursor,
            },
        )
        assert position_tail.is_error is False
        assert len(position_tail.structured_content["items"]) == 1
        assert position_tail.structured_content["next_cursor"] is None
        instrument_ids = [
            item["instrument_id"]
            for item in position_page["items"] + position_tail.structured_content["items"]
        ]
        assert len(instrument_ids) == len(set(instrument_ids)) == 51
        assert instrument_ids == sorted(instrument_ids)

        wrong_section_cursor = await client.call_tool(
            "get_research_run_result",
            {
                "run_id": strategy.structured_content["run_id"],
                "section": "terminal_positions",
                "cursor": observation_cursor,
            },
        )
        assert wrong_section_cursor.is_error is True
        assert wrong_section_cursor.structured_content["error"]["code"] == "INVALID_INPUT"
        wrong_run_cursor = await client.call_tool(
            "get_research_run_result",
            {
                "run_id": recovery.structured_content["run_id"],
                "section": "strategy_observations",
                "cursor": observation_cursor,
            },
        )
        assert wrong_run_cursor.is_error is True
        assert wrong_run_cursor.structured_content["error"]["code"] == "INVALID_INPUT"
        tampered_result_cursor = await client.call_tool(
            "get_research_run_result",
            {
                "run_id": strategy.structured_content["run_id"],
                "section": "strategy_observations",
                "cursor": _tamper_cursor(observation_cursor),
            },
        )
        assert tampered_result_cursor.is_error is True
        assert tampered_result_cursor.structured_content["error"]["code"] == "INVALID_INPUT"

        default_page = await client.call_tool("list_research_runs", {})
        assert default_page.is_error is False
        assert len(default_page.structured_content["items"]) == 20
        assert isinstance(default_page.structured_content["next_cursor"], str)

        large_page = await client.call_tool("list_research_runs", {"limit": 50})
        assert large_page.is_error is False
        assert 0 < len(large_page.structured_content["items"]) < 50
        assert (
            len(
                json.dumps(
                    large_page.structured_content, ensure_ascii=False, separators=(",", ":")
                ).encode()
            )
            <= 32 * 1024
        )
        stable_cursor = large_page.structured_content["next_cursor"]
        assert isinstance(stable_cursor, str)
        first_ids = [item["id"] for item in large_page.structured_content["items"]]
        assert first_ids == sorted(first_ids)
        decoded_cursor = urlsafe_b64decode(stable_cursor)
        assert b"created_at" not in decoded_cursor
        assert b"folder_id" not in decoded_cursor
        assert all(run_id.encode() not in decoded_cursor for run_id in first_ids)

        invalid_limit = await client.call_tool("list_research_runs", {"limit": 51})
        assert invalid_limit.is_error is True
        assert invalid_limit.structured_content["error"]["code"] == "INVALID_INPUT"
        tampered_cursor = _tamper_cursor(stable_cursor)
        tampered = await client.call_tool(
            "list_research_runs",
            {"limit": 50, "cursor": tampered_cursor},
        )
        assert tampered.is_error is True
        assert tampered.structured_content["error"]["code"] == "INVALID_INPUT"

    fourth_log = tmp_path / "mcp-fourth.stderr.log"
    async with _mcp_client(settings, fourth_log) as client:
        final_page = await client.call_tool(
            "list_research_runs",
            {"limit": 50, "cursor": stable_cursor},
        )
        assert final_page.is_error is False
        assert len(final_page.structured_content["items"]) == 51 - len(first_ids)
        assert (
            len(
                json.dumps(
                    final_page.structured_content, ensure_ascii=False, separators=(",", ":")
                ).encode()
            )
            <= 32 * 1024
        )
        final_ids = [item["id"] for item in final_page.structured_content["items"]]
        assert len(set(first_ids + final_ids)) == 51
        assert first_ids + final_ids == sorted(first_ids + final_ids)
        assert final_page.structured_content["next_cursor"] is None

        wrong_filter_after_restart = await client.call_tool(
            "list_research_runs",
            {
                "limit": 50,
                "cursor": stable_cursor,
                "research_kind": "factor_evaluation",
            },
        )
        assert wrong_filter_after_restart.is_error is True
        assert wrong_filter_after_restart.structured_content["error"]["code"] == "INVALID_INPUT"

        cancel_target = await client.call_tool(
            "submit_research_run",
            _command("mcp-cancel-target", research_kind="factor_evaluation"),
        )
        conflict_target = await client.call_tool(
            "submit_research_run",
            _command("mcp-cancel-conflict-target", research_kind="factor_evaluation"),
        )
        denied_cancel = await client.call_tool(
            "cancel_experiment",
            {
                "id": cancel_target.structured_content["run_id"],
                "request_id": "mcp.~cancel-request",
            },
        )
        assert denied_cancel.is_error is True
        assert denied_cancel.structured_content["error"]["code"] == "FORBIDDEN"
        still_queued = await client.call_tool(
            "get_research_run",
            {"run_id": cancel_target.structured_content["run_id"]},
        )
        assert still_queued.structured_content["status"] == "queued"

    _prioritize_run_for_worker(
        settings,
        str(cancel_target.structured_content["run_id"]),
    )
    process_context = get_context("spawn")
    prepared = process_context.Event()
    release_worker = process_context.Event()
    worker_process = process_context.Process(
        target=_run_barrier_worker,
        args=(settings, prepared, release_worker),
    )
    worker_process.start()
    try:
        assert await anyio.to_thread.run_sync(prepared.wait, 20)

        fifth_log = tmp_path / "mcp-fifth-cancel-enabled.stderr.log"
        async with _mcp_client(
            settings,
            fifth_log,
            enable_research_cancel=True,
        ) as client:
            tools = {tool.name: tool for tool in (await client.list_tools()).tools}
            cancel_tool = tools["cancel_experiment"]
            assert cancel_tool.annotations is not None
            assert cancel_tool.annotations.read_only_hint is False
            assert cancel_tool.annotations.destructive_hint is True
            assert cancel_tool.annotations.idempotent_hint is True
            assert cancel_tool.annotations.open_world_hint is False

            rejected_confirmation = await client.call_tool(
                "cancel_experiment",
                {
                    "id": cancel_target.structured_content["run_id"],
                    "request_id": "mcp.~cancel-request",
                    "confirmation_token": "host-confirmation-is-not-authority",
                },
            )
            assert rejected_confirmation.is_error is True
            assert rejected_confirmation.structured_content["error"]["code"] == "INVALID_INPUT"

            missing_cancel = await client.call_tool(
                "cancel_experiment",
                {"id": "run_missing", "request_id": "mcp-cancel-missing"},
            )
            assert missing_cancel.is_error is True
            assert missing_cancel.structured_content["error"]["code"] == "NOT_FOUND"

            for bad_key in (" space", "x" * 129):
                invalid = await client.call_tool("cancel_experiment", {
                    "id": cancel_target.structured_content["run_id"], "request_id": bad_key,
                })
                assert invalid.is_error
                assert invalid.structured_content["error"]["code"] == "INVALID_INPUT"
                assert invalid.structured_content["error"]["path"] == "/request_id"

            cancelled = await client.call_tool(
                "cancel_experiment",
                {
                    "id": cancel_target.structured_content["run_id"],
                    "request_id": "mcp.~cancel-request",
                },
            )
            assert cancelled.is_error is False
            expected = {
                "experiment_id": cancel_target.structured_content["run_id"],
                "request_id": "mcp.~cancel-request",
                "state": "cancelling",
                "replayed": False,
            }
            assert cancelled.structured_content == expected
            with TestClient(create_initialized_test_app(settings)) as rest:
                replay = rest.post(
                    f"/api/experiments/{expected['experiment_id']}/cancel",
                    json={"request_id": expected["request_id"]},
                )
            assert replay.status_code == 200
            assert replay.json() == {**expected, "replayed": True}

            concurrent_replays = await _concurrent_stdio_cancel_replays(
                settings,
                tmp_path,
                run_id=str(cancel_target.structured_content["run_id"]),
                request_id="mcp.~cancel-request",
            )
            assert all(not result.is_error for result in concurrent_replays)
            assert all(
                result.structured_content == {**expected, "replayed": True}
                for result in concurrent_replays
            )

            idempotency_conflict = await client.call_tool(
                "cancel_experiment",
                {
                    "id": conflict_target.structured_content["run_id"],
                    "request_id": "mcp.~cancel-request",
                },
            )
            assert idempotency_conflict.is_error is True
            assert idempotency_conflict.structured_content["error"]["code"] == (
                "IDEMPOTENCY_CONFLICT"
            )

            _install_transient_cancel_failure(settings)
            try:
                temporarily_unavailable = await client.call_tool(
                    "cancel_experiment",
                    {
                        "id": conflict_target.structured_content["run_id"],
                        "request_id": "mcp-cancel-temporary",
                    },
                )
            finally:
                _remove_transient_cancel_failure(settings)
            assert temporarily_unavailable.is_error is True
            assert temporarily_unavailable.structured_content["error"]["code"] == (
                "TEMPORARILY_UNAVAILABLE"
            )
            assert temporarily_unavailable.structured_content["error"]["retryable"] is True
            assert temporarily_unavailable.structured_content["error"]["retry_after_ms"] == 2000
            assert temporarily_unavailable.structured_content["error"]["trace_id"]

            conflict_target_detail = await client.call_tool(
                "get_research_run",
                {"run_id": conflict_target.structured_content["run_id"]},
            )
            assert conflict_target_detail.structured_content["status"] == "queued"

            published_receipt = await client.call_tool(
                "cancel_experiment",
                {
                    "id": factor.structured_content["run_id"],
                    "request_id": "mcp-cancel-terminal",
                },
            )
            assert published_receipt.is_error is False
            assert published_receipt.structured_content["state"] == "succeeded"
    finally:
        release_worker.set()
        await _join_or_stop_worker_process(worker_process)
    assert worker_process.exitcode == 0

    sixth_log = tmp_path / "mcp-sixth-cancel-replay.stderr.log"
    async with _mcp_client(
        settings,
        sixth_log,
        enable_research_cancel=True,
    ) as client:
        replay = await client.call_tool(
            "cancel_experiment",
            {
                "id": cancel_target.structured_content["run_id"],
                "request_id": "mcp.~cancel-request",
            },
        )
        assert replay.is_error is False
        assert replay.structured_content == {**expected, "replayed": True}
        stable_cancelled = await client.call_tool(
            "get_research_run",
            {"run_id": cancel_target.structured_content["run_id"]},
        )
        assert stable_cancelled.structured_content["status"] == "cancelled"


async def _assert_first_semantic_result_pages(
    client: Client,
    *,
    factor_run_id: str,
    strategy_run_id: str,
    strategy_command: dict[str, object],
) -> tuple[
    dict[str, object],
    dict[str, object],
    dict[str, object],
    dict[str, object],
]:
    factor = await client.call_tool(
        "get_research_run_result",
        {"run_id": factor_run_id, "section": "factor"},
    )
    assert factor.is_error is False
    assert factor.structured_content["research_kind"] == "factor_evaluation"
    assert factor.structured_content["units"] == {
        "horizon": "research_sessions",
        "ic": "correlation",
        "rank_ic": "rank_correlation",
        "quantile_returns": "decimal_return",
        "top_bottom_return": "decimal_return",
    }
    assert factor.structured_content["missing_values"] == {
        "unavailable_optional_metric": "null",
        "observed_zero_is_missing": False,
    }
    horizons = factor.structured_content["factor"]["horizons"]
    assert set(horizons) == {"1", "5", "20"}
    assert [horizons[name]["horizon"] for name in ("1", "5", "20")] == [1, 5, 20]
    assert all(horizons[name]["coverage"]["signal_session_count"] > 0 for name in horizons)
    _assert_optional_numbers_are_finite(factor.structured_content)

    factor_provenance = await client.call_tool(
        "get_research_run_result",
        {"run_id": factor_run_id, "section": "provenance"},
    )
    assert factor_provenance.is_error is False
    assert factor_provenance.structured_content["authoring_input"]["formula"] == "close"
    _assert_public_result_payload(factor_provenance.structured_content)

    incompatible = await client.call_tool(
        "get_research_run_result",
        {"run_id": factor_run_id, "section": "strategy_summary"},
    )
    assert incompatible.is_error is True
    assert incompatible.structured_content["error"]["code"] == "STATE_CONFLICT"

    strategy_factor = await client.call_tool(
        "get_research_run_result",
        {"run_id": strategy_run_id, "section": "factor"},
    )
    assert strategy_factor.is_error is True
    assert strategy_factor.structured_content["error"]["code"] == "STATE_CONFLICT"

    summary = await client.call_tool(
        "get_research_run_result",
        {"run_id": strategy_run_id, "section": "strategy_summary"},
    )
    assert summary.is_error is False
    assert summary.structured_content["comparison"]["status"] == "available"
    assert summary.structured_content["comparison"]["benchmark"]["id"] == (
        "csi300-price-index-open"
    )
    assert "curves" not in summary.structured_content["comparison"]
    _assert_optional_numbers_are_finite(summary.structured_content)

    observations = await client.call_tool(
        "get_research_run_result",
        {
            "run_id": strategy_run_id,
            "section": "strategy_observations",
            "limit": 50,
        },
    )
    assert observations.is_error is False
    assert len(observations.structured_content["items"]) == 50
    assert isinstance(observations.structured_content["next_cursor"], str)
    decoded_observation_cursor = urlsafe_b64decode(
        observations.structured_content["next_cursor"]
    )
    assert strategy_run_id.encode() not in decoded_observation_cursor
    assert b"strategy_observations" not in decoded_observation_cursor
    assert len(json.dumps(observations.structured_content).encode()) < 64 * 1024

    terminal = await client.call_tool(
        "get_research_run_result",
        {"run_id": strategy_run_id, "section": "terminal_strategy_state"},
    )
    assert terminal.is_error is False
    assert "positions" not in terminal.structured_content
    assert terminal.structured_content["session"] == strategy_command["end_date"]

    positions = await client.call_tool(
        "get_research_run_result",
        {"run_id": strategy_run_id, "section": "terminal_positions", "limit": 50},
    )
    assert positions.is_error is False
    assert len(positions.structured_content["items"]) == 50
    assert isinstance(positions.structured_content["next_cursor"], str)

    provenance = await client.call_tool(
        "get_research_run_result",
        {"run_id": strategy_run_id, "section": "provenance"},
    )
    assert provenance.is_error is False
    assert provenance.structured_content["authoring_input"] == {
        "volatility_window": 20, "weighting": "equal_weight",
        "strategy_mode": "framework",
        "modules": {
            "universe_selection": "dataset_universe/v1", "alpha": "alpha_formula/v1",
            "portfolio_construction": "periodic_top_n/v1", "risk_management": "no_risk/v1",
        },
        "costs": strategy_command["costs"],
        "formula": strategy_command["formula"],
        "hypothesis": strategy_command["hypothesis"],
        "start_date": strategy_command["start_date"],
        "end_date": strategy_command["end_date"],
        "universe": strategy_command["universe"],
        "neutralization": strategy_command["neutralization"],
        "research_kind": "strategy_backtest",
        "initial_cash_cny": "10000000",
        "holdings_count": 51,
        "selection_every_sessions": 1,
        "exposure_expression": "1",
    }
    assert provenance.structured_content["data"]["data_through_session"] >= (
        strategy_command["end_date"]
    )
    _assert_public_result_payload(provenance.structured_content)

    malformed = await client.call_tool(
        "get_research_run_result",
        {"run_id": strategy_run_id, "section": "strategy_summary", "limit": 20},
    )
    assert malformed.is_error is True
    assert malformed.structured_content["error"]["code"] == "INVALID_INPUT"
    missing = await client.call_tool(
        "get_research_run_result",
        {"run_id": "run_missing", "section": "factor"},
    )
    assert missing.is_error is True
    assert missing.structured_content["error"]["code"] == "NOT_FOUND"
    return (
        observations.structured_content,
        positions.structured_content,
        summary.structured_content,
        terminal.structured_content,
    )


def _assert_public_result_payload(payload: dict[str, object]) -> None:
    serialized = json.dumps(payload, sort_keys=True).lower()
    for private_name in (
        "manifest",
        "partition",
        "rustfs",
        "object_key",
        "checkpoint",
        "attempt",
        "lease",
        "recovery",
        "sql",
        "path",
    ):
        assert private_name not in serialized


def _assert_optional_numbers_are_finite(value: object) -> None:
    if isinstance(value, dict):
        for item in value.values():
            _assert_optional_numbers_are_finite(item)
    elif isinstance(value, list):
        for item in value:
            _assert_optional_numbers_are_finite(item)
    elif isinstance(value, float):
        assert math.isfinite(value)


async def _poll_terminal(client: Client, run_id: str) -> dict[str, object]:
    with anyio.fail_after(10):
        while True:
            response = await client.call_tool("get_research_run", {"run_id": run_id})
            assert response.is_error is False
            detail = response.structured_content
            if detail["status"] in {"succeeded", "failed", "cancelled"}:
                return detail
            await anyio.sleep(0)


def _assert_compact_polling_payload(payload: dict[str, object]) -> None:
    serialized = str(payload).lower()
    assert "result" not in payload
    for private_name in (
        "manifest",
        "checkpoint",
        "attempt",
        "lease",
        "object_key",
        "sql",
        "path",
    ):
        assert private_name not in serialized


class _PublicationReadForbidden:
    def read(self, _published_ref: object) -> object:
        raise AssertionError("compact ResearchRun polling must not read the Result bundle")


def _assert_polling_does_not_read_result(settings: CoreSettings, run_id: str) -> None:
    database = PostgresDatabase(settings.database_url)
    database.open()
    try:
        service = ResearchRunService(
            database,
            publication=_PublicationReadForbidden(),  # type: ignore[arg-type]
        )
        detail = service.get_polling_detail(
            TEST_RESEARCHER.researcher_id,
            run_id,
        )
        assert detail is not None
        assert detail.status == "succeeded"
        assert detail.result_available is True
    finally:
        database.close()


def _run_worker_lost_after_claim(
    settings: CoreSettings,
) -> subprocess.CompletedProcess[str]:
    program = (
        "import os\n"
        "from thesistrace.entrypoints.runtime import CoreSettings, open_core_runtime\n"
        "with open_core_runtime(CoreSettings.from_environment()) as runtime:\n"
        "    runtime.research_runs.process_next(on_claim=lambda *_args: os._exit(17))\n"
    )
    return subprocess.run(
        [sys.executable, "-c", program],
        check=False,
        capture_output=True,
        text=True,
        timeout=30,
        cwd=Path.cwd(),
        env={**os.environ, **core_environment(settings)},
    )


def _expire_active_attempt(settings: CoreSettings, run_id: str) -> None:
    database = PostgresDatabase(settings.database_url)
    database.open()
    try:
        with database.transaction() as transaction:
            expired = transaction.execute(
                """
                UPDATE research_runs.attempts
                SET lease_expires_at = now() - interval '1 second'
                WHERE run_id = %s AND status = 'running'
                """,
                (run_id,),
            )
        assert expired.rowcount == 1
    finally:
        database.close()


def _seed_pagination_runs(settings: CoreSettings, count: int) -> None:
    with open_core_runtime(settings) as runtime:
        for index in range(count):
            if index % 10 == 0:
                # Pagination covers historical admissions across multiple days.
                with runtime.database.transaction() as transaction:
                    transaction.execute("""UPDATE research_runs.run_ownership
                        SET created_at = created_at - interval '1 day'""")
            command = TypeAdapter(ResearchRunAdmissionCommand).validate_python(
                _command(
                    f"mcp-pagination-{index}",
                    research_kind="factor_evaluation",
                )
                | {"name": "📚" * 200}
            )
            outcome = runtime.research_runs.admit_with_outcome(
                TEST_RESEARCHER.researcher_id,
                command,
            )
            assert outcome.outcome == "accepted"
    database = PostgresDatabase(settings.database_url)
    database.open()
    try:
        with database.transaction() as transaction:
            updated = transaction.execute(
                """
                UPDATE research_runs.runs
                SET created_at = '2026-08-26T00:00:00+00'::timestamptz
                """
            )
        assert updated.rowcount == count + 3
    finally:
        database.close()


def _tamper_cursor(cursor: str) -> str:
    index = len(cursor) // 2
    replacement = "A" if cursor[index] != "A" else "B"
    return f"{cursor[:index]}{replacement}{cursor[index + 1:]}"


def _prioritize_run_for_worker(settings: CoreSettings, run_id: str) -> None:
    database = PostgresDatabase(settings.database_url)
    database.open()
    try:
        with database.transaction() as transaction:
            updated = transaction.execute(
                """
                UPDATE research_runs.runs
                SET created_at = '2026-08-25T00:00:00+00'::timestamptz
                WHERE id = %s AND status = 'queued'
                """,
                (run_id,),
            )
        assert updated.rowcount == 1
    finally:
        database.close()


def _assert_concurrent_rejection_receipt(settings: CoreSettings) -> None:
    command = TypeAdapter(ResearchRunAdmissionCommand).validate_python(
        {**_command("mcp-concurrent-rejection"), "formula": "unknown_alpha"}
    )
    with open_core_runtime(settings) as runtime:
        with ThreadPoolExecutor(max_workers=8) as executor:
            outcomes = list(
                executor.map(
                    lambda _index: runtime.research_runs.admit_with_outcome(
                        TEST_RESEARCHER.researcher_id,
                        command,
                    ),
                    range(8),
                )
            )
    assert all(isinstance(outcome, ResearchRunAdmissionRejectedOutcome) for outcome in outcomes)
    assert sum(not outcome.replayed for outcome in outcomes) == 1
    assert sum(outcome.replayed for outcome in outcomes) == 7
    database = PostgresDatabase(settings.database_url)
    database.open()
    try:
        with database.transaction() as transaction:
            row = transaction.execute(
                """
                SELECT count(*) AS receipt_count,
                       count(run_id) AS run_count
                FROM research_runs.admission_requests
                WHERE request_id = 'mcp-concurrent-rejection'
                """
            ).fetchone()
        assert row == {"receipt_count": 1, "run_count": 0}
    finally:
        database.close()


def _run_barrier_worker(settings: CoreSettings, prepared, release_worker) -> None:
    def pause_after_prepare(stage: str, _run_id: str) -> None:
        if stage == "prepared":
            prepared.set()
            assert release_worker.wait(timeout=30)

    with open_core_runtime(settings) as runtime:
        worker = ResearchRunService(
            runtime.database,
            dataset_lifecycle=DatasetLifecycle(runtime.database, settings.data_mount),
            generation_store=MountedGenerationStore(settings.data_mount),
            publication=runtime.publication,
            execution=SupervisedResearchExecutor(settings.data_mount),
            progress=pause_after_prepare,
        )
        assert worker.process_next() is True


async def _join_or_stop_worker_process(process) -> None:
    await anyio.to_thread.run_sync(process.join, 30)
    if process.is_alive():
        process.terminate()
        await anyio.to_thread.run_sync(process.join, 5)
    if process.is_alive():
        process.kill()
        await anyio.to_thread.run_sync(process.join, 5)


async def _concurrent_stdio_cancel_replays(
    settings: CoreSettings,
    tmp_path: Path,
    *,
    run_id: str,
    request_id: str,
) -> list[object]:
    results: list[object] = []

    async def replay(index: int) -> None:
        async with _mcp_client(
            settings,
            tmp_path / f"mcp-concurrent-cancel-{index}.stderr.log",
            enable_research_cancel=True,
        ) as client:
            results.append(
                await client.call_tool(
                    "cancel_experiment",
                    {"id": run_id, "request_id": request_id},
                )
            )

    async with anyio.create_task_group() as task_group:
        for index in range(4):
            task_group.start_soon(replay, index)
    return results


@asynccontextmanager
async def _mcp_client(
    settings: CoreSettings,
    stderr_path: Path,
    *,
    enable_research_cancel: bool = False,
    environment: dict[str, str] | None = None,
) -> AsyncIterator[Client]:
    executable = Path(sys.executable).with_name("thesistrace-research-agent-mcp")
    stderr_path.parent.mkdir(parents=True, exist_ok=True)
    with stderr_path.open("w+") as errlog:
        async with Client(
            stdio_client(
                StdioServerParameters(
                    command=str(executable),
                    cwd=Path.cwd(),
                    env={
                        **core_environment(settings),
                        **({} if environment is None else environment),
                        **(
                            {RESEARCH_CANCEL_ENABLE_ENVIRONMENT: "true"}
                            if enable_research_cancel
                            else {}
                        ),
                    },
                ),
                errlog=errlog,
            )
        ) as client:
            yield client


def _install_transient_cancel_failure(settings: CoreSettings) -> None:
    database = PostgresDatabase(settings.database_url)
    database.open()
    try:
        with database.transaction() as transaction:
            transaction.execute(
                """
                CREATE FUNCTION research_runs.reject_stdio_cancel_transiently()
                RETURNS trigger
                LANGUAGE plpgsql AS $$
                BEGIN
                    IF OLD.status = 'queued' AND NEW.status = 'cancelled' THEN
                        RAISE EXCEPTION 'injected stdio cancellation dependency failure'
                            USING ERRCODE = '08006';
                    END IF;
                    RETURN NEW;
                END
                $$;
                CREATE TRIGGER reject_stdio_cancel_transiently
                BEFORE UPDATE ON research_runs.runs
                FOR EACH ROW
                EXECUTE FUNCTION research_runs.reject_stdio_cancel_transiently();
                """
            )
    finally:
        database.close()


def _remove_transient_cancel_failure(settings: CoreSettings) -> None:
    database = PostgresDatabase(settings.database_url)
    database.open()
    try:
        with database.transaction() as transaction:
            transaction.execute(
                """
                DROP TRIGGER reject_stdio_cancel_transiently ON research_runs.runs;
                DROP FUNCTION research_runs.reject_stdio_cancel_transiently();
                """
            )
    finally:
        database.close()


def _command(request_id: str, *, research_kind: str = "strategy_backtest") -> dict[str, object]:
    command: dict[str, object] = {
        "request_id": request_id,
        "folder_id": "folder_default",
        "name": "MCP Research",
        "formula": "close",
        "hypothesis": "Close prices preserve a stable cross-sectional signal.",
        "start_date": "2026-08-03",
        "end_date": "2026-08-04",
        "universe": "top300",
        "neutralization": "none",
        "research_kind": research_kind,
    }
    if research_kind == "strategy_backtest":
        command.update({"volatility_window": 20, "weighting": "equal_weight",
            "initial_cash_cny": "10000000", "holdings_count": 1, "selection_every_sessions": 1,
        })
    return command


@pytest.mark.skipif(
    not core_environment_is_configured(),
    reason="the isolated Core PostgreSQL/RustFS runtime is not configured",
)
def test_mcp_daily_field_catalog_and_submission_complete_through_real_worker(
    tmp_path: Path,
) -> None:
    settings = isolated_core_settings(tmp_path / "data")
    settings.data_mount.mkdir(parents=True)
    settings.batch_attempt_control_directory.mkdir(parents=True)
    drop_product_schemas(settings)
    initialize_core(settings.database_url)
    try:
        publish_current_data(settings, daily_fields=True)
        anyio.run(_exercise_daily_fields, settings, tmp_path)
    finally:
        drop_product_schemas(settings)


async def _exercise_daily_fields(settings: CoreSettings, tmp_path: Path) -> None:
    async with _mcp_client(settings, tmp_path / "mcp-daily.stderr.log") as client:
        catalog = await client.call_tool("get_alpha_catalog", {
            "identifiers": ["close_raw", "pe", "turnover_rate"],
        })
        assert catalog.is_error is False
        assert {field["identifier"] for field in catalog.structured_content["fields"]} == {
            "close_raw", "pe", "turnover_rate",
        }
        accepted = await client.call_tool("submit_research_run", {
            **_command("mcp-daily-fields"), "formula": "rank(close_raw / pe + turnover_rate)",
        })
        assert accepted.is_error is False
        assert accepted.structured_content["outcome"] == "accepted"
        run_id = accepted.structured_content["run_id"]
    worker = await anyio.to_thread.run_sync(run_research_worker_once, settings)
    assert_worker_succeeded(worker)
    async with _mcp_client(settings, tmp_path / "mcp-daily-result.stderr.log") as client:
        detail = await client.call_tool("get_research_run", {"run_id": run_id})
        assert detail.is_error is False
        assert detail.structured_content["status"] == "succeeded"
        assert detail.structured_content["result_available"] is True


@pytest.mark.skipif(
    not core_environment_is_configured(),
    reason="the isolated Core PostgreSQL/RustFS runtime is not configured",
)
@pytest.mark.parametrize("ttm", [False, True])
def test_mcp_statement_fields_complete_through_real_worker(
    tmp_path: Path, ttm: bool,
) -> None:
    from test_core_current_head_research_run_execution import _publish_composite_head

    settings = isolated_core_settings(tmp_path / "data")
    settings.data_mount.mkdir(parents=True)
    settings.batch_attempt_control_directory.mkdir(parents=True)
    drop_product_schemas(settings)
    initialize_core(settings.database_url)
    from thesistrace.researcher import ResearcherService

    database = PostgresDatabase(settings.database_url)
    database.open()
    try:
        ResearcherService(database).bootstrap(TEST_RESEARCHER)
    finally:
        database.close()
    try:
        _publish_composite_head(
            settings,
            sessions=("2010-01-04", "2010-04-20", "2010-04-21",
                      "2026-08-03", "2026-08-04", "2026-08-05"),
            all_market_fields=True,
        )
        anyio.run(_exercise_statement_fields, settings, tmp_path, ttm)
    finally:
        drop_product_schemas(settings)


async def _exercise_statement_fields(settings: CoreSettings, tmp_path: Path, ttm: bool) -> None:
    identifiers = (["revenue_ttm", "operating_cash_flow_ttm", "cash_paid_capex_ttm"] if ttm else
                   ["monetary_funds", "cash_equivalents", "contract_liabilities"])
    formula = ("rank(operating_cash_flow_ttm - cash_paid_capex_ttm)" if ttm else
               "rank((monetary_funds + cash_equivalents) / assets)")
    async with _mcp_client(settings, tmp_path / "mcp-stocks.stderr.log") as client:
        catalog = await client.call_tool("get_alpha_catalog", {
            "identifiers": identifiers,
        })
        assert catalog.is_error is False
        fields = {field["identifier"]: field for field in catalog.structured_content["fields"]}
        assert set(fields) == set(identifiers)
        assert all(field["unit"] == "CNY" for field in fields.values())
        if ttm:
            assert all(field["report_period_selection"] == "latest_visible_ttm"
                       for field in fields.values())
        else:
            assert fields["cash_equivalents"]["report_period_selection"] == (
                "latest_visible_quarterly_or_annual"
            )
            assert fields["contract_liabilities"]["applicable_company_types"] == ["1", "2", "4"]
        accepted = await client.call_tool("submit_research_run", {
            **_command("mcp-statement-stocks"),
            "formula": formula,
        })
        assert accepted.is_error is False
        assert accepted.structured_content["outcome"] == "accepted", accepted.structured_content
        run_id = accepted.structured_content["run_id"]
    worker = await anyio.to_thread.run_sync(run_research_worker_once, settings)
    assert_worker_succeeded(worker)
    async with _mcp_client(settings, tmp_path / "mcp-stocks-result.stderr.log") as client:
        detail = await client.call_tool("get_research_run", {"run_id": run_id})
        assert detail.is_error is False
        assert detail.structured_content["status"] == "succeeded"
        assert detail.structured_content["result_available"] is True


@pytest.mark.skipif(
    not core_environment_is_configured(),
    reason="the isolated Core PostgreSQL/RustFS runtime is not configured",
)
def test_mcp_indicator_catalog_and_submission_complete_through_real_worker(tmp_path: Path) -> None:
    settings = isolated_core_settings(tmp_path / "data")
    settings.data_mount.mkdir(parents=True)
    settings.batch_attempt_control_directory.mkdir(parents=True)
    drop_product_schemas(settings)
    initialize_core(settings.database_url)
    try:
        publish_current_data(settings, indicator_fields=True)
        anyio.run(_exercise_indicator_fields, settings, tmp_path)
    finally:
        drop_product_schemas(settings)


async def _exercise_indicator_fields(settings: CoreSettings, tmp_path: Path) -> None:
    identifiers = [
        "eps", "bps", "current_ratio", "roe", "q_roe", "netprofit_yoy",
        "debt_to_assets", "q_ocf_to_sales", "equity_parent_ytd_growth",
        "gross_profit", "fcff", "ebit_to_interest",
    ]
    async with _mcp_client(settings, tmp_path / "mcp-indicators.stderr.log") as client:
        response = await client.call_tool("get_alpha_catalog", {"identifiers": identifiers})
        assert response.is_error is False
        fields = {item["identifier"]: item for item in response.structured_content["fields"]}
        assert set(fields) == set(identifiers)
        assert fields["roe"]["unit"] == "ratio"
        assert fields["eps"]["unit"] == "CNY/share"
        assert fields["current_ratio"]["unit"] == "multiple"
        assert fields["gross_profit"]["source_column"] == "gross_margin"
        assert fields["fcff"]["unit"] == "CNY"
        assert fields["equity_parent_ytd_growth"]["source_column"] == "eqt_yoy"
        assert fields["ebit_to_interest"]["unit"] == "multiple"
        assert all(item["family_id"] == "equity.financial_indicator" for item in fields.values())
        accepted = await client.call_tool("submit_research_run", {
            **_command("mcp-indicator-pilot"),
            "formula": "rank(roe + debt_to_assets + q_ocf_to_sales + equity_parent_ytd_growth)",
        })
        assert accepted.is_error is False
        assert accepted.structured_content["outcome"] == "accepted", accepted.structured_content
        run_id = accepted.structured_content["run_id"]
    worker = await anyio.to_thread.run_sync(run_research_worker_once, settings)
    assert_worker_succeeded(worker)
    async with _mcp_client(settings, tmp_path / "mcp-indicators-result.stderr.log") as client:
        detail = await client.call_tool("get_research_run", {"run_id": run_id})
        assert detail.is_error is False
        assert detail.structured_content["status"] == "succeeded"
        assert detail.structured_content["result_available"] is True
