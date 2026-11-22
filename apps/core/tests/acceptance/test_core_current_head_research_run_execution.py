from __future__ import annotations

import copy
import hashlib
import json
import os
import selectors
import signal
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from io import StringIO
from pathlib import Path
from threading import Barrier, Event, Thread
from time import monotonic
from uuid import UUID

import boto3
import pytest
from botocore.config import Config
from canonical_store import align_canonical_market_data, open_complete_refresh_basis
from core_runtime import TEST_RESEARCHER, drop_product_schemas, internal_api_origin
from core_runtime import create_initialized_test_app as create_app
from fastapi.testclient import TestClient
from test_financial_collection import _daily_financial_replay

from thesistrace._postgres import PostgresDatabase
from thesistrace.benchmark import BenchmarkLevel
from thesistrace.daily_track import (
    DailyTrackProgressionFailed,
    DailyTrackService,
    RetryDailyTrackCommand,
    StopDailyTrackCommand,
    TrackingOrigin,
)
from thesistrace.daily_track.cache import MAX_WORKING_CACHE_BYTES
from thesistrace.daily_track.checkpoint import (
    project_tracking_checkpoint,
    restore_tracking_checkpoint,
    restore_tracking_origin,
    terminal_strategy_state,
)
from thesistrace.daily_track.observation_state import initial_tracking_observation_state
from thesistrace.data import DatasetLifecycle, MountedGenerationStore
from thesistrace.data.benchmark_snapshot import PreparedBenchmarkSnapshots
from thesistrace.data.canonical_mapping import field_catalog
from thesistrace.data.financial_candidate import (
    FinancialCandidateStore,
    FinancialDiscoveryPublication,
)
from thesistrace.data.financial_collection import (
    CompletedFinancialCollection,
    FinancialCollectionContract,
    FinancialDateShard,
    FinancialShardCheckpoint,
    RawFinancialBatchStore,
)
from thesistrace.entrypoints.runtime import CoreSettings, core_environment_is_configured
from thesistrace.entrypoints.schema import initialize_core
from thesistrace.fixture import build_fixture, build_minimal_canonical_fixture
from thesistrace.operational_events import OperationalEvent, OperationalEventSink
from thesistrace.publication import Publication, PublishedRef, decode_compressed_json
from thesistrace.publication.serialization import canonical_json_bytes
from thesistrace.research_kernel import (
    AdvanceInput,
    RunInput,
    StrategyRunInput,
    advance,
    advance_continuation,
    empty_continuation,
    run,
)
from thesistrace.research_run import (
    ResearchRunCancelCommand,
    ResearchRunService,
    ResearchRunTrackingUnavailable,
)
from thesistrace.research_run.execution import SupervisedResearchExecutor
from thesistrace.research_run.models import ImmutableRunInput, StartTrackingCommand
from thesistrace.research_run.result import build_result_payload, read_result_bundle
from thesistrace.research_series import research_sessions, slice_research_sessions
from thesistrace.researcher.quota import QuotaPolicy

ROOT = Path(__file__).resolve().parents[4]


class _InspectableTrackingPostgresDatabase(PostgresDatabase):
    def failed_request_count(self) -> int:
        return int(self._pool.get_stats().get("requests_errors", 0))


@pytest.mark.skipif(
    not core_environment_is_configured(),
    reason="the isolated Core PostgreSQL/RustFS runtime is not configured",
)
def test_composite_formula_runs_and_starts_a_daily_track(tmp_path: Path) -> None:
    settings = replace(CoreSettings.from_environment(), data_mount=tmp_path)
    drop_product_schemas(settings)
    initialize_core(settings.database_url)
    sessions = (
        "2010-01-04",
        "2010-04-20",
        "2010-04-21",
        "2026-08-03",
        "2026-08-04",
        "2026-08-05",
    )
    generation_id = _publish_composite_head(settings, sessions=sessions)

    with TestClient(create_app(settings)) as client:
        runtime = client.app.state.core_runtime
        catalog = client.get("/api/catalog/entries", params={"ids": "rank"}).json()
        assert "rank" in {item["id"] for item in catalog["items"]}
        accepted = client.post(
            "/api/research-runs",
            json=_run_command(
                "composite-formula",
                formula="rank(close) + rank(revenue)",
            ),
        )
        assert accepted.status_code == 202, accepted.text
        run_id = accepted.json()["id"]
        assert client.get(f"/api/research-runs/{run_id}").json()["status"] == "queued"
        execution_events: list[dict[str, object]] = []
        attempt_status_at_child_exit: list[object] = []

        def capture_execution_lifecycle(event: dict[str, object]) -> None:
            execution_events.append(event)
            if event["event"] == "research_execution_child_exited":
                attempt_status_at_child_exit.append(
                    _stored_execution(settings, run_id)["attempt_status"]
                )

        assert (
            client.app.state.core_runtime.research_runs.process_next(
                on_execution_event=capture_execution_lifecycle
            )
            is True
        )
        assert [event["event"] for event in execution_events] == [
            "research_attempt_started",
            "research_run_state_changed",
            "research_execution_child_started",
            "research_execution_chunk_received",
            "research_execution_chunk_committed",
            "research_run_phase_completed",
            "research_checkpoint_committed",
            "research_execution_child_acknowledged",
            "research_execution_child_exited",
            "research_result_published",
            "research_run_succeeded",
        ]
        child_events = [
            event for event in execution_events if event["event"].startswith("research_execution_")
        ]
        for event in child_events:
            assert event["resource_type"] == "ResearchRun"
            assert event["resource_id"] == run_id
            assert event["attempt_id"].startswith("attempt_")
            assert event["research_kind"] == "strategy_backtest"
        lifecycle_events = [
            event for event in execution_events if event not in child_events
        ]
        assert all(event["run_id"] == run_id for event in lifecycle_events)
        assert all(event["attempt_id"].startswith("attempt_") for event in lifecycle_events)
        assert all(event["worker_role"] == "research" for event in lifecycle_events)
        started = child_events[0]
        assert started["resumed_from_checkpoint"] is False
        assert started["resumed_from_chunk_ordinal"] is None
        received = child_events[1]
        assert float(received["child_data_read_seconds"]) >= 0
        assert float(received["child_calculation_seconds"]) >= 0
        assert (
            float(received["child_data_read_seconds"])
            + float(received["child_calculation_seconds"])
            <= float(received["child_chunk_seconds"])
        )
        phase_seconds = received["child_calculation_phase_seconds"]
        assert set(phase_seconds) == {
            "input",
            "alpha_and_pending",
            "factor",
            "strategy",
            "finalize",
        }
        assert all(float(value) >= 0 for value in phase_seconds.values())
        assert sum(float(value) for value in phase_seconds.values()) <= float(
            received["child_calculation_seconds"]
        )
        assert received["strategy_continuation_present"] is True
        assert int(received["strategy_observation_count"]) == 3
        assert attempt_status_at_child_exit == ["running"]
        detail = client.get(f"/api/research-runs/{run_id}").json()
        assert detail["status"] == "succeeded"
        stored = _stored_execution(settings, run_id)
        assert stored["attempt_data_generation_id"] == generation_id
        actual = read_result_bundle(
            runtime.publication.read(
                PublishedRef(
                    manifest_sha256=str(stored["result_manifest_sha256"]),
                    kind="research.result",
                    provenance=stored["result_provenance"],
                )
            ),
            research_kind="strategy_backtest",
        )
        assert canonical_json_bytes(actual) == canonical_json_bytes(
            _reference_result(settings, generation_id, runtime.database, run_id)
        )

        factor_accepted = client.post(
            "/api/research-runs",
            json=_run_command(
                "composite-factor-evaluation",
                formula="rank(close) + rank(revenue)",
                research_kind="factor_evaluation",
            ),
        )
        assert factor_accepted.status_code == 202, factor_accepted.text
        factor_run_id = str(factor_accepted.json()["id"])
        assert factor_accepted.json()["research_kind"] == "factor_evaluation"
        factor_execution_events: list[dict[str, object]] = []
        assert (
            runtime.research_runs.process_next(
                on_execution_event=factor_execution_events.append
            )
            is True
        )
        factor_received = next(
            event
            for event in factor_execution_events
            if event["event"] == "research_execution_chunk_received"
        )
        assert factor_received["strategy_continuation_present"] is False
        assert factor_received["strategy_observation_count"] == 0
        assert factor_received["child_calculation_phase_seconds"]["strategy"] == 0
        factor_detail = client.get(f"/api/research-runs/{factor_run_id}").json()
        assert factor_detail["status"] == "succeeded", {
            "stored": _stored_execution(settings, factor_run_id),
            "events": factor_execution_events,
        }
        assert factor_detail["research_kind"] == "factor_evaluation"
        assert factor_detail["progress"]["completed_research_sessions"] == 3
        assert factor_detail["progress"]["last_completed_research_session"] == (
            "2026-08-05"
        )
        assert set(factor_detail["result"]) == {"factor", "provenance"}
        assert factor_detail["result"]["provenance"]["research_kind"] == (
            "factor_evaluation"
        )
        factor_stored = _stored_execution(settings, factor_run_id)
        factor_bundle = runtime.publication.read(
            PublishedRef(
                manifest_sha256=str(factor_stored["result_manifest_sha256"]),
                kind="research.result",
                provenance=factor_stored["result_provenance"],
            )
        )
        assert set(read_result_bundle(
            factor_bundle, research_kind="factor_evaluation",
        )) == {"factor_summary"}
        factor_result = read_result_bundle(
            factor_bundle,
            research_kind="factor_evaluation",
        )
        assert canonical_json_bytes(factor_result["factor_summary"]) == (
            canonical_json_bytes(
                _reference_result(
                    settings, generation_id, runtime.database, factor_run_id
                )["factor_summary"]
            )
        )
        factor_track = client.post(
            f"/api/research-runs/{factor_run_id}/daily-tracks",
            json={"request_id": "factor-evaluation-track"},
        )
        assert factor_track.status_code == 409
        assert factor_track.json() == {
            "detail": {"code": "TRACKING_STRATEGY_REQUIRED", "limit": None}
        }

        financial_only = client.post(
            "/api/research-runs",
            json=_run_command(
                "financial-only-formula",
                formula="revenue",
            ),
        ).json()["id"]
        assert runtime.research_runs.process_next() is True
        financial_stored = _stored_execution(settings, financial_only)
        financial_actual = read_result_bundle(
            runtime.publication.read(
                PublishedRef(
                    manifest_sha256=str(financial_stored["result_manifest_sha256"]),
                    kind="research.result",
                    provenance=financial_stored["result_provenance"],
                )
            ),
            research_kind="strategy_backtest",
        )
        assert canonical_json_bytes(financial_actual) == canonical_json_bytes(
            _reference_result(
                settings,
                generation_id,
                runtime.database,
                financial_only,
            )
        )
        started = client.post(
            f"/api/research-runs/{run_id}/daily-tracks",
            json={"request_id": "composite-track"},
        )
        assert started.status_code == 201
        assert started.json()["status"] == "active"


@pytest.mark.skipif(
    not core_environment_is_configured(),
    reason="the isolated Core PostgreSQL/RustFS runtime is not configured",
)
def test_research_lifecycle_events_follow_commits_and_do_not_control_success(
    tmp_path: Path,
) -> None:
    settings = replace(CoreSettings.from_environment(), data_mount=tmp_path)
    drop_product_schemas(settings)
    initialize_core(settings.database_url)
    sessions = ("2026-08-03", "2026-08-04", "2026-08-05")
    _publish_head(settings, sessions=sessions, price_offset=0)

    with TestClient(create_app(settings)) as client:
        runtime = client.app.state.core_runtime
        accepted = client.post(
            "/api/research-runs",
            json=_run_command("observability-success"),
        )
        assert accepted.status_code == 202, accepted.text
        run_id = accepted.json()["id"]
        events: list[dict[str, object]] = []

        def lossy_sink(event: dict[str, object]) -> None:
            events.append(event)
            if event["event"] == "research_run_state_changed":
                raise RuntimeError("simulated telemetry sink loss canary-secret")

        assert runtime.research_runs.process_next(on_execution_event=lossy_sink) is True

        assert client.get(f"/api/research-runs/{run_id}").json()["status"] == "succeeded"
        assert [event["event"] for event in events] == [
            "research_attempt_started",
            "research_run_state_changed",
            "research_execution_child_started",
            "research_execution_chunk_received",
            "research_execution_chunk_committed",
            "research_run_phase_completed",
            "research_checkpoint_committed",
            "research_execution_child_acknowledged",
            "research_execution_child_exited",
            "research_result_published",
            "research_run_succeeded",
        ]
        assert all(event["run_id"] == run_id for event in events)
        assert all(event["attempt_id"].startswith("attempt_") for event in events)
        assert all(event["worker_role"] == "research" for event in events)
        assert events[-2]["status"] == "succeeded"
        assert events[-1]["status"] == "succeeded"


@pytest.mark.skipif(
    not core_environment_is_configured(),
    reason="the isolated Core PostgreSQL/RustFS runtime is not configured",
)
def test_research_retry_events_follow_rollback_then_publication(tmp_path: Path) -> None:
    settings = replace(CoreSettings.from_environment(), data_mount=tmp_path)
    drop_product_schemas(settings)
    initialize_core(settings.database_url)
    sessions = ("2026-08-03", "2026-08-04", "2026-08-05")
    _publish_head(settings, sessions=sessions, price_offset=0)

    with TestClient(create_app(settings)) as client:
        runtime = client.app.state.core_runtime
        accepted = client.post(
            "/api/research-runs",
            json=_run_command("observability-retry"),
        )
        assert accepted.status_code == 202, accepted.text
        run_id = accepted.json()["id"]
        first_attempt_events: list[dict[str, object]] = []
        _install_observability_result_failure(settings)
        try:
            assert (
                runtime.research_runs.process_next(
                    on_execution_event=first_attempt_events.append
                )
                is True
            )
        finally:
            _remove_observability_result_failure(settings)

        assert client.get(f"/api/research-runs/{run_id}").json()["status"] == "running"
        warning_events = [
            event
            for event in first_attempt_events
            if event["event"] in {"research_attempt_failed", "research_retry_scheduled"}
        ]
        assert [event["event"] for event in warning_events] == [
            "research_attempt_failed",
            "research_retry_scheduled",
        ]
        assert all(event["level"] == "WARNING" for event in warning_events)
        assert all(
            event["failure_code"] == "INFRASTRUCTURE_UNAVAILABLE"
            for event in warning_events
        )
        assert not {
            "research_result_published",
            "research_run_succeeded",
        } & {event["event"] for event in first_attempt_events}

        second_attempt_events: list[dict[str, object]] = []
        assert (
            runtime.research_runs.process_next(
                on_execution_event=second_attempt_events.append
            )
            is True
        )
        assert client.get(f"/api/research-runs/{run_id}").json()["status"] == "succeeded"
        assert [
            event["event"]
            for event in second_attempt_events
            if event["event"] in {"research_result_published", "research_run_succeeded"}
        ] == ["research_result_published", "research_run_succeeded"]
        assert _stored_execution(settings, run_id)["attempt_count"] == 2


@pytest.mark.skipif(
    not core_environment_is_configured(),
    reason="the isolated Core PostgreSQL/RustFS runtime is not configured",
)
def test_research_terminal_failure_event_matches_committed_state(tmp_path: Path) -> None:
    settings = replace(CoreSettings.from_environment(), data_mount=tmp_path)
    drop_product_schemas(settings)
    initialize_core(settings.database_url)
    sessions = ("2026-08-03", "2026-08-04", "2026-08-05")
    _publish_head(settings, sessions=sessions, price_offset=0)

    with TestClient(create_app(settings)) as client:
        runtime = client.app.state.core_runtime
        accepted = client.post(
            "/api/research-runs",
            json=_run_command("observability-terminal-failure"),
        )
        assert accepted.status_code == 202, accepted.text
        run_id = accepted.json()["id"]
        processor = ResearchRunService(
            runtime.database,
            dataset_lifecycle=DatasetLifecycle(runtime.database, settings.data_mount),
            generation_store=MountedGenerationStore(settings.data_mount),
            publication=runtime.publication,
            execution=SupervisedResearchExecutor(
                settings.data_mount,
                execution_memory_bytes=1,
            ),
        )
        events: list[dict[str, object]] = []

        assert processor.process_next(on_execution_event=events.append) is True

        assert client.get(f"/api/research-runs/{run_id}").json()["status"] == "failed"
        assert [
            event["event"]
            for event in events
            if event["event"] in {"research_attempt_failed", "research_run_failed"}
        ] == ["research_attempt_failed", "research_run_failed"]
        assert events[-1]["level"] == "ERROR"
        assert events[-1]["failure_code"] == "RESOURCE_EXHAUSTED"
        assert events[-1]["run_id"] == run_id


@pytest.mark.skipif(
    not core_environment_is_configured(),
    reason="the isolated Core PostgreSQL/RustFS runtime is not configured",
)
def test_research_cancellation_event_follows_confirmation(tmp_path: Path) -> None:
    settings = replace(CoreSettings.from_environment(), data_mount=tmp_path)
    drop_product_schemas(settings)
    initialize_core(settings.database_url)
    sessions = ("2026-08-03", "2026-08-04", "2026-08-05")
    _publish_head(settings, sessions=sessions, price_offset=0)
    child_ready = Event()
    release_child = Event()
    events: list[dict[str, object]] = []

    with TestClient(create_app(settings)) as client:
        runtime = client.app.state.core_runtime
        accepted = client.post(
            "/api/research-runs",
            json=_run_command("observability-cancellation"),
        )
        assert accepted.status_code == 202, accepted.text
        run_id = accepted.json()["id"]

        def hold_child(event: dict[str, object]) -> None:
            events.append(event)
            if event["event"] == "research_execution_chunk_received":
                child_ready.set()
                assert release_child.wait(timeout=20)

        with ThreadPoolExecutor(max_workers=1) as executor:
            future = executor.submit(
                runtime.research_runs.process_next,
                on_execution_event=hold_child,
            )
            assert child_ready.wait(timeout=20)
            cancelled = client.post(
                f"/api/experiments/{run_id}/cancel",
                json={"request_id": "observability-cancellation-request"},
            )
            assert cancelled.status_code == 200
            assert cancelled.json()["state"] == "cancelling"
            assert "research_run_cancelled" not in {event["event"] for event in events}
            release_child.set()
            assert future.result(timeout=10) is True

        assert client.get(f"/api/research-runs/{run_id}").json()["status"] == "cancelled"
        assert events[-1]["event"] == "research_run_cancelled"
        assert events[-1]["run_id"] == run_id
        assert events[-1]["status"] == "cancelled"


@pytest.mark.skipif(
    not core_environment_is_configured(),
    reason="the isolated Core PostgreSQL/RustFS runtime is not configured",
)
@pytest.mark.parametrize("initial_status", ("queued", "running"))
def test_immediate_research_cancellation_event_follows_commit_without_attempt(
    tmp_path: Path,
    initial_status: str,
) -> None:
    settings = replace(CoreSettings.from_environment(), data_mount=tmp_path)
    drop_product_schemas(settings)
    initialize_core(settings.database_url)
    sessions = ("2026-08-03", "2026-08-04", "2026-08-05")
    _publish_head(settings, sessions=sessions, price_offset=0)

    with TestClient(create_app(settings)) as client:
        runtime = client.app.state.core_runtime
        accepted = client.post(
            "/api/research-runs",
            json=_run_command(f"observability-immediate-cancel-{initial_status}"),
        )
        assert accepted.status_code == 202, accepted.text
        run_id = str(accepted.json()["id"])
        if initial_status == "running":
            with runtime.database.transaction() as transaction:
                transaction.execute(
                    "UPDATE research_runs.runs SET status = 'running' WHERE id = %s",
                    (run_id,),
                )
        events: list[dict[str, object]] = []

        def lossy_sink(event: dict[str, object]) -> None:
            events.append(event)
            with runtime.database.transaction() as transaction:
                committed = transaction.execute(
                    "SELECT status FROM research_runs.runs WHERE id = %s",
                    (run_id,),
                ).fetchone()
            assert committed == {"status": "cancelled"}
            raise RuntimeError("simulated cancellation telemetry loss canary-secret")

        canceller = ResearchRunService(
            runtime.database,
            dataset_lifecycle=DatasetLifecycle(runtime.database, settings.data_mount),
            lifecycle_event=lossy_sink,
        )
        outcome = canceller.cancel(
            TEST_RESEARCHER.researcher_id,
            run_id,
            ResearchRunCancelCommand(
                request_id=f"observability-immediate-cancel-{initial_status}-request"
            ),
        )

        assert outcome is not None
        assert outcome.state == "cancelled"
        assert events == [
            {
                "component": "core_api",
                "event": "research_run_cancelled",
                "run_id": run_id,
                "status": "cancelled",
            }
        ]
        assert client.get(f"/api/research-runs/{run_id}").json()["status"] == "cancelled"


@pytest.mark.skipif(
    not core_environment_is_configured(),
    reason="the isolated Core PostgreSQL/RustFS runtime is not configured",
)
def test_worker_loss_recovery_emits_retry_events_before_replacement_attempt(
    tmp_path: Path,
) -> None:
    settings = replace(CoreSettings.from_environment(), data_mount=tmp_path)
    drop_product_schemas(settings)
    initialize_core(settings.database_url)
    sessions = ("2026-08-03", "2026-08-04", "2026-08-05")
    _publish_head(settings, sessions=sessions, price_offset=0)

    with TestClient(create_app(settings)) as client:
        runtime = client.app.state.core_runtime
        accepted = client.post(
            "/api/research-runs",
            json=_run_command("observability-worker-loss-retry"),
        )
        assert accepted.status_code == 202, accepted.text
        run_id = str(accepted.json()["id"])
        lost_attempt_id = _claim_kill_and_expire_research_worker(settings, run_id)
        events: list[dict[str, object]] = []

        assert runtime.research_runs.process_next(on_execution_event=events.append) is True

        recovery_events = [
            event
            for event in events
            if event["event"]
            in {"research_attempt_failed", "research_retry_scheduled"}
        ]
        assert [event["event"] for event in recovery_events] == [
            "research_attempt_failed",
            "research_retry_scheduled",
        ]
        assert all(event["level"] == "WARNING" for event in recovery_events)
        assert all(event["failure_code"] == "WORKER_LOST" for event in recovery_events)
        assert all(event["attempt_id"] == lost_attempt_id for event in recovery_events)
        replacement_started = next(
            event for event in events if event["event"] == "research_attempt_started"
        )
        assert replacement_started["attempt_id"] != lost_attempt_id
        assert events.index(recovery_events[-1]) < events.index(replacement_started)
        assert client.get(f"/api/research-runs/{run_id}").json()["status"] == "succeeded"


@pytest.mark.skipif(
    not core_environment_is_configured(),
    reason="the isolated Core PostgreSQL/RustFS runtime is not configured",
)
def test_worker_loss_exhaustion_emits_terminal_events_after_commit(tmp_path: Path) -> None:
    settings = replace(CoreSettings.from_environment(), data_mount=tmp_path)
    drop_product_schemas(settings)
    initialize_core(settings.database_url)
    sessions = ("2026-08-03", "2026-08-04", "2026-08-05")
    _publish_head(settings, sessions=sessions, price_offset=0)

    with TestClient(create_app(settings)) as client:
        runtime = client.app.state.core_runtime
        accepted = client.post(
            "/api/research-runs",
            json=_run_command("observability-worker-loss-exhaustion"),
        )
        assert accepted.status_code == 202, accepted.text
        run_id = str(accepted.json()["id"])
        last_attempt_id = ""
        for _attempt_number in range(3):
            last_attempt_id = _claim_and_expire_research_attempt(
                runtime.research_runs,
                runtime.database,
                run_id,
            )
        events: list[dict[str, object]] = []

        assert runtime.research_runs.process_next(on_execution_event=events.append) is False

        assert [event["event"] for event in events] == [
            "research_attempt_failed",
            "research_run_failed",
        ]
        assert all(event["level"] == "ERROR" for event in events)
        assert all(event["failure_code"] == "WORKER_LOST" for event in events)
        assert all(event["attempt_id"] == last_attempt_id for event in events)
        assert all(event["attempt_number"] == 3 for event in events)
        assert client.get(f"/api/research-runs/{run_id}").json()["status"] == "failed"


@pytest.mark.skipif(
    not core_environment_is_configured(),
    reason="the isolated Core PostgreSQL/RustFS runtime is not configured",
)
@pytest.mark.parametrize("max_chunk_sessions", [64, 128])
def test_phase_completion_is_emitted_once_for_a_multi_chunk_phase(
    tmp_path: Path, max_chunk_sessions: int,
) -> None:
    settings = replace(
        CoreSettings.from_environment(), data_mount=tmp_path,
        research_max_chunk_sessions=max_chunk_sessions,
    )
    drop_product_schemas(settings)
    initialize_core(settings.database_url)
    sessions = _weekday_sessions_between(date(2025, 1, 2), date(2025, 8, 13))[:140]
    assert len(sessions) == 140
    _publish_head(settings, sessions=sessions, price_offset=0)

    with TestClient(create_app(settings)) as client:
        runtime = client.app.state.core_runtime
        accepted = client.post(
            "/api/research-runs",
            json=_run_command(
                "observability-multi-chunk-phase",
                start_date=sessions[0],
                end_date=sessions[-1],
            ),
        )
        assert accepted.status_code == 202, accepted.text
        run_id = str(accepted.json()["id"])
        events: list[dict[str, object]] = []

        # A replacement Worker's configuration must not replan an admitted Run.
        processor = ResearchRunService(
            runtime.database,
            dataset_lifecycle=DatasetLifecycle(runtime.database, settings.data_mount),
            generation_store=MountedGenerationStore(settings.data_mount),
            publication=runtime.publication,
            execution=SupervisedResearchExecutor(settings.data_mount),
            max_chunk_sessions=1,
            annualized_excess_calculator=runtime.annualized_excess_calculator,
        )
        assert processor.process_next(on_execution_event=events.append) is True

        detail = client.get(f"/api/research-runs/{run_id}").json()
        checkpoint_events = [
            event for event in events if event["event"] == "research_checkpoint_committed"
        ]
        phase_events = [
            event for event in events if event["event"] == "research_run_phase_completed"
        ]
        assert detail["status"] == "succeeded"
        assert detail["progress"]["committed_chunk_count"] == (
            len(sessions) + max_chunk_sessions - 1
        ) // max_chunk_sessions
        assert len(checkpoint_events) == detail["progress"]["committed_chunk_count"]
        assert [event["phase"] for event in phase_events] == ["research"]
        assert len(phase_events) < len(checkpoint_events)


@pytest.mark.skipif(
    not core_environment_is_configured(),
    reason="the isolated Core PostgreSQL/RustFS runtime is not configured",
)
def test_research_kinds_publish_separate_evidence_when_strategy_changes(
    tmp_path: Path,
) -> None:
    settings = replace(CoreSettings.from_environment(), data_mount=tmp_path)
    drop_product_schemas(settings)
    initialize_core(settings.database_url)
    _, canonical = build_fixture(session_count=130)
    sessions = tuple(str(session) for session in canonical["research_calendar"])
    generation_id = _publish_canonical_head(
        settings,
        canonical,
        operation_id="factor-scientific-equivalence",
    )
    common = {
        "formula": "rank(pct_change(close, 20))",
        "start_date": sessions[20],
        "end_date": sessions[-1],
    }
    commands = (
        _run_command(
            "factor-scientific-equivalence",
            research_kind="factor_evaluation",
            **common,
        ),
        _run_command(
            "strategy-scientific-equivalence-a",
            holdings_count=3,
            selection_every_sessions=2,
            **common,
        ),
        _run_command(
            "strategy-scientific-equivalence-b",
            holdings_count=12,
            selection_every_sessions=7,
            **common,
        ),
    )

    with TestClient(create_app(settings)) as client:
        runtime = client.app.state.core_runtime
        run_ids: list[str] = []
        for command in commands:
            accepted = client.post("/api/research-runs", json=command)
            assert accepted.status_code == 202, accepted.text
            run_ids.append(str(accepted.json()["id"]))
        assert len(set(run_ids)) == 3

        for _run_id in run_ids:
            assert runtime.research_runs.process_next() is True
        assert runtime.research_runs.process_next() is False

        factor_payloads: list[bytes] = []
        public_factors: list[dict[str, object]] = []
        strategy_payloads: list[bytes] = []
        for index, run_id in enumerate(run_ids):
            stored = _stored_execution(settings, run_id)
            assert stored["attempt_data_generation_id"] == generation_id
            bundle = runtime.publication.read(
                PublishedRef(
                    manifest_sha256=str(stored["result_manifest_sha256"]),
                    kind="research.result",
                    provenance=stored["result_provenance"],
                )
            )
            detail = client.get(f"/api/research-runs/{run_id}").json()
            assert detail["status"] == "succeeded"
            if index == 0:
                factor_payloads.append(bundle.payloads["factor_summary"].content)
                public_factors.append(detail["result"]["factor"])
                assert set(read_result_bundle(
                    bundle, research_kind="factor_evaluation",
                )) == {"factor_summary"}
                assert detail["research_kind"] == "factor_evaluation"
                assert set(detail["result"]) == {"factor", "provenance"}
            else:
                assert detail["research_kind"] == "strategy_backtest"
                assert "factor_summary" not in bundle.payloads
                assert "factor" not in detail["result"]
                strategy_payloads.append(bundle.payloads["strategy_summary"].content)
                assert not any("rank_ic" in key for key in detail["key_metrics"])
                factor_metrics = json.loads(factor_payloads[-1])["horizons"]
                for name, horizon in (("one", "1"), ("five", "5"), ("twenty", "20")):
                    metric = f"{name}_session_rank_ic"
                    value = factor_metrics[horizon]["summary"]["rank_ic"]["mean"]
                    assert value is not None
                    response = client.get("/api/research-runs", params={
                        "research_kind": "strategy_backtest",
                        "metric_filters": json.dumps([
                            {"metric": metric, "operator": "gte", "value": value},
                            {"metric": metric, "operator": "lte", "value": value},
                        ]),
                    })
                    assert response.status_code == 200, response.text
                    assert run_id not in {item["id"] for item in response.json()["items"]}


        assert len(factor_payloads) == len(public_factors) == 1
        assert strategy_payloads[0] != strategy_payloads[1]

        factor_summary = json.loads(factor_payloads[0])
        assert set(factor_summary["horizons"]) == {"1", "5", "20"}
        for horizon_name, expected_horizon in (("1", 1), ("5", 5), ("20", 20)):
            horizon = factor_summary["horizons"][horizon_name]
            assert horizon["horizon"] == expected_horizon
            assert set(horizon["summary"]) == {
                "ic",
                "quantile_returns",
                "rank_ic",
                "top_bottom_return",
            }
            assert set(horizon["summary"]["quantile_returns"]) == {
                "q1",
                "q2",
                "q3",
                "q4",
                "q5",
            }
            assert horizon["coverage"]["ic_valid_session_count"] > 0
            assert horizon["coverage"]["rank_ic_valid_session_count"] > 0
            assert horizon["coverage"]["quantile_valid_session_count"] > 0
            assert len(horizon["alpha_checksum"]) == 64
            assert len(horizon["label_checksum"]) == 64
            assert len(horizon["source_checksum"]) == 64
        serialized = factor_payloads[0].lower()
        for forbidden in (b'"daily"', b'"alpha_values"', b'"forward_labels"', b'"samples"'):
            assert forbidden not in serialized


@pytest.mark.skipif(
    not core_environment_is_configured(),
    reason="the isolated Core PostgreSQL/RustFS runtime is not configured",
)
def test_2010_to_latest_market_financial_and_composite_runs_commit_multiple_chunks(
    tmp_path: Path,
) -> None:
    settings = replace(CoreSettings.from_environment(), data_mount=tmp_path)
    drop_product_schemas(settings)
    initialize_core(settings.database_url)
    sessions = _weekday_sessions_between(date(2010, 1, 4), date(2026, 8, 13))
    assert len(sessions) > 4_000
    _publish_composite_head(
        settings,
        sessions=sessions,
        operation_id="long-research-multi-formula",
    )

    with TestClient(create_app(settings)) as client:
        runtime = client.app.state.core_runtime
        for index, formula in enumerate(
            (
                "close",
                "revenue",
                "rank(close) + rank(revenue)",
            )
        ):
            execution_events: list[dict[str, object]] = []
            accepted = client.post(
                "/api/research-runs",
                json=_run_command(
                    f"long-research-{index}",
                    formula=formula,
                    start_date=sessions[0],
                    end_date=sessions[-1],
                ),
            )
            assert accepted.status_code == 202, accepted.text
            run_id = str(accepted.json()["id"])
            if index == 0:
                second_checkpoint = Event()
                release_execution = Event()
                committed_boundaries = [0]

                def pause_after_second_checkpoint(
                    stage: str,
                    target_run_id: str,
                    expected_run_id: str = run_id,
                    checkpoint_event: Event = second_checkpoint,
                    release_event: Event = release_execution,
                    boundary_count: list[int] = committed_boundaries,
                ) -> None:
                    if stage == "checkpoint" and target_run_id == expected_run_id:
                        boundary_count[0] += 1
                    if boundary_count[0] == 2 and not checkpoint_event.is_set():
                        checkpoint_event.set()
                        assert release_event.wait(timeout=20)

                processor = ResearchRunService(
                    runtime.database,
                    dataset_lifecycle=DatasetLifecycle(
                        runtime.database,
                        settings.data_mount,
                    ),
                    generation_store=MountedGenerationStore(settings.data_mount),
                    publication=runtime.publication,
                    execution=SupervisedResearchExecutor(settings.data_mount),
                    progress=pause_after_second_checkpoint,
                    annualized_excess_calculator=(
                        runtime.annualized_excess_calculator
                    ),
                )
                worker = Thread(
                    target=processor.process_next,
                    kwargs={"on_execution_event": execution_events.append},
                )
                worker.start()
                try:
                    assert second_checkpoint.wait(timeout=20)
                    committed = client.get(f"/api/research-runs/{run_id}").json()
                    assert committed["status"] == "running"
                    assert committed["progress"]["committed_chunk_count"] == 2
                    assert committed["progress"]["completed_research_sessions"] > 0
                    assert committed["progress"]["completed_research_sessions"] < len(sessions)
                    assert committed["progress"]["remaining_duration_estimate_seconds"] >= 1
                    release_execution.set()
                    # Include calculation and durable publication across the full history.
                    worker.join(timeout=900)
                    assert not worker.is_alive()
                finally:
                    release_execution.set()
                    if worker.is_alive():
                        cancelled = client.post(
                            f"/api/experiments/{run_id}/cancel",
                            json={"request_id": f"long-research-cleanup-{index}"},
                        )
                        assert cancelled.status_code == 200, cancelled.text
                        worker.join(timeout=30)
                        assert not worker.is_alive(), "Long-history Worker did not stop"
            else:
                processor = ResearchRunService(
                    runtime.database,
                    dataset_lifecycle=DatasetLifecycle(
                        runtime.database,
                        settings.data_mount,
                    ),
                    generation_store=MountedGenerationStore(settings.data_mount),
                    publication=runtime.publication,
                    execution=SupervisedResearchExecutor(settings.data_mount),
                    annualized_excess_calculator=(
                        runtime.annualized_excess_calculator
                    ),
                )
                assert processor.process_next(on_execution_event=execution_events.append) is True
            peak_rss_values = [
                int(event["child_peak_rss_bytes"])
                for event in execution_events
                if event["event"] == "research_execution_chunk_received"
            ]
            assert len(peak_rss_values) >= 3
            assert max(peak_rss_values) <= 1536 * 1024**2
            detail = client.get(f"/api/research-runs/{run_id}").json()
            assert detail["status"] == "succeeded"
            assert detail["progress"]["phase"] == "succeeded"
            assert detail["progress"]["completed_research_sessions"] == len(sessions)
            assert detail["progress"]["total_research_sessions"] == len(sessions)
            assert detail["progress"]["committed_chunk_count"] >= 3
            assert "checkpoint" not in str(detail).lower()
            assert "staged" not in str(detail).lower()
        with runtime.database.transaction() as transaction:
            private_state = transaction.execute(
                """
                SELECT
                    (SELECT count(*) FROM research_runs.execution_checkpoints)
                        AS checkpoint_count,
                    (SELECT count(*) FROM publication.manifests
                     WHERE kind = 'research.execution-checkpoint')
                        AS checkpoint_manifest_count
                """
            ).fetchone()
        assert private_state == {
            "checkpoint_count": 0,
            "checkpoint_manifest_count": 0,
        }


@pytest.mark.skipif(
    not core_environment_is_configured(),
    reason="the isolated Core PostgreSQL/RustFS runtime is not configured",
)
def test_financial_track_blocks_at_cutoff_then_catches_up(tmp_path: Path) -> None:
    settings = replace(CoreSettings.from_environment(), data_mount=tmp_path)
    drop_product_schemas(settings)
    initialize_core(settings.database_url)
    seed_sessions = (
        "2010-01-04",
        "2010-04-20",
        "2010-04-21",
        "2026-08-03",
        "2026-08-04",
        "2026-08-05",
    )
    seed_head = _publish_composite_head(settings, sessions=seed_sessions)
    formula = "rank(close) + rank(revenue)"
    with TestClient(create_app(settings)) as client:
        accepted = client.post(
            "/api/research-runs",
            json=_run_command("financial-track-seed", formula=formula),
        )
        run_id = accepted.json()["id"]
        assert client.app.state.core_runtime.research_runs.process_next() is True
        track_id = client.post(
            f"/api/research-runs/{run_id}/daily-tracks",
            json={"request_id": "financial-track-activation"},
        ).json()["id"]
        up_to_date_refresh = client.post(
            f"/api/daily-tracks/{track_id}/refresh",
            json={"request_id": "financial-track-up-to-date-refresh"},
        )
        assert up_to_date_refresh.status_code == 409
        assert up_to_date_refresh.json() == {
            "detail": "DailyTrack is already up to date"
        }

        lagged_sessions = (*seed_sessions, "2026-08-06", "2026-08-07")
        lagged_head = _publish_composite_head(
            settings,
            sessions=lagged_sessions,
            financial_through="2026-08-06",
            expected_manifest=seed_head,
            operation_id="financial-track-lagged",
        )
        assert client.app.state.core_runtime.daily_tracks.process_next() is False
        idle = client.get(f"/api/daily-tracks/{track_id}").json()
        assert idle["progress"]["phase"] == "waiting"
        assert idle["lag_sessions"] == 2
        refreshed = _refresh_daily_track(
            client,
            track_id,
            "financial-track-covered-refresh",
        )
        replay = client.post(
            f"/api/daily-tracks/{track_id}/refresh",
            json={"request_id": "financial-track-covered-refresh"},
        )
        assert replay.status_code == 202
        assert replay.json() == refreshed
        duplicate = client.post(
            f"/api/daily-tracks/{track_id}/refresh",
            json={"request_id": "financial-track-covered-duplicate"},
        )
        assert duplicate.status_code == 409
        assert duplicate.json() == {"detail": "DailyTrack Refresh is already queued"}
        assert client.get(f"/api/daily-tracks/{track_id}").json()["progress"][
            "phase"
        ] == "queued"
        assert client.app.state.core_runtime.daily_tracks.process_next() is True
        covered = client.get(f"/api/daily-tracks/{track_id}").json()
        assert covered["status"] == "active"
        assert covered["strategy_session"] == "2026-08-06"

        _refresh_daily_track(client, track_id, "financial-track-blocked-refresh")
        assert client.app.state.core_runtime.daily_tracks.process_next() is True
        blocked = client.get(f"/api/daily-tracks/{track_id}").json()
        assert blocked["status"] == "blocked"
        assert blocked["strategy_session"] == "2026-08-06"
        assert blocked["blocked_reason"] == (
            "Financial Coverage ends before the next Research Session."
        )
        assert blocked["blocked_code"] == "FINANCIAL_COVERAGE_UNAVAILABLE"
        before = _tracking_checkpoint_history(settings, track_id)

        recovered_sessions = (*lagged_sessions, "2026-08-10")
        _publish_composite_head(
            settings,
            sessions=recovered_sessions,
            financial_readiness_status="ready_with_pending",
            expected_manifest=lagged_head,
            operation_id="financial-track-recovered",
        )
        retry = client.post(
            f"/api/daily-tracks/{track_id}/retry",
            json={"request_id": "financial-track-retry"},
        )
        assert retry.status_code == 202
        assert client.app.state.core_runtime.daily_tracks.process_next() is True
        first_recovery = client.get(f"/api/daily-tracks/{track_id}").json()
        assert first_recovery["strategy_session"] == "2026-08-07"
        _refresh_daily_track(client, track_id, "financial-track-catch-up-refresh")
        assert client.app.state.core_runtime.daily_tracks.process_next() is True
        recovered = client.get(f"/api/daily-tracks/{track_id}").json()
        assert recovered["status"] == "active"
        assert recovered["strategy_session"] == recovered_sessions[-1]
        assert _tracking_checkpoint_history(settings, track_id)[: len(before)] == before
        recovered_state = _stored_tracking_activation(settings, track_id)
        assert recovered_state["current_checkpoint_provenance"][
            "financial_research_readiness"
        ] == "ready_with_pending"
        assert _latest_tracking_progression_provenance(settings, track_id)[
            "financial_research_readiness"
        ] == "ready_with_pending"


@pytest.mark.skipif(
    not core_environment_is_configured(),
    reason="the isolated Core PostgreSQL/RustFS runtime is not configured",
)
def test_industry_track_blocks_at_cutoff_then_requires_retry(tmp_path: Path) -> None:
    settings = replace(CoreSettings.from_environment(), data_mount=tmp_path)
    drop_product_schemas(settings)
    initialize_core(settings.database_url)
    seed_sessions = (
        "2010-01-04",
        "2026-08-03",
        "2026-08-04",
        "2026-08-05",
    )
    seed_head = _publish_composite_head(settings, sessions=seed_sessions)
    with TestClient(create_app(settings)) as client:
        accepted = client.post(
            "/api/research-runs",
            json=_run_command(
                "industry-track-seed",
                neutralization="industry",
            ),
        )
        run_id = accepted.json()["id"]
        assert client.app.state.core_runtime.research_runs.process_next() is True
        track_id = client.post(
            f"/api/research-runs/{run_id}/daily-tracks",
            json={"request_id": "industry-track-activation"},
        ).json()["id"]
        before = _tracking_checkpoint_history(settings, track_id)

        lagged_sessions = (*seed_sessions, "2026-08-06")
        lagged_head = _publish_composite_head(
            settings,
            sessions=lagged_sessions,
            industry_through=seed_sessions[-1],
            expected_manifest=seed_head,
            operation_id="industry-track-lagged",
        )
        _refresh_daily_track(client, track_id, "industry-track-blocked-refresh")
        assert client.app.state.core_runtime.daily_tracks.process_next() is True
        blocked = client.get(f"/api/daily-tracks/{track_id}").json()
        assert blocked["status"] == "blocked"
        assert blocked["strategy_session"] == seed_sessions[-1]
        assert blocked["blocked_reason"] == (
            "Industry Coverage ends before the next Research Session."
        )
        assert blocked["blocked_code"] == "INDUSTRY_COVERAGE_UNAVAILABLE"
        assert _tracking_checkpoint_history(settings, track_id) == before

        _publish_composite_head(
            settings,
            sessions=lagged_sessions,
            industry_through=lagged_sessions[-1],
            expected_manifest=lagged_head,
            operation_id="industry-track-recovered",
        )
        retry = client.post(
            f"/api/daily-tracks/{track_id}/retry",
            json={"request_id": "industry-track-retry"},
        )
        assert retry.status_code == 202
        assert client.app.state.core_runtime.daily_tracks.process_next() is True
        recovered = client.get(f"/api/daily-tracks/{track_id}").json()
        assert recovered["status"] == "active"
        assert recovered["strategy_session"] == "2026-08-06"
        after = _tracking_checkpoint_history(settings, track_id)
        assert len(after) == len(before) + 1
        assert len({checkpoint["manifest_sha256"] for checkpoint in after}) == len(after)


@pytest.mark.skipif(
    not core_environment_is_configured(),
    reason="the isolated Core PostgreSQL/RustFS runtime is not configured",
)
def test_tracking_advance_freezes_and_publishes_only_the_oldest_bounded_chunk(
    tmp_path: Path,
) -> None:
    settings = replace(CoreSettings.from_environment(), data_mount=tmp_path)
    drop_product_schemas(settings)
    initialize_core(settings.database_url)
    seed_sessions = ("2026-01-02", "2026-01-05", "2026-01-06")
    head = _publish_head(settings, sessions=seed_sessions, price_offset=0)

    with TestClient(create_app(settings)) as client:
        runtime = client.app.state.core_runtime
        run_id = client.post(
            "/api/research-runs",
            json=_run_command(
                "tracking-target-bounded-seed",
                start_date=seed_sessions[0],
                end_date=seed_sessions[-1],
            ),
        ).json()["id"]
        assert runtime.research_runs.process_next() is True
        track_id = client.post(
            f"/api/research-runs/{run_id}/daily-tracks",
            json={"request_id": "tracking-target-bounded-activation"},
        ).json()["id"]
        backlog = _weekday_sessions_after(date.fromisoformat(seed_sessions[-1]), count=134)
        _publish_head(
            settings,
            sessions=(*seed_sessions, *backlog),
            price_offset=1,
            expected_manifest=head,
        )
        _refresh_daily_track(client, track_id, "tracking-target-bounded-refresh")

        execution_events: list[dict[str, object]] = []
        head_at_publication: list[str] = []

        def lossy_tracking_events(event: dict[str, object]) -> None:
            execution_events.append(event)
            if event["event"] == "tracking_checkpoint_published":
                committed = _stored_tracking_activation(settings, track_id)
                head_at_publication.append(
                    committed["current_checkpoint_session"].isoformat()
                )
            if event["event"] == "tracking_advance_started":
                raise RuntimeError("simulated tracking telemetry loss canary-secret")

        assert (
            runtime.daily_tracks.process_next(on_execution_event=lossy_tracking_events)
            is True
        )

        detail = client.get(f"/api/daily-tracks/{track_id}").json()
        with runtime.database.transaction() as transaction:
            progression = transaction.execute(
                """
                SELECT target_sessions, status
                FROM daily_tracks.session_progressions
                WHERE track_id = %s
                """,
                (track_id,),
            ).fetchone()
            attempt_count = transaction.execute(
                """
                SELECT count(*) AS count
                FROM daily_tracks.session_progression_attempts
                WHERE track_id = %s
                """,
                (track_id,),
            ).fetchone()
        assert progression is not None
        targets = [item.isoformat() for item in progression["target_sessions"]]
        assert 0 < len(targets) <= 128 < len(backlog)
        assert targets == list(backlog[:len(targets)])
        assert detail["strategy_session"] == targets[-1]
        assert detail["lag_sessions"] == len(backlog) - len(targets)
        assert progression["status"] == "succeeded"
        assert attempt_count == {"count": 1}
        assert [event["event"] for event in execution_events] == [
            "tracking_attempt_started",
            "tracking_advance_started",
            "tracking_execution_child_started",
            "tracking_execution_progress",
            "tracking_phase_completed",
            "tracking_execution_progress",
            "tracking_execution_result_received",
            "tracking_phase_completed",
            "tracking_execution_child_acknowledged",
            "tracking_execution_child_exited",
            "tracking_phase_completed",
            "tracking_checkpoint_published",
            "tracking_head_advanced",
        ]
        assert head_at_publication == [targets[-1]]
        assert all(event["track_id"] == track_id for event in execution_events)
        assert all(event["attempt_id"].startswith("track_attempt_") for event in execution_events)
        assert all(event["worker_role"] == "tracking" for event in execution_events)
        child_exit = next(
            event
            for event in execution_events
            if event["event"] == "tracking_execution_child_exited"
        )
        assert child_exit["acknowledged"] is True
        assert child_exit["exit_code"] == 0


@pytest.mark.skipif(
    not core_environment_is_configured(),
    reason="the isolated Core PostgreSQL/RustFS runtime is not configured",
)
def test_tracking_working_cache_failure_is_safe_and_non_authoritative(
    tmp_path: Path,
) -> None:
    settings = replace(CoreSettings.from_environment(), data_mount=tmp_path)
    drop_product_schemas(settings)
    initialize_core(settings.database_url)
    seed_sessions = ("2026-08-03", "2026-08-04", "2026-08-05")
    head = _publish_head(settings, sessions=seed_sessions, price_offset=0)

    with TestClient(create_app(settings)) as client:
        runtime = client.app.state.core_runtime
        run_id = client.post(
            "/api/research-runs",
            json=_run_command("tracking-cache-failure-seed"),
        ).json()["id"]
        assert runtime.research_runs.process_next() is True
        track_id = client.post(
            f"/api/research-runs/{run_id}/daily-tracks",
            json={"request_id": "tracking-cache-failure-activation"},
        ).json()["id"]
        target_sessions = (*seed_sessions, "2026-08-06")
        _publish_head(
            settings,
            sessions=target_sessions,
            price_offset=1,
            expected_manifest=head,
        )
        _refresh_daily_track(client, track_id, "tracking-cache-failure-refresh")
        cache_root = tmp_path / "canary-secret-working-cache"
        processor = DailyTrackService(
            runtime.database,
            publication=runtime.publication,
            dataset_lifecycle=DatasetLifecycle(runtime.database, settings.data_mount),
            generation_store=MountedGenerationStore(settings.data_mount),
            working_cache_root=cache_root,
        )
        cache_root.rmdir()
        output = StringIO()
        sink = OperationalEventSink(output)

        def emit_to_worker_stderr(event: dict[str, object]) -> None:
            sink(
                OperationalEvent(
                    level=event.get("level", "INFO"),  # type: ignore[arg-type]
                    component=str(event["component"]),
                    event=str(event["event"]),
                    context=event,
                )
            )

        assert processor.process_next(on_execution_event=emit_to_worker_stderr) is True
        detail = client.get(f"/api/daily-tracks/{track_id}").json()
        assert detail["strategy_session"] == target_sessions[-1]
        cache_failure = next(
            event
            for event in (json.loads(line) for line in output.getvalue().splitlines())
            if event["event"] == "tracking_working_cache_update_failed"
        )
        cache_failure.pop("timestamp")
        attempt_id = cache_failure.pop("attempt_id")
        assert cache_failure == {
            "component": "tracking_worker",
            "event": "tracking_working_cache_update_failed",
            "failure_code": "WORKING_CACHE_UNAVAILABLE",
            "level": "WARNING",
            "track_id": track_id,
            "worker_role": "tracking",
        }
        assert str(attempt_id).startswith("track_attempt_")
        assert "canary-secret" not in output.getvalue()


@pytest.mark.skipif(
    not core_environment_is_configured(),
    reason="the isolated Core PostgreSQL/RustFS runtime is not configured",
)
def test_tracking_advance_blocks_one_session_before_creating_an_attempt(
    tmp_path: Path,
    pro_quota_policy: QuotaPolicy,
) -> None:
    settings = replace(
        CoreSettings.from_environment(),
        data_mount=tmp_path,
        tracking_execution_memory_bytes=1,
    )
    drop_product_schemas(settings)
    initialize_core(settings.database_url)
    seed_sessions = ("2026-08-03", "2026-08-04", "2026-08-05")
    head = _publish_head(settings, sessions=seed_sessions, price_offset=0)

    with TestClient(create_app(settings)) as client:
        runtime = client.app.state.core_runtime
        run_id = client.post(
            "/api/research-runs",
            json=_run_command("tracking-capacity-block-seed"),
        ).json()["id"]
        assert runtime.research_runs.process_next() is True
        track_id = client.post(
            f"/api/research-runs/{run_id}/daily-tracks",
            json={"request_id": "tracking-capacity-block-activation"},
        ).json()["id"]
        target_sessions = (*seed_sessions, "2026-08-06", "2026-08-07")
        _publish_head(
            settings,
            sessions=target_sessions,
            price_offset=1,
            expected_manifest=head,
        )
        _refresh_daily_track(client, track_id, "tracking-capacity-block-refresh")

        blocked_events: list[dict[str, object]] = []
        assert (
            runtime.daily_tracks.process_next(on_execution_event=blocked_events.append)
            is True
        )
        assert blocked_events == [
            {
                "component": "tracking_worker",
                "event": "daily_track_blocked",
                "failure_code": "CAPACITY_EXCEEDED",
                "level": "WARNING",
                "status": "blocked",
                "track_id": track_id,
                "worker_role": "tracking",
            }
        ]
        assert runtime.daily_tracks.process_next(on_execution_event=blocked_events.append) is False
        assert len(blocked_events) == 1

        detail = client.get(f"/api/daily-tracks/{track_id}").json()
        assert detail["status"] == "blocked"
        assert detail["strategy_session"] == seed_sessions[-1]
        assert detail["blocked_reason"] == ("DailyTrack target exceeds Tracking Worker capacity.")
        assert detail["blocked_code"] == "CAPACITY_EXCEEDED"
        assert detail["progress"] == {
            "head_session": seed_sessions[-1],
            "lag_sessions": 2,
            "phase": "blocked",
            "target_start_session": "2026-08-06",
            "target_end_session": "2026-08-06",
            "target_session_count": 1,
            "completed_target_sessions": 0,
            "current_session": None,
            "cycle_attempt": None,
            "cycle_attempt_limit": 3,
            "retry_wait": False,
            "next_attempt_eligible_at": None,
        }
        with runtime.database.transaction() as transaction:
            progression = transaction.execute(
                """
                SELECT target_sessions, status
                FROM daily_tracks.session_progressions
                WHERE track_id = %s
                """,
                (track_id,),
            ).fetchone()
            counts = transaction.execute(
                """
                SELECT
                    (SELECT count(*) FROM daily_tracks.session_progression_attempts
                     WHERE track_id = %s) AS attempts,
                    (SELECT count(*) FROM data.generation_pins
                     WHERE owner_kind = 'tracking_advance_attempt'
                       AND status = 'active') AS active_pins,
                    (SELECT queue_position FROM daily_tracks.tracks
                     WHERE id = %s) AS track_queue_position
                """,
                (track_id, track_id),
            ).fetchone()
        assert progression is not None
        assert progression["target_sessions"] == [date(2026, 8, 6)]
        assert progression["status"] == "blocked"
        assert counts == {
            "attempts": 0,
            "active_pins": 0,
            "track_queue_position": None,
        }

        unchanged_retry_events: list[dict[str, object]] = []
        unchanged_retrier = DailyTrackService(
            runtime.database,
            quota_policy=lambda _rid: pro_quota_policy,
            publication=runtime.publication,
            dataset_lifecycle=DatasetLifecycle(runtime.database, settings.data_mount),
            generation_store=MountedGenerationStore(settings.data_mount),
            execution_memory_bytes=1,
            lifecycle_event=unchanged_retry_events.append,
        )
        retry = unchanged_retrier.retry(
            _stored_daily_track_researcher_id(runtime.database, str(track_id)),
            str(track_id),
            RetryDailyTrackCommand(request_id="tracking-capacity-block-retry"),
        )
        assert retry is not None
        assert retry.status == "blocked"
        assert unchanged_retry_events == []
        with runtime.database.transaction() as transaction:
            unchanged = transaction.execute(
                """
                SELECT status, current_cycle_ordinal,
                       (SELECT count(*)
                        FROM daily_tracks.session_progression_attempts
                        WHERE track_id = %s) AS attempt_count
                FROM daily_tracks.session_progressions
                WHERE track_id = %s
                """,
                (track_id, track_id),
            ).fetchone()
        assert unchanged == {
            "status": "blocked",
            "current_cycle_ordinal": None,
            "attempt_count": 0,
        }

    fit_settings = replace(
        settings,
        tracking_execution_memory_bytes=(
            CoreSettings.from_environment().tracking_execution_memory_bytes
        ),
    )
    with TestClient(create_app(fit_settings)) as restarted:
        runtime = restarted.app.state.core_runtime
        assert runtime.daily_tracks.process_next() is False
        retry_events: list[dict[str, object]] = []

        def lossy_retry_event(event: dict[str, object]) -> None:
            retry_events.append(event)
            with runtime.database.transaction() as transaction:
                committed = transaction.execute(
                    "SELECT status FROM daily_tracks.tracks WHERE id = %s",
                    (track_id,),
                ).fetchone()
            assert committed == {"status": "active"}
            raise RuntimeError("simulated Retry telemetry loss canary-secret")

        retrier = DailyTrackService(
            runtime.database,
            quota_policy=lambda _rid: pro_quota_policy,
            publication=runtime.publication,
            dataset_lifecycle=DatasetLifecycle(runtime.database, fit_settings.data_mount),
            generation_store=MountedGenerationStore(fit_settings.data_mount),
            lifecycle_event=lossy_retry_event,
        )
        retry = retrier.retry(
            _stored_daily_track_researcher_id(runtime.database, str(track_id)),
            str(track_id),
            RetryDailyTrackCommand(request_id="tracking-capacity-fit-retry"),
        )
        assert retry is not None
        assert retry.status == "active"
        assert retry_events == [
            {
                "component": "core_api",
                "event": "tracking_retry_scheduled",
                "level": "WARNING",
                "status": "active",
                "track_id": track_id,
            }
        ]
        assert runtime.daily_tracks.process_next() is True
        first_real_cycle = _tracking_retry_state(fit_settings, str(track_id))
        assert first_real_cycle["progression_status"] == "succeeded"
        assert first_real_cycle["cycle_ordinal"] == 1
        assert first_real_cycle["attempt_cycles"] == [1]
        assert first_real_cycle["attempt_ordinals"] == [1]


@pytest.mark.skipif(
    not core_environment_is_configured(),
    reason="the isolated Core PostgreSQL/RustFS runtime is not configured",
)
def test_tracking_transient_cycle_persists_backoff_rotates_and_requires_retry(
    tmp_path: Path,
    pro_quota_policy: QuotaPolicy,
) -> None:
    settings = replace(CoreSettings.from_environment(), data_mount=tmp_path)
    drop_product_schemas(settings)
    initialize_core(settings.database_url)
    seed_sessions = ("2026-01-02", "2026-01-05", "2026-01-06")
    head = _publish_head(settings, sessions=seed_sessions, price_offset=0)

    with TestClient(create_app(settings)) as client:
        runtime = client.app.state.core_runtime
        track_ids: list[str] = []
        for index in range(2):
            run_id = client.post(
                "/api/research-runs",
                json=_run_command(
                    f"tracking-retry-cycle-seed-{index}",
                    start_date=seed_sessions[0],
                    end_date=seed_sessions[-1],
                ),
            ).json()["id"]
            assert runtime.research_runs.process_next() is True
            track_ids.append(
                str(
                    client.post(
                        f"/api/research-runs/{run_id}/daily-tracks",
                        json={"request_id": f"tracking-retry-cycle-activation-{index}"},
                    ).json()["id"]
                )
            )
        retry_track, control_track = track_ids
        backlog = _weekday_sessions_after(date.fromisoformat(seed_sessions[-1]), count=134)
        backlog_head = _publish_head(
            settings,
            sessions=(*seed_sessions, *backlog),
            price_offset=1,
            expected_manifest=head,
        )
        unavailable_s3 = boto3.client(
            "s3",
            endpoint_url="http://127.0.0.1:1",
            aws_access_key_id=settings.s3_access_key_id,
            aws_secret_access_key=settings.s3_secret_access_key,
            region_name=settings.s3_region,
            config=Config(
                connect_timeout=0.1,
                read_timeout=0.1,
                retries={"max_attempts": 0},
            ),
        )
        failing = DailyTrackService(
            runtime.database,
            publication=Publication(
                runtime.database,
                unavailable_s3,
                bucket=settings.s3_bucket,
            ),
            dataset_lifecycle=DatasetLifecycle(runtime.database, settings.data_mount),
            generation_store=MountedGenerationStore(settings.data_mount),
            execution_memory_bytes=settings.tracking_execution_memory_bytes,
        )
        failure_events: list[dict[str, object]] = []
        _refresh_daily_track(client, retry_track, "tracking-retry-cycle-first-refresh")
        try:
            with pytest.raises(DailyTrackProgressionFailed):
                failing.process_next(on_execution_event=failure_events.append)
            first = _tracking_retry_state(settings, retry_track)
            assert first["track_status"] == "active"
            assert first["progression_status"] == "running"
            assert first["cycle_ordinal"] == 1
            assert first["attempt_ordinals"] == [1]
            assert first["attempt_failures"] == ["InfrastructureFailure"]
            assert first["retry_delay_seconds"] == pytest.approx(5, abs=0.01)
            progress = client.get(f"/api/daily-tracks/{retry_track}").json()["progress"]
            assert progress["phase"] == "retry_wait"
            assert progress["cycle_attempt"] == 1
            assert progress["retry_wait"] is True
            assert progress["completed_target_sessions"] == 0

            claimed: list[str] = []
            _refresh_daily_track(client, control_track, "tracking-control-first-refresh")
            assert (
                runtime.daily_tracks.process_next(
                    on_claim=lambda track_id, _attempt_id: claimed.append(track_id)
                )
                is True
            )
            assert claimed == [control_track]
            remaining = client.get(f"/api/daily-tracks/{control_track}").json()["lag_sessions"]
            assert 0 < remaining < len(backlog)

            _make_tracking_retry_eligible(settings, retry_track)
            claimed.clear()
            _refresh_daily_track(client, control_track, "tracking-control-second-refresh")
            assert (
                runtime.daily_tracks.process_next(
                    on_claim=lambda track_id, _attempt_id: claimed.append(track_id)
                )
                is True
            )
            assert claimed == [control_track]
            assert client.get(f"/api/daily-tracks/{control_track}").json()["lag_sessions"] == 0

            with pytest.raises(DailyTrackProgressionFailed):
                failing.process_next(on_execution_event=failure_events.append)
            second = _tracking_retry_state(settings, retry_track)
            assert second["attempt_ordinals"] == [1, 2]
            assert second["retry_delay_seconds"] == pytest.approx(30, abs=0.01)
            _make_tracking_retry_eligible(settings, retry_track)

            with pytest.raises(DailyTrackProgressionFailed):
                failing.process_next(on_execution_event=failure_events.append)
            exhausted = _tracking_retry_state(settings, retry_track)
            assert exhausted["track_status"] == "blocked"
            assert exhausted["progression_status"] == "blocked"
            assert exhausted["attempt_ordinals"] == [1, 2, 3]
            assert exhausted["next_attempt_eligible_at"] is None
            assert (
                client.get(f"/api/daily-tracks/{retry_track}").json()["blocked_reason"]
                == "DailyTrack exhausted its automatic infrastructure retries."
            )
            assert client.get(f"/api/daily-tracks/{retry_track}").json()["blocked_code"] == (
                "INFRASTRUCTURE_RETRIES_EXHAUSTED"
            )
            assert runtime.daily_tracks.process_next() is False
            lifecycle_failures = [
                event
                for event in failure_events
                if event["event"]
                in {
                    "tracking_attempt_failed",
                    "tracking_retry_scheduled",
                    "daily_track_blocked",
                }
            ]
            assert [event["event"] for event in lifecycle_failures] == [
                "tracking_attempt_failed",
                "tracking_retry_scheduled",
                "tracking_attempt_failed",
                "tracking_retry_scheduled",
                "tracking_attempt_failed",
                "daily_track_blocked",
            ]
            assert [event["level"] for event in lifecycle_failures] == [
                "WARNING",
                "WARNING",
                "WARNING",
                "WARNING",
                "ERROR",
                "WARNING",
            ]
            assert all(
                event["failure_code"] == "INFRASTRUCTURE_FAILURE"
                for event in lifecycle_failures
            )
        finally:
            unavailable_s3.close()

        _publish_head(
            settings,
            sessions=(*seed_sessions, *backlog),
            price_offset=2,
            expected_manifest=backlog_head,
        )
        restarted_processor = DailyTrackService(
            runtime.database,
            publication=runtime.publication,
            dataset_lifecycle=DatasetLifecycle(runtime.database, settings.data_mount),
            generation_store=MountedGenerationStore(settings.data_mount),
            execution_memory_bytes=settings.tracking_execution_memory_bytes,
        )
        assert restarted_processor.process_next() is False

        retry = client.post(
            f"/api/daily-tracks/{retry_track}/retry",
            json={"request_id": "tracking-retry-cycle-explicit"},
        )
        assert retry.status_code == 202
        assert retry.json()["status"] == "active"
        assert runtime.daily_tracks.process_next() is True
        recovered = _tracking_retry_state(settings, retry_track)
        assert recovered["track_status"] == "active"
        assert recovered["progression_status"] == "succeeded"
        assert recovered["target_sessions"] == first["target_sessions"]
        assert recovered["cycle_ordinal"] == 2
        assert recovered["attempt_cycles"] == [1, 1, 1, 2]
        assert recovered["attempt_ordinals"] == [1, 2, 3, 1]
        assert recovered["attempt_generations"][:3] == [backlog_head] * 3
        assert recovered["attempt_generations"][3] != backlog_head
        assert (
            client.get(f"/api/daily-tracks/{retry_track}").json()["strategy_session"]
            == first["target_sessions"][-1].isoformat()
        )


@pytest.mark.skipif(
    not core_environment_is_configured(),
    reason="the isolated Core PostgreSQL/RustFS runtime is not configured",
)
def test_blocked_and_retry_wait_tracks_stop_without_future_attempts(
    tmp_path: Path,
    pro_quota_policy: QuotaPolicy,
) -> None:
    settings = replace(CoreSettings.from_environment(), data_mount=tmp_path)
    drop_product_schemas(settings)
    initialize_core(settings.database_url)
    seed_sessions = ("2026-08-03", "2026-08-04", "2026-08-05")
    head = _publish_head(settings, sessions=seed_sessions, price_offset=0)

    with TestClient(create_app(settings)) as client:
        runtime = client.app.state.core_runtime
        track_ids: list[str] = []
        for index in range(2):
            run_id = client.post(
                "/api/research-runs",
                json=_run_command(f"stop-non-running-track-{index}"),
            ).json()["id"]
            assert runtime.research_runs.process_next() is True
            track_ids.append(
                str(
                    client.post(
                        f"/api/research-runs/{run_id}/daily-tracks",
                        json={"request_id": f"stop-non-running-track-{index}"},
                    ).json()["id"]
                )
            )
        _publish_head(
            settings,
            sessions=(*seed_sessions, "2026-08-06"),
            price_offset=1,
            expected_manifest=head,
        )

        capacity_blocker = DailyTrackService(
            runtime.database,
            publication=runtime.publication,
            dataset_lifecycle=DatasetLifecycle(runtime.database, settings.data_mount),
            generation_store=MountedGenerationStore(settings.data_mount),
            execution_memory_bytes=1,
        )
        blocked_track, retry_wait_track = track_ids
        _refresh_daily_track(client, blocked_track, "stop-blocked-track-refresh")
        assert capacity_blocker.process_next() is True
        assert client.get(f"/api/daily-tracks/{blocked_track}").json()["status"] == "blocked"
        stop_events: list[dict[str, object]] = []

        def lossy_stop_event(event: dict[str, object]) -> None:
            stop_events.append(event)
            with runtime.database.transaction() as transaction:
                committed = transaction.execute(
                    "SELECT status FROM daily_tracks.tracks WHERE id = %s",
                    (blocked_track,),
                ).fetchone()
            assert committed == {"status": "stopped"}
            raise RuntimeError("simulated Stop telemetry loss canary-secret")

        stopper = DailyTrackService(
            runtime.database,
            publication=runtime.publication,
            dataset_lifecycle=DatasetLifecycle(runtime.database, settings.data_mount),
            generation_store=MountedGenerationStore(settings.data_mount),
            lifecycle_event=lossy_stop_event,
        )
        blocked_stop = stopper.stop(
            _stored_daily_track_researcher_id(runtime.database, blocked_track),
            blocked_track,
            StopDailyTrackCommand(request_id="stop-capacity-blocked-track"),
        )
        assert blocked_stop is not None
        assert blocked_stop.status == "stopped"
        assert stop_events == [
            {
                "component": "core_api",
                "event": "daily_track_stopped",
                "status": "stopped",
                "track_id": blocked_track,
            }
        ]
        blocked_state = _tracking_retry_state(settings, blocked_track)
        assert blocked_state["progression_status"] == "cancelled"
        assert blocked_state["attempt_ordinals"] == []

        unavailable_s3 = boto3.client(
            "s3",
            endpoint_url="http://127.0.0.1:1",
            aws_access_key_id=settings.s3_access_key_id,
            aws_secret_access_key=settings.s3_secret_access_key,
            region_name=settings.s3_region,
            config=Config(
                connect_timeout=0.1,
                read_timeout=0.1,
                retries={"max_attempts": 0},
            ),
        )
        try:
            failing = DailyTrackService(
                runtime.database,
                publication=Publication(
                    runtime.database,
                    unavailable_s3,
                    bucket=settings.s3_bucket,
                ),
                dataset_lifecycle=DatasetLifecycle(runtime.database, settings.data_mount),
                generation_store=MountedGenerationStore(settings.data_mount),
            )
            _refresh_daily_track(client, retry_wait_track, "stop-retry-wait-track-refresh")
            with pytest.raises(DailyTrackProgressionFailed):
                failing.process_next()
        finally:
            unavailable_s3.close()
        retry_wait = client.get(f"/api/daily-tracks/{retry_wait_track}").json()
        assert retry_wait["progress"]["phase"] == "retry_wait"
        retry_wait_stop = client.post(
            f"/api/daily-tracks/{retry_wait_track}/stop",
            json={"request_id": "stop-retry-wait-track"},
        )
        assert retry_wait_stop.status_code == 202
        assert retry_wait_stop.json()["status"] == "stopped"
        stopped_state = _tracking_retry_state(settings, retry_wait_track)
        assert stopped_state["progression_status"] == "cancelled"
        assert stopped_state["attempt_ordinals"] == [1]
        assert stopped_state["next_attempt_eligible_at"] is None

    with TestClient(create_app(settings)) as restarted:
        assert restarted.app.state.core_runtime.daily_tracks.process_next() is False
        assert _tracking_retry_state(settings, retry_wait_track)["attempt_ordinals"] == [1]


@pytest.mark.skipif(
    not core_environment_is_configured(),
    reason="the isolated Core PostgreSQL/RustFS runtime is not configured",
)
def test_tracking_pool_timeout_enters_the_transient_cycle(
    tmp_path: Path,
) -> None:
    settings = replace(CoreSettings.from_environment(), data_mount=tmp_path)
    drop_product_schemas(settings)
    initialize_core(settings.database_url)
    seed_sessions = ("2026-08-03", "2026-08-04", "2026-08-05")
    head = _publish_head(settings, sessions=seed_sessions, price_offset=0)

    with TestClient(create_app(settings)) as client:
        runtime = client.app.state.core_runtime
        run_id = client.post(
            "/api/research-runs",
            json=_run_command("tracking-heartbeat-pool-timeout"),
        ).json()["id"]
        assert runtime.research_runs.process_next() is True
        track_id = str(
            client.post(
                f"/api/research-runs/{run_id}/daily-tracks",
                json={"request_id": "tracking-heartbeat-pool-timeout-activation"},
            ).json()["id"]
        )
        _publish_head(
            settings,
            sessions=(*seed_sessions, "2026-08-06"),
            price_offset=1,
            expected_manifest=head,
        )

        constrained = _InspectableTrackingPostgresDatabase(
            settings.database_url,
            pool_max_size=3,
            pool_timeout_seconds=0.2,
        )
        constrained.open()
        failed_requests_before = constrained.failed_request_count()
        injected = Event()
        tracking_events: list[dict[str, object]] = []
        heartbeat_timed_out = Event()

        def exhaust_pool_during_calculation(event: dict[str, object]) -> None:
            tracking_events.append(event)
            if (
                injected.is_set()
                or event.get("event") != "tracking_execution_progress"
                or event.get("phase") != "calculating"
            ):
                return
            injected.set()
            poll = Event()
            with constrained.transaction(), constrained.transaction():
                failed_requests = constrained.failed_request_count()
                for _ in range(500):
                    if constrained.failed_request_count() > failed_requests:
                        heartbeat_timed_out.set()
                        return
                    poll.wait(0.01)
                raise AssertionError("Tracking heartbeat pool request did not time out")

        processor = DailyTrackService(
            constrained,
            publication=runtime.publication,
            dataset_lifecycle=DatasetLifecycle(constrained, settings.data_mount),
            generation_store=MountedGenerationStore(settings.data_mount),
            lease_seconds=1,
            heartbeat_seconds=0.05,
        )
        _refresh_daily_track(client, track_id, "tracking-pool-timeout-refresh")
        try:
            with pytest.raises(DailyTrackProgressionFailed):
                processor.process_next(on_execution_event=exhaust_pool_during_calculation)
            assert injected.is_set()
            assert heartbeat_timed_out.is_set()
            assert constrained.failed_request_count() > failed_requests_before
        finally:
            constrained.close()

        retry_wait = _tracking_retry_state(settings, track_id)
        assert retry_wait["track_status"] == "active"
        assert retry_wait["attempt_ordinals"] == [1]
        assert retry_wait["attempt_failures"] == ["InfrastructureFailure"]
        assert retry_wait["retry_delay_seconds"] == pytest.approx(5, abs=0.01)
        state = _stored_tracking_activation(settings, track_id)
        assert state["current_checkpoint_session"].isoformat() == seed_sessions[-1]
        assert state["active_pin_count"] == 0
        failure_events = [
            event
            for event in tracking_events
            if event["event"]
            in {
                "tracking_attempt_heartbeat_failed",
                "tracking_attempt_failed",
                "tracking_retry_scheduled",
            }
        ]
        assert [event["event"] for event in failure_events] == [
            "tracking_attempt_heartbeat_failed",
            "tracking_attempt_failed",
            "tracking_retry_scheduled",
        ]
        assert all(event["level"] == "WARNING" for event in failure_events)
        assert failure_events[-1]["failure_code"] == "INFRASTRUCTURE_FAILURE"
        assert not {
            "tracking_checkpoint_published",
            "tracking_head_advanced",
        } & {event["event"] for event in tracking_events}

        _make_tracking_retry_eligible(settings, track_id)
        assert runtime.daily_tracks.process_next() is True
        assert (
            client.get(f"/api/daily-tracks/{track_id}").json()["strategy_session"]
            == "2026-08-06"
        )


@pytest.mark.skipif(
    not core_environment_is_configured(),
    reason="the isolated Core PostgreSQL/RustFS runtime is not configured",
)
def test_tracking_retry_blocks_when_current_generation_breaks_the_frozen_target(
    tmp_path: Path,
) -> None:
    settings = replace(CoreSettings.from_environment(), data_mount=tmp_path)
    drop_product_schemas(settings)
    initialize_core(settings.database_url)
    seed_sessions = ("2026-08-03", "2026-08-04", "2026-08-05")
    seed_head = _publish_head(settings, sessions=seed_sessions, price_offset=0)

    with TestClient(create_app(settings)) as client:
        runtime = client.app.state.core_runtime
        run_id = client.post(
            "/api/research-runs",
            json=_run_command("tracking-generation-mismatch-seed"),
        ).json()["id"]
        assert runtime.research_runs.process_next() is True
        track_id = client.post(
            f"/api/research-runs/{run_id}/daily-tracks",
            json={"request_id": "tracking-generation-mismatch-activation"},
        ).json()["id"]
        frozen_target = ("2026-08-06", "2026-08-07", "2026-08-10")
        target_head = _publish_head(
            settings,
            sessions=(*seed_sessions, *frozen_target),
            price_offset=1,
            expected_manifest=seed_head,
        )
        _refresh_daily_track(client, track_id, "tracking-generation-mismatch-refresh")

        def kill_first_attempt(event: dict[str, object]) -> None:
            if event["event"] == "tracking_execution_child_started":
                os.kill(int(event["child_pid"]), 9)

        with pytest.raises(DailyTrackProgressionFailed):
            runtime.daily_tracks.process_next(on_execution_event=kill_first_attempt)

        mismatched_generation = _publish_head(
            settings,
            sessions=(*seed_sessions, frozen_target[0], frozen_target[-1]),
            price_offset=2,
            expected_manifest=target_head,
        )
        retry = client.post(
            f"/api/daily-tracks/{track_id}/retry",
            json={"request_id": "tracking-generation-mismatch-retry"},
        )
        assert retry.status_code == 202
        with pytest.raises(DailyTrackProgressionFailed):
            runtime.daily_tracks.process_next()

        detail = client.get(f"/api/daily-tracks/{track_id}").json()
        assert detail["status"] == "blocked"
        assert detail["strategy_session"] == seed_sessions[-1]
        with runtime.database.transaction() as transaction:
            progression = transaction.execute(
                """
                SELECT target_sessions, status
                FROM daily_tracks.session_progressions
                WHERE track_id = %s
                """,
                (track_id,),
            ).fetchone()
            attempts = transaction.execute(
                """
                SELECT ordinal, data_generation_id, status
                FROM daily_tracks.session_progression_attempts
                WHERE track_id = %s
                ORDER BY ordinal
                """,
                (track_id,),
            ).fetchall()
        assert progression is not None
        assert [value.isoformat() for value in progression["target_sessions"]] == list(
            frozen_target
        )
        assert progression["status"] == "blocked"
        assert [row["data_generation_id"] for row in attempts] == [
            target_head,
            mismatched_generation,
        ]
        assert [row["status"] for row in attempts] == ["failed", "failed"]
        state = _stored_tracking_activation(settings, str(track_id))
        assert state["current_checkpoint_session"].isoformat() == seed_sessions[-1]
        assert state["checkpoint_count"] == 1
        assert state["active_pin_count"] == 0


@pytest.mark.skipif(
    not core_environment_is_configured(),
    reason="the isolated Core PostgreSQL/RustFS runtime is not configured",
)
def test_financial_admission_explains_coverage_without_blocking_market_only_formulae(
    tmp_path: Path,
) -> None:
    settings = replace(CoreSettings.from_environment(), data_mount=tmp_path)
    drop_product_schemas(settings)
    initialize_core(settings.database_url)
    sessions = (
        "2010-01-04",
        "2010-04-20",
        "2010-04-21",
        "2026-08-03",
        "2026-08-04",
        "2026-08-05",
        "2026-08-06",
        "2026-08-07",
    )
    _publish_composite_head(settings, sessions=sessions, financial_through="2026-08-06")

    with TestClient(create_app(settings)) as client:
        rejected = client.post(
            "/api/research-runs",
            json=_run_command(
                "financial-outside-coverage",
                formula="revenue",
                start_date="2026-08-07",
                end_date="2026-08-07",
            ),
        )
        assert rejected.status_code == 422
        issues = rejected.json()["issues"]
        assert len(issues) == 1
        assert issues[0]["code"] == "FINANCIAL_CALCULATION_OUTSIDE_COVERAGE"
        assert issues[0]["field"] == "formula"
        assert "equity.financial_pit" in issues[0]["message"]
        assert "2010-01-04 to 2026-08-06" in issues[0]["message"]

        market_only = client.post(
            "/api/research-runs",
            json=_run_command(
                "market-only-after-finance-cutoff",
                start_date="2026-08-07",
                end_date="2026-08-07",
            ),
        )
        assert market_only.status_code == 202


@pytest.mark.skipif(
    not core_environment_is_configured(),
    reason="the isolated Core PostgreSQL/RustFS runtime is not configured",
)
def test_industry_admission_requires_only_neutralized_period_coverage(
    tmp_path: Path,
) -> None:
    settings = replace(CoreSettings.from_environment(), data_mount=tmp_path)
    drop_product_schemas(settings)
    initialize_core(settings.database_url)
    sessions = (
        "2010-01-04",
        "2026-08-03",
        "2026-08-04",
        "2026-08-05",
        "2026-08-06",
        "2026-08-07",
    )
    market_head = _publish_head(
        settings,
        sessions=sessions,
        price_offset=0,
        include_industry=False,
    )

    with TestClient(create_app(settings)) as client:
        missing = client.post(
            "/api/research-runs",
            json=_run_command(
                "industry-not-ready",
                start_date="2026-08-07",
                end_date="2026-08-07",
                neutralization="industry",
            ),
        )
        assert missing.status_code == 422
        issues = missing.json()["issues"]
        assert len(issues) == 1
        assert issues[0]["code"] == "INDUSTRY_CALCULATION_OUTSIDE_COVERAGE"
        assert "equity.industry_membership" in issues[0]["message"]
        assert "not ready" in issues[0]["message"]
        common_missing = client.post(
            "/api/research-runs",
            json=_run_command(
                "industry-common-not-ready", start_date="2026-08-07", end_date="2026-08-07",
                neutralization="none", formula="close * industry_return(801010)",
            ),
        )
        assert common_missing.status_code == 422, common_missing.text
        common_issue = common_missing.json()["issues"][0]
        assert common_issue["code"] == "INDUSTRY_CALCULATION_OUTSIDE_COVERAGE"
        assert common_issue["field"] == "formula"
        assert common_issue["range"]["start"]["offset"] == 0
        assert common_issue["range"]["end"]["offset"] == len("close * industry_return(801010)")


    _publish_composite_head(
        settings,
        sessions=sessions,
        industry_through="2026-08-06",
        expected_manifest=market_head,
    )

    with TestClient(create_app(settings)) as client:
        rejected = client.post(
            "/api/research-runs",
            json=_run_command(
                "industry-outside-coverage",
                start_date="2026-08-07",
                end_date="2026-08-07",
                neutralization="industry",
            ),
        )
        assert rejected.status_code == 422
        issues = rejected.json()["issues"]
        assert len(issues) == 1
        assert issues[0]["code"] == "INDUSTRY_CALCULATION_OUTSIDE_COVERAGE"
        assert issues[0]["field"] == "neutralization"
        assert "equity.industry_membership" in issues[0]["message"]
        assert "2010-01-04 to 2026-08-06" in issues[0]["message"]

        market_only = client.post(
            "/api/research-runs",
            json=_run_command(
                "industry-not-required",
                start_date="2026-08-07",
                end_date="2026-08-07",
                neutralization="none",
            ),
        )
        assert market_only.status_code == 202


@pytest.mark.skipif(
    not core_environment_is_configured(),
    reason="the isolated Core PostgreSQL/RustFS runtime is not configured",
)
def test_fixed_role_worker_replicas_claim_distinct_runs_and_tracks(
    tmp_path: Path,
    pro_quota_policy: QuotaPolicy,
) -> None:
    settings = replace(CoreSettings.from_environment(), data_mount=tmp_path)
    drop_product_schemas(settings)
    initialize_core(settings.database_url)
    sessions = ("2026-08-03", "2026-08-04", "2026-08-05")
    head = _publish_head(settings, sessions=sessions, price_offset=0)

    with TestClient(create_app(settings)) as client:
        guarded_run_id = client.post(
            "/api/research-runs",
            json=_run_command("single-research-owner"),
        ).json()["id"]
        research_owner = _start_claim_barrier_worker(settings, "research")
        assert _wait_for_barrier_claim(research_owner)["run_id"] == guarded_run_id
        rejected_research_owner = _run_worker_once(settings, "research")
        assert rejected_research_owner.returncode == 0, (
            rejected_research_owner.stdout + rejected_research_owner.stderr
        )
        assert not [
            event
            for event in _worker_events(rejected_research_owner)
            if event["event"] == "research_run_claimed"
        ]
        _release_claim_barrier_worker(research_owner)
        assert _stored_execution(settings, guarded_run_id)["attempt_count"] == 1

        run_ids = [
            client.post(
                "/api/research-runs",
                json=_run_command(f"replicated-research-worker-{index}"),
            ).json()["id"]
            for index in range(2)
        ]
        research_workers = _run_worker_replicas(settings, "research", 2)
        assert all(worker.returncode == 0 for worker in research_workers)
        assert {
            client.get(f"/api/research-runs/{run_id}").json()["status"] for run_id in run_ids
        } == {"succeeded"}
        assert {
            event["run_id"]
            for worker in research_workers
            for event in _worker_events(worker)
            if event["event"] == "research_run_claimed"
        } == set(run_ids)
        research_events = [event for worker in research_workers for event in _worker_events(worker)]
        assert {
            (event["run_id"], event["attempt_id"])
            for event in research_events
            if event["event"] == "research_execution_child_started"
        } == {
            (event["run_id"], event["attempt_id"])
            for event in research_events
            if event["event"] == "research_run_claimed"
        }
        assert {
            (event["run_id"], event["attempt_id"])
            for event in research_events
            if event["event"] == "research_execution_child_acknowledged"
        } == {
            (event["run_id"], event["attempt_id"])
            for event in research_events
            if event["event"] == "research_run_claimed"
        }

        guarded_track_id = client.post(
            f"/api/research-runs/{guarded_run_id}/daily-tracks",
            json={"request_id": "single-tracking-owner"},
        ).json()["id"]
        extended_sessions = (*sessions, "2026-08-06")
        _publish_head(
            settings,
            sessions=extended_sessions,
            price_offset=1,
            expected_manifest=head,
        )
        _refresh_daily_track(client, guarded_track_id, "single-tracking-owner-refresh")
        tracking_owner = _start_claim_barrier_worker(settings, "tracking")
        assert _wait_for_barrier_claim(tracking_owner)["track_id"] == guarded_track_id
        rejected_tracking_owner = _run_worker_once(settings, "tracking")
        assert rejected_tracking_owner.returncode == 0, (
            rejected_tracking_owner.stdout + rejected_tracking_owner.stderr
        )
        assert not [
            event
            for event in _worker_events(rejected_tracking_owner)
            if event["event"] == "tracking_advance_claimed"
        ]
        _release_claim_barrier_worker(tracking_owner)
        guarded_track_state = _stored_tracking_activation(settings, guarded_track_id)
        assert guarded_track_state["progression_count"] == 1
        assert guarded_track_state["attempt_count"] == 1

        track_ids = [
            client.post(
                f"/api/research-runs/{run_id}/daily-tracks",
                json={"request_id": f"replicated-tracking-worker-{index}"},
            ).json()["id"]
            for index, run_id in enumerate(run_ids)
        ]
        for index, track_id in enumerate(track_ids):
            _refresh_daily_track(
                client,
                str(track_id),
                f"replicated-tracking-worker-refresh-{index}",
            )
        tracking_workers = _run_worker_replicas(settings, "tracking", 2)
        assert all(worker.returncode == 0 for worker in tracking_workers), "\n\n".join(
            f"tracking worker {index} exited {worker.returncode}\n"
            f"stdout:\n{worker.stdout}\n"
            f"stderr:\n{worker.stderr}"
            for index, worker in enumerate(tracking_workers)
        )
        assert {
            client.get(f"/api/daily-tracks/{track_id}").json()["strategy_session"]
            for track_id in track_ids
        } == {extended_sessions[-1]}
        assert {
            event["track_id"]
            for worker in tracking_workers
            for event in _worker_events(worker)
            if event["event"] == "tracking_advance_claimed"
        } == set(track_ids)


@pytest.mark.skipif(
    not core_environment_is_configured(),
    reason="the isolated Core PostgreSQL/RustFS runtime is not configured",
)
def test_research_execution_refuses_obsolete_numeric_contract(tmp_path: Path) -> None:
    settings = replace(CoreSettings.from_environment(), data_mount=tmp_path)
    drop_product_schemas(settings)
    initialize_core(settings.database_url)
    sessions = ("2026-08-03", "2026-08-04", "2026-08-05")
    _publish_head(settings, sessions=sessions, price_offset=0)

    with TestClient(create_app(settings)) as client:
        accepted = client.post(
            "/api/research-runs",
            json=_run_command("obsolete-research-numeric-contract"),
        )
        run_id = accepted.json()["id"]
        _replace_research_numeric_contract(
            settings,
            run_id,
            "obsolete-numeric-contract",
        )

        assert client.app.state.core_runtime.research_runs.process_next() is True

        detail = client.get(f"/api/research-runs/{run_id}").json()
        assert detail["status"] == "failed"
        assert detail["failure_reason"] == (
            "Research execution contract does not match this runtime."
        )
        assert "result" not in detail
        stored = _stored_execution(settings, run_id)
        assert stored["attempt_failure_reason"] == "ContractMismatch"
        assert stored["result_manifest_sha256"] is None
        assert stored["active_pin_count"] == 0


@pytest.mark.skipif(
    not core_environment_is_configured(),
    reason="the isolated Core PostgreSQL/RustFS runtime is not configured",
)
def test_tracking_execution_refuses_obsolete_numeric_contract(tmp_path: Path) -> None:
    settings = replace(CoreSettings.from_environment(), data_mount=tmp_path)
    drop_product_schemas(settings)
    initialize_core(settings.database_url)
    sessions = ("2026-08-03", "2026-08-04", "2026-08-05")
    head = _publish_head(settings, sessions=sessions, price_offset=0)

    with TestClient(create_app(settings)) as client:
        run_id = client.post(
            "/api/research-runs",
            json=_run_command("obsolete-tracking-numeric-contract"),
        ).json()["id"]
        assert client.app.state.core_runtime.research_runs.process_next() is True
        track_id = client.post(
            f"/api/research-runs/{run_id}/daily-tracks",
            json={"request_id": "obsolete-tracking-contract-activation"},
        ).json()["id"]
        _replace_tracking_numeric_contract(
            settings,
            track_id,
            "obsolete-numeric-contract",
        )
        extended_sessions = (*sessions, "2026-08-06")
        _publish_head(
            settings,
            sessions=extended_sessions,
            price_offset=1,
            expected_manifest=head,
        )
        _refresh_daily_track(client, track_id, "obsolete-tracking-contract-refresh")

        with pytest.raises(DailyTrackProgressionFailed):
            client.app.state.core_runtime.daily_tracks.process_next()

        stored = _stored_tracking_activation(settings, track_id)
        assert stored["track_status"] == "blocked"
        assert stored["latest_attempt_failure_reason"] == "NumericContractError"
        assert stored["current_checkpoint_session"].isoformat() == sessions[-1]
        assert stored["active_pin_count"] == 0


@pytest.mark.skipif(
    not core_environment_is_configured(),
    reason="the isolated Core PostgreSQL/RustFS runtime is not configured",
)
def test_interior_benchmark_gap_keeps_successful_run_comparison_unavailable(
    tmp_path: Path,
) -> None:
    settings = replace(
        CoreSettings.from_environment(),
        data_mount=tmp_path / "canonical-data",
        benchmark_mount=tmp_path / "benchmark-data",
    )
    drop_product_schemas(settings)
    initialize_core(settings.database_url)
    sessions = ("2026-08-03", "2026-08-04", "2026-08-05", "2026-08-06")
    benchmark = PreparedBenchmarkSnapshots(settings.benchmark_mount).prepare(
        (
            BenchmarkLevel("2010-01-04", "3500"),
            BenchmarkLevel(sessions[0], "4000"),
            BenchmarkLevel(sessions[1], "4040"),
            BenchmarkLevel(sessions[3], "4120"),
        ),
        published_at=datetime(2026, 8, 6, 18, tzinfo=UTC),
    )
    _publish_head(
        settings, sessions=sessions, price_offset=0,
        benchmark_snapshot_sha256=benchmark.sha256,
    )

    with TestClient(create_app(settings)) as client:
        accepted = client.post(
            "/api/research-runs",
            json=_run_command(
                "interior-benchmark-gap",
                start_date=sessions[0],
                end_date=sessions[-1],
            ),
        )
        assert accepted.status_code == 202
        run_id = accepted.json()["id"]

        assert client.app.state.core_runtime.research_runs.process_next() is True

        detail = client.get(f"/api/research-runs/{run_id}").json()
        assert detail["status"] == "succeeded"
        assert detail["key_metrics"]["annualized_excess_return"] is None
        assert detail["result"]["strategy"]["comparison"] == {
            "status": "unavailable",
            "reason": "benchmark_snapshot_unavailable",
        }
        assert detail["result"]["strategy"]["summary"]["metrics"][
            "annualized_excess_return"
        ] is None


@pytest.mark.skipif(
    not core_environment_is_configured(),
    reason="the isolated Core PostgreSQL/RustFS runtime is not configured",
)
def test_attempt_uses_the_generation_frozen_when_run_is_admitted(tmp_path: Path) -> None:
    settings = replace(
        CoreSettings.from_environment(),
        data_mount=tmp_path / "canonical-data",
        benchmark_mount=tmp_path / "benchmark-data",
    )
    drop_product_schemas(settings)
    initialize_core(settings.database_url)
    sessions = ("2026-08-03", "2026-08-04", "2026-08-05")
    benchmark = PreparedBenchmarkSnapshots(settings.benchmark_mount).prepare(
        (
            BenchmarkLevel("2010-01-04", "3500"),
            BenchmarkLevel(sessions[0], "4000"),
            BenchmarkLevel(sessions[1], "4040"),
            BenchmarkLevel(sessions[2], "4080"),
        ),
        published_at=datetime(2026, 8, 5, 18, tzinfo=UTC),
    )
    head_a = _publish_head(
        settings, sessions=sessions, price_offset=0,
        benchmark_snapshot_sha256=benchmark.sha256,
    )

    with TestClient(create_app(settings)) as client:
        accepted = client.post(
            "/api/research-runs",
            json=_run_command("attempt-start-head"),
        )
        assert accepted.status_code == 202
        run_id = accepted.json()["id"]
        head_b = _publish_head(
            settings,
            sessions=sessions,
            price_offset=1,
            expected_manifest=head_a,
            benchmark_snapshot_sha256=benchmark.sha256,
        )

        completed = _run_worker_once(settings)
        assert completed.returncode == 0, completed.stdout + completed.stderr

        detail = client.get(f"/api/research-runs/{run_id}")
        assert detail.status_code == 200
        public_run = detail.json()
        assert public_run["status"] == "succeeded"
        assert public_run["batch_id"] is None
        assert public_run["universe"] == "top300"
        assert set(public_run) == {
            "id",
            "batch_id",
            "status",
            "name",
            "folder_id",
            "created_at",
            "start_date",
            "end_date",
            "formula_summary",
            "research_kind",
            "universe",
            "key_metrics",
            "input",
            "progress",
            "execution_timing",
            "result",
        }
        assert public_run["execution_timing"]["started_at"] is not None
        assert public_run["execution_timing"]["finished_at"] is not None
        assert public_run["execution_timing"]["elapsed_seconds"] >= 0
        assert public_run["execution_timing"]["is_final"] is True
        assert set(public_run["result"]) == {
            "strategy",
            "terminal_strategy_state",
            "provenance",
        }
        assert set(public_run["result"]["provenance"]) == {
            "schema_version",
            "research_run_id",
            "research_kind",
            "immutable_input_sha256",
            "calculation_contracts",
            "semantic_versions",
        }
        assert len(public_run["result"]["strategy"]["observations"]) == 3
        comparison = public_run["result"]["strategy"]["comparison"]
        assert comparison["status"] == "available"
        assert comparison["entry"]["session"] == sessions[1]
        assert comparison["terminal"]["session"] == sessions[-1]
        result_metrics = public_run["result"]["strategy"]["summary"]["metrics"]
        assert result_metrics["annualized_excess_return"] is not None
        assert result_metrics["annualized_excess_return"] == comparison["metrics"][
            "annualized_excess_return"
        ]
        assert public_run["key_metrics"] == {
            "research_kind": "strategy_backtest",
            "annualized_excess_return": result_metrics["annualized_excess_return"],
            "sharpe": result_metrics["sharpe"],
            "maximum_drawdown": result_metrics["maximum_drawdown"]["value"],
        }
        terminal_account = public_run["result"]["terminal_strategy_state"]
        assert terminal_account["session"] == sessions[-1]
        assert (
            terminal_account["net_nav"]
            == public_run["result"]["strategy"]["observations"][-1]["net_nav"]
        )
        assert set(terminal_account) == {
            "session",
            "gross_cash",
            "net_cash",
            "gross_nav",
            "net_nav",
            "cumulative_transaction_cost",
            "positions",
            "close_risk_nav_cny",
            "research_phase",
            "pending_target",
            "decision_state",
            "contract_checksum",
        }
        assert "generation" not in str(public_run).lower()

        stored = _stored_execution(settings, run_id)
        assert stored["attempt_data_generation_id"] == head_a
        assert stored["attempt_data_through_session"].isoformat() == sessions[-1]
        assert stored["result_provenance"]["data_generation_id"] == head_a
        assert stored["result_provenance"]["data_through_session"] == sessions[-1]
        assert stored["active_pin_count"] == 0

        tracking = client.post(
            f"/api/research-runs/{run_id}/daily-tracks",
            json={"request_id": "attempt-start-head-track"},
        )
        assert tracking.status_code == 201
        track = tracking.json()
        assert track == {
            "id": track["id"],
            "status": "active",
            "seed_run_id": run_id,
            "result_checksum_sha256": track["result_checksum_sha256"],
            "origin_session": sessions[-1],
            "strategy_session": sessions[-1],
        }
        assert "release" not in str(track).lower()
        assert "generation" not in str(track).lower()
        assert client.get("/api/daily-tracks").json()["items"] == [
            {**track, "seed_name": "Attempt-scoped current data"},
        ]
        track_detail = client.get(f"/api/daily-tracks/{track['id']}")
        assert track_detail.status_code == 200
        assert track_detail.json()["origin"]["terminal_account"] == terminal_account
        activation = _stored_tracking_activation(settings, track["id"])
        assert activation["origin_session"].isoformat() == sessions[-1]
        assert activation["current_checkpoint_session"].isoformat() == sessions[-1]
        assert activation["checkpoint_count"] == 1
        assert activation["progression_count"] == 0
        assert activation["terminal_strategy_state"]["session"] == sessions[-1]
        replay = client.post(
            f"/api/research-runs/{run_id}/daily-tracks",
            json={"request_id": "attempt-start-head-track"},
        )
        assert replay.status_code == 201
        assert replay.json() == track

        extended_sessions = (*sessions, "2026-08-06", "2026-08-07")
        head_c = _publish_head(
            settings,
            sessions=extended_sessions,
            price_offset=2,
            expected_manifest=head_b,
            benchmark_snapshot_sha256=benchmark.sha256,
        )
        claimed = Event()
        continue_advance = Event()
        runtime = client.app.state.core_runtime

        def tracking_barrier(stage: str, _track_id: str, _target: str) -> None:
            if stage == "claimed":
                claimed.set()
                assert continue_advance.wait(timeout=10)

        processor = DailyTrackService(
            runtime.database,
            publication=runtime.publication,
            dataset_lifecycle=DatasetLifecycle(
                runtime.database,
                settings.data_mount,
            ),
            generation_store=MountedGenerationStore(settings.data_mount),
            progress=tracking_barrier,
        )
        _refresh_daily_track(client, str(track["id"]), "attempt-start-head-first-refresh")
        with ThreadPoolExecutor(max_workers=1) as executor:
            future = executor.submit(processor.process_next)
            assert claimed.wait(timeout=10)
            latest_sessions = (*extended_sessions, "2026-08-10")
            head_d = _publish_head(
                settings,
                sessions=latest_sessions,
                price_offset=3,
                expected_manifest=head_c,
                benchmark_snapshot_sha256=benchmark.sha256,
            )
            continue_advance.set()
            assert future.result(timeout=20) is True

        pinned_detail = client.get(f"/api/daily-tracks/{track['id']}").json()
        assert pinned_detail["strategy_session"] == extended_sessions[-1]
        assert pinned_detail["data_through_session"] == latest_sessions[-1]
        assert pinned_detail["lag_sessions"] == 1

        idle = _run_worker_once(settings, "tracking")
        assert idle.returncode == 0, idle.stdout + idle.stderr
        assert (
            client.get(f"/api/daily-tracks/{track['id']}").json()["strategy_session"]
            == extended_sessions[-1]
        )
        _refresh_daily_track(client, str(track["id"]), "attempt-start-head-second-refresh")
        completed = _run_worker_once(settings, "tracking")
        assert completed.returncode == 0, completed.stdout + completed.stderr

        caught_up = client.get(f"/api/daily-tracks/{track['id']}")
        assert caught_up.status_code == 200
        caught_up_detail = caught_up.json()
        assert caught_up_detail["strategy_session"] == latest_sessions[-1]
        assert caught_up_detail["data_through_session"] == latest_sessions[-1]
        assert caught_up_detail["lag_sessions"] == 0
        assert [
            observation["session"] for observation in caught_up_detail["strategy"]["observations"]
        ] == list(latest_sessions)
        assert "release" not in caught_up.text.lower()
        assert "generation" not in caught_up.text.lower()
        progressed = _stored_tracking_activation(settings, track["id"])
        assert progressed["current_checkpoint_session"].isoformat() == (latest_sessions[-1])
        assert progressed["checkpoint_count"] == 3
        assert progressed["progression_count"] == 2
        assert progressed["active_pin_count"] == 0
        proof = runtime.daily_tracks.verify_persisted_equivalence(
            _stored_daily_track_researcher_id(runtime.database, track["id"]),
            track["id"],
        )
        assert proof.status == "equivalent"
        assert proof.head_session == latest_sessions[-1]
        assert proof.session_sequence == (
            sessions[-1],
            *extended_sessions[len(sessions) :],
            latest_sessions[-1],
        )
        assert proof.checkpoint_count == 2
        assert len(proof.checkpoint_evidence_sha256s) == 2
        assert "release" not in repr(proof).lower()
        assert "generation" not in repr(proof).lower()
        origin = TrackingOrigin.model_validate(progressed["origin"])
        store = MountedGenerationStore(settings.data_mount)
        canonical_c = open_complete_refresh_basis(store, head_c)
        research_data_c = _research_data(canonical_c)
        calendar_c = research_sessions(research_data_c)
        prior_c = slice_research_sessions(research_data_c, calendar_c[: len(sessions)])
        reference_origin = restore_tracking_origin(
            origin,
            activation["terminal_strategy_state"],
            prior_c,
        )
        reference_c = advance(
            AdvanceInput(
                prior_state=reference_origin,
                target_research_data=research_data_c,
                appended_sessions=list(extended_sessions[len(sessions) :]),
                continuation=advance_continuation(
                    run_input=reference_origin.run_input_with_research_data(prior_c),
                    prior_continuation=empty_continuation(),
                    target_research_data=prior_c,
                    appended_sessions=calendar_c[: len(sessions)],
                ),
                calculation_scope="forward_tracking",
            )
        )
        checkpoint_c = project_tracking_checkpoint(
            reference_c,
            prior_observation_state=initial_tracking_observation_state(
                sessions[-1], activation["terminal_strategy_state"]["net_nav"],
            ),
            retained_strategy_sessions=list(extended_sessions[len(sessions) :]),
        )
        canonical_d = open_complete_refresh_basis(store, head_d)
        research_data_d = _research_data(canonical_d)
        calendar_d = research_sessions(research_data_d)
        prior_d = slice_research_sessions(research_data_d, calendar_d[:-1])
        restored_c = restore_tracking_checkpoint(checkpoint_c, research_data=prior_d)
        reference_d = advance(
            AdvanceInput(
                prior_state=restored_c,
                target_research_data=research_data_d,
                appended_sessions=[latest_sessions[-1]],
                continuation=advance_continuation(
                    run_input=restored_c.run_input_with_research_data(prior_d),
                    prior_continuation=empty_continuation(),
                    target_research_data=prior_d,
                    appended_sessions=calendar_d[:-1],
                ),
                calculation_scope="forward_tracking",
            )
        )
        assert progressed["terminal_strategy_state"] == terminal_strategy_state(reference_d)

        _publish_head(
            settings,
            sessions=(*latest_sessions, "2026-08-11"),
            price_offset=4,
            expected_manifest=head_d,
            benchmark_snapshot_sha256=benchmark.sha256,
        )
        stop_claimed = Event()
        finish_stopped_advance = Event()
        stop_events: list[dict[str, object]] = []
        cooperative_stop_requested = Event()
        allow_cooperative_stop = Event()
        publication_count_before_stop = _publication_manifest_count(settings)

        def stop_barrier(stage: str, _track_id: str, _target: str) -> None:
            if stage == "prepared":
                stop_claimed.set()
                assert finish_stopped_advance.wait(timeout=10)

        stopped_processor = DailyTrackService(
            runtime.database,
            publication=runtime.publication,
            dataset_lifecycle=DatasetLifecycle(runtime.database, settings.data_mount),
            generation_store=MountedGenerationStore(settings.data_mount),
            progress=stop_barrier,
        )
        _refresh_daily_track(client, str(track["id"]), "attempt-start-head-stop-refresh")

        def capture_stop_event(event: dict[str, object]) -> None:
            stop_events.append(event)
            if event.get("event") == "tracking_execution_child_stop_requested":
                cooperative_stop_requested.set()
                assert allow_cooperative_stop.wait(timeout=10)

        with ThreadPoolExecutor(max_workers=1) as executor:
            future = executor.submit(
                stopped_processor.process_next,
                on_execution_event=capture_stop_event,
            )
            assert stop_claimed.wait(timeout=10)
            stopped = client.post(
                f"/api/daily-tracks/{track['id']}/stop",
                json={"request_id": "attempt-start-head-track-stop"},
            )
            assert stopped.status_code == 202
            assert stopped.json()["status"] == "stopping"
            assert cooperative_stop_requested.wait(timeout=5)
            stopped_while_child_live = _stored_tracking_activation(
                settings,
                track["id"],
            )
            assert stopped_while_child_live["active_pin_count"] == 1
            stopping_detail = client.get(f"/api/daily-tracks/{track['id']}").json()
            assert stopping_detail["status"] == "stopping"
            assert stopping_detail["progress"]["phase"] == "stopping"
            assert _publication_manifest_count(settings) == publication_count_before_stop
            allow_cooperative_stop.set()
            poll = Event()
            deadline = monotonic() + 5
            while monotonic() < deadline:
                if client.get(f"/api/daily-tracks/{track['id']}").json()["status"] == "stopped":
                    break
                poll.wait(0.01)
            else:
                raise AssertionError("cooperative Stop was not confirmed in five seconds")
            finish_stopped_advance.set()
            assert future.result(timeout=20) is True
        assert any(
            event.get("event") == "tracking_execution_child_exited"
            for event in stop_events
        )
        stopped_events = [
            event for event in stop_events if event["event"] == "daily_track_stopped"
        ]
        assert len(stopped_events) == 1
        assert stopped_events[0]["track_id"] == track["id"]
        assert stopped_events[0]["attempt_id"].startswith("track_attempt_")
        assert not any(
            event.get("event") == "tracking_execution_child_termination_requested"
            for event in stop_events
        )
        terminal_detail = client.get(f"/api/daily-tracks/{track['id']}").json()
        assert terminal_detail["status"] == "stopped"
        assert terminal_detail["progress"]["phase"] == "stopped"
        stopped_replay = client.post(
            f"/api/daily-tracks/{track['id']}/stop",
            json={"request_id": "attempt-start-head-track-stop"},
        )
        assert stopped_replay.status_code == 202
        assert stopped_replay.json() == stopped.json()
        assert runtime.daily_tracks.process_next() is False
        stopped_state = _stored_tracking_activation(settings, track["id"])
        assert stopped_state["current_checkpoint_session"].isoformat() == (latest_sessions[-1])
        assert stopped_state["checkpoint_count"] == 3
        assert stopped_state["cancelled_progression_count"] == 1
        assert stopped_state["cancelled_attempt_count"] == 1
        assert stopped_state["active_pin_count"] == 0
        assert _publication_manifest_count(settings) == publication_count_before_stop

        forced_run = client.post(
            "/api/research-runs",
            json=_run_command("forced-tracking-stop"),
        )
        assert forced_run.status_code == 202
        assert runtime.research_runs.process_next() is True
        forced_track = client.post(
            f"/api/research-runs/{forced_run.json()['id']}/daily-tracks",
            json={"request_id": "forced-tracking-stop-activation"},
        )
        assert forced_track.status_code == 201
        forced_track_id = str(forced_track.json()["id"])
        forced_prepared = Event()
        release_forced = Event()
        forced_events: list[dict[str, object]] = []

        def forced_stop_barrier(stage: str, _track_id: str, _target: str) -> None:
            if stage == "prepared":
                forced_prepared.set()
                assert release_forced.wait(timeout=10)

        def force_child_to_ignore_cooperative_stop(event: dict[str, object]) -> None:
            forced_events.append(event)
            if event.get("event") == "tracking_execution_result_received":
                os.kill(int(event["child_pid"]), signal.SIGSTOP)

        forced_processor = DailyTrackService(
            runtime.database,
            publication=runtime.publication,
            dataset_lifecycle=DatasetLifecycle(runtime.database, settings.data_mount),
            generation_store=MountedGenerationStore(settings.data_mount),
            progress=forced_stop_barrier,
        )
        _refresh_daily_track(client, forced_track_id, "forced-tracking-stop-refresh")
        with ThreadPoolExecutor(max_workers=1) as executor:
            future = executor.submit(
                forced_processor.process_next,
                on_execution_event=force_child_to_ignore_cooperative_stop,
            )
            assert forced_prepared.wait(timeout=10)
            stop_started = monotonic()
            forced_stop = client.post(
                f"/api/daily-tracks/{forced_track_id}/stop",
                json={"request_id": "forced-tracking-stop-command"},
            )
            assert forced_stop.status_code == 202
            assert forced_stop.json()["status"] == "stopping"
            poll = Event()
            deadline = stop_started + 5
            while monotonic() < deadline:
                if client.get(f"/api/daily-tracks/{forced_track_id}").json()[
                    "status"
                ] == "stopped":
                    break
                poll.wait(0.01)
            else:
                raise AssertionError("healthy supervisor did not confirm Stop in five seconds")
            assert _stored_tracking_activation(settings, forced_track_id)[
                "active_pin_count"
            ] == 0
            assert monotonic() - stop_started < 5
            release_forced.set()
            assert future.result(timeout=5) is True
        assert any(
            event.get("event") == "tracking_execution_child_termination_requested"
            for event in forced_events
        )
        assert [
            event["event"]
            for event in forced_events
            if event["event"] == "daily_track_stopped"
        ] == ["daily_track_stopped"]
        assert client.get(f"/api/daily-tracks/{forced_track_id}").json()[
            "status"
        ] == "stopped"
        assert _stored_tracking_activation(settings, forced_track_id)["active_pin_count"] == 0

    with TestClient(create_app(settings)) as restarted:
        reopened = restarted.get(f"/api/research-runs/{run_id}")
        assert reopened.status_code == 200
        assert reopened.json() == public_run
        completed = _run_worker_once(settings)
        assert completed.returncode == 0, completed.stdout + completed.stderr
        assert _stored_execution(settings, run_id)["attempt_count"] == 1
        reopened_track = restarted.get(f"/api/daily-tracks/{track['id']}")
        assert reopened_track.status_code == 200
        assert "release" not in reopened_track.text.lower()
        assert "generation" not in reopened_track.text.lower()


@pytest.mark.skipif(
    not core_environment_is_configured(),
    reason="the isolated Core PostgreSQL/RustFS runtime is not configured",
)
def test_research_delete_preserves_track_until_explicit_stop_and_delete(
    tmp_path: Path,
) -> None:
    settings = replace(CoreSettings.from_environment(), data_mount=tmp_path)
    drop_product_schemas(settings)
    initialize_core(settings.database_url)
    seed_sessions = ("2026-08-03", "2026-08-04", "2026-08-05")
    seed_head = _publish_head(settings, sessions=seed_sessions, price_offset=0)

    with TestClient(create_app(settings)) as client:
        accepted = client.post(
            "/api/research-runs",
            json=_run_command("delete-preserves-track-seed"),
        )
        assert accepted.status_code == 202
        run_id = str(accepted.json()["id"])
        runtime = client.app.state.core_runtime
        assert runtime.research_runs.process_next() is True
        stored_run = _stored_execution(settings, run_id)
        result_manifest = str(stored_run["result_manifest_sha256"])

        tracking = client.post(
            f"/api/research-runs/{run_id}/daily-tracks",
            json={"request_id": "delete-preserves-track-activation"},
        )
        assert tracking.status_code == 201
        track_id = str(tracking.json()["id"])
        assert client.delete(f"/api/daily-tracks/{track_id}").status_code == 409

        assert client.delete(f"/api/research-runs/{run_id}").status_code == 204
        assert client.delete(f"/api/research-runs/{run_id}").status_code == 404
        assert client.get(f"/api/research-runs/{run_id}").status_code == 404
        surviving = client.get(f"/api/daily-tracks/{track_id}")
        assert surviving.status_code == 200
        assert surviving.json()["origin"]["seed_run_id"] == run_id
        assert surviving.json()["origin"]["seed_research_available"] is False
        assert surviving.json()["strategy_session"] == seed_sessions[-1]
        with runtime.database.transaction() as transaction:
            assert transaction.execute(
                "SELECT 1 FROM publication.manifests WHERE sha256 = %s",
                (result_manifest,),
            ).fetchone() == {"?column?": 1}
            research_counts = transaction.execute(
                """
                SELECT
                    (SELECT count(*) FROM research_runs.runs WHERE id = %s) AS runs,
                    (SELECT count(*) FROM research_runs.attempts WHERE run_id = %s) AS attempts,
                    (SELECT count(*) FROM research_runs.admission_requests
                     WHERE run_id = %s) AS admissions,
                    (SELECT count(*) FROM research_runs.start_tracking_receipts
                     WHERE seed_run_id = %s) AS tracking_receipts
                """,
                (run_id, run_id, run_id, run_id),
            ).fetchone()
        assert research_counts == {
            "runs": 0,
            "attempts": 0,
            "admissions": 0,
            "tracking_receipts": 0,
        }

        advanced_sessions = (*seed_sessions, "2026-08-06", "2026-08-07")
        advanced_head = _publish_head(
            settings,
            sessions=advanced_sessions,
            price_offset=1,
            expected_manifest=seed_head,
        )
        worker_cache_root = tmp_path / "separate-worker-cache"
        worker_tracks = DailyTrackService(
            runtime.database,
            publication=runtime.publication,
            dataset_lifecycle=DatasetLifecycle(runtime.database, settings.data_mount),
            generation_store=MountedGenerationStore(settings.data_mount),
            working_cache_root=worker_cache_root,
        )
        _refresh_daily_track(client, track_id, "delete-preserves-track-refresh")
        assert worker_tracks.process_next() is True
        worker_cache_paths = list(worker_cache_root.glob("*.json"))
        assert len(worker_cache_paths) == 1
        advanced = client.get(f"/api/daily-tracks/{track_id}")
        assert advanced.status_code == 200
        assert advanced.json()["strategy_session"] == advanced_sessions[-1]
        assert advanced.json()["origin"]["seed_research_available"] is False

        with runtime.database.transaction() as transaction:
            checkpoint_manifests = {
                str(row["manifest_sha256"])
                for row in transaction.execute(
                    """
                    SELECT manifest_sha256
                    FROM daily_tracks.session_checkpoints
                    WHERE track_id = %s
                    """,
                    (track_id,),
                ).fetchall()
            }
            owned_manifests = checkpoint_manifests | {result_manifest}
            owned_objects = {
                str(row["object_sha256"])
                for row in transaction.execute(
                    """
                    SELECT object_sha256
                    FROM publication.manifest_objects
                    WHERE manifest_sha256 = ANY(%s)
                    """,
                    (list(owned_manifests),),
                ).fetchall()
            }
        assert checkpoint_manifests
        assert owned_objects

        stopped = client.post(
            f"/api/daily-tracks/{track_id}/stop",
            json={"request_id": "delete-preserves-track-stop"},
        )
        assert stopped.status_code == 202
        assert stopped.json()["status"] == "stopped"
        assert worker_cache_paths[0].is_file()
        assert worker_tracks.reconcile_working_cache() == 1
        assert not worker_cache_paths[0].exists()
        stopped_state = _stored_tracking_activation(settings, track_id)
        assert stopped_state["current_checkpoint_session"].isoformat() == advanced_sessions[-1]
        assert {
            str(row["manifest_sha256"])
            for row in _tracking_checkpoint_history(settings, track_id)
        } == checkpoint_manifests
        assert client.delete(f"/api/daily-tracks/{track_id}").status_code == 204
        assert client.delete(f"/api/daily-tracks/{track_id}").status_code == 404
        assert client.get(f"/api/daily-tracks/{track_id}").status_code == 404

        with runtime.database.transaction() as transaction:
            track_counts = transaction.execute(
                """
                SELECT
                    (SELECT count(*) FROM daily_tracks.tracks WHERE id = %s) AS tracks,
                    (SELECT count(*) FROM daily_tracks.session_tracking_states
                     WHERE track_id = %s) AS states,
                    (SELECT count(*) FROM daily_tracks.session_checkpoints
                     WHERE track_id = %s) AS checkpoints,
                    (SELECT count(*) FROM daily_tracks.session_progressions
                     WHERE track_id = %s) AS progressions,
                    (SELECT count(*) FROM daily_tracks.session_progression_attempts
                     WHERE track_id = %s) AS attempts,
                    (SELECT count(*) FROM daily_tracks.stop_receipts
                     WHERE track_id = %s) AS stop_receipts,
                    (SELECT count(*) FROM daily_tracks.refresh_receipts
                     WHERE track_id = %s) AS refresh_receipts,
                    (SELECT count(*) FROM daily_tracks.retry_receipts
                     WHERE track_id = %s) AS retry_receipts,
                    (SELECT count(*) FROM publication.manifests
                     WHERE sha256 = ANY(%s)) AS owned_manifests,
                    (SELECT count(*) FROM publication.objects
                     WHERE sha256 = ANY(%s)) AS owned_objects,
                    (SELECT count(*) FROM publication.object_deletions) AS pending_deletions
                """,
                (
                    track_id,
                    track_id,
                    track_id,
                    track_id,
                    track_id,
                    track_id,
                    track_id,
                    track_id,
                    list(owned_manifests),
                    list(owned_objects),
                ),
            ).fetchone()
        assert track_counts == {
            "tracks": 0,
            "states": 0,
            "checkpoints": 0,
            "progressions": 0,
            "attempts": 0,
            "stop_receipts": 0,
            "refresh_receipts": 0,
            "retry_receipts": 0,
            "owned_manifests": 0,
            "owned_objects": 0,
            "pending_deletions": 0,
        }
        current_head = DatasetLifecycle(
            runtime.database,
            settings.data_mount,
        ).current_pointer()
        assert current_head is not None
        assert current_head.generation_manifest_sha256 == advanced_head
        assert (
            MountedGenerationStore(settings.data_mount)
            .validate_generation(advanced_head)
            .manifest_sha256
            == advanced_head
        )
        s3 = boto3.client(
            "s3",
            endpoint_url=settings.s3_endpoint_url,
            aws_access_key_id=settings.s3_access_key_id,
            aws_secret_access_key=settings.s3_secret_access_key,
            region_name=settings.s3_region,
        )
        remaining_keys = {
            str(item["Key"])
            for item in s3.list_objects_v2(
                Bucket=settings.s3_bucket,
                Prefix="publication/v1/sha256/",
            ).get("Contents", [])
        }
        assert (
            not {f"publication/v1/sha256/{digest[:2]}/{digest}" for digest in owned_objects}
            & remaining_keys
        )


@pytest.mark.skipif(
    not core_environment_is_configured(),
    reason="the isolated Core PostgreSQL/RustFS runtime is not configured",
)
def test_delete_races_linearize_with_cancel_and_stop(tmp_path: Path) -> None:
    settings = replace(CoreSettings.from_environment(), data_mount=tmp_path)
    drop_product_schemas(settings)
    initialize_core(settings.database_url)
    _publish_head(
        settings,
        sessions=("2026-08-03", "2026-08-04", "2026-08-05"),
        price_offset=0,
    )

    with TestClient(create_app(settings)) as client:
        queued = client.post(
            "/api/research-runs",
            json=_run_command("delete-cancel-race"),
        )
        run_id = str(queued.json()["id"])
        assert client.delete(f"/api/research-runs/{run_id}").status_code == 409
        run_barrier = Barrier(2)

        def cancel_run():
            run_barrier.wait(timeout=10)
            return client.post(
                f"/api/experiments/{run_id}/cancel",
                json={"request_id": "delete-cancel-race-cancel"},
            )

        def delete_run():
            run_barrier.wait(timeout=10)
            return client.delete(f"/api/research-runs/{run_id}")

        with ThreadPoolExecutor(max_workers=2) as executor:
            cancel_future = executor.submit(cancel_run)
            delete_future = executor.submit(delete_run)
            cancel_response = cancel_future.result(timeout=30)
            delete_response = delete_future.result(timeout=30)
        assert cancel_response.status_code in {200, 404}
        assert delete_response.status_code in {204, 409}
        remaining_run = client.get(f"/api/research-runs/{run_id}")
        if remaining_run.status_code == 200:
            assert remaining_run.json()["status"] == "cancelled"
            assert client.delete(f"/api/research-runs/{run_id}").status_code == 204
        else:
            assert remaining_run.status_code == 404
        assert client.delete(f"/api/research-runs/{run_id}").status_code == 404

        seed = client.post(
            "/api/research-runs",
            json=_run_command("delete-stop-race"),
        )
        seed_run_id = str(seed.json()["id"])
        runtime = client.app.state.core_runtime
        assert runtime.research_runs.process_next() is True
        tracking = client.post(
            f"/api/research-runs/{seed_run_id}/daily-tracks",
            json={"request_id": "delete-stop-race-activation"},
        )
        track_id = str(tracking.json()["id"])
        track_barrier = Barrier(2)

        def stop_track():
            track_barrier.wait(timeout=10)
            return client.post(
                f"/api/daily-tracks/{track_id}/stop",
                json={"request_id": "delete-stop-race-stop"},
            )

        def delete_track():
            track_barrier.wait(timeout=10)
            return client.delete(f"/api/daily-tracks/{track_id}")

        with ThreadPoolExecutor(max_workers=2) as executor:
            stop_future = executor.submit(stop_track)
            delete_future = executor.submit(delete_track)
            stop_response = stop_future.result(timeout=30)
            delete_response = delete_future.result(timeout=30)
        assert stop_response.status_code in {202, 404}
        assert delete_response.status_code in {204, 409}
        remaining_track = client.get(f"/api/daily-tracks/{track_id}")
        if remaining_track.status_code == 200:
            assert remaining_track.json()["status"] == "stopped"
            assert client.delete(f"/api/daily-tracks/{track_id}").status_code == 204
        else:
            assert remaining_track.status_code == 404
        assert client.delete(f"/api/daily-tracks/{track_id}").status_code == 404


@pytest.mark.skipif(
    not core_environment_is_configured(),
    reason="the isolated Core PostgreSQL/RustFS runtime is not configured",
)
def test_current_data_track_limit_releases_capacity_after_stop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Three slots cover active, blocked and stopping occupancy in one race.
    # Catalog-specific Free/Pro/Max limits have their own billing tests.
    policy = QuotaPolicy(timezone="Asia/Shanghai", weekly_model_budget_nanodollars=1_000_000_000,
                         daily_run_limit=100, active_daily_track_limit=3)
    monkeypatch.setattr("thesistrace.entrypoints.runtime.quota_policy_lookup",
                        lambda _origin: lambda _rid: policy)
    settings = replace(CoreSettings.from_environment(), data_mount=tmp_path)
    drop_product_schemas(settings)
    initialize_core(settings.database_url)
    seed_head = _publish_head(
        settings,
        sessions=("2026-08-03", "2026-08-04", "2026-08-05"),
        price_offset=0,
    )

    with TestClient(create_app(settings)) as client:
        run_ids: list[str] = []
        for index in range(4):
            accepted = client.post(
                "/api/research-runs",
                json=_run_command(f"current-track-capacity-{index}"),
            )
            assert accepted.status_code == 202
            run_ids.append(str(accepted.json()["id"]))
        # Keep one real Worker process boundary; the remaining capacity seeds still
        # execute through the production service, Kernel, PostgreSQL, and RustFS.
        completed = _run_worker_once(settings)
        assert completed.returncode == 0, completed.stdout + completed.stderr
        runtime = client.app.state.core_runtime
        for _ in run_ids[1:]:
            assert runtime.research_runs.process_next() is True
        assert runtime.research_runs.process_next() is False
        for run_id in run_ids:
            assert client.get(f"/api/research-runs/{run_id}").json()["status"] == "succeeded"

        zero_tracks = DailyTrackService(runtime.database, publication=runtime.publication,
            quota_policy=lambda _rid: QuotaPolicy(timezone="Asia/Shanghai",
                weekly_model_budget_nanodollars=0, daily_run_limit=0, active_daily_track_limit=0))
        zero_runs = ResearchRunService(runtime.database, publication=runtime.publication,
            activate_track=zero_tracks.activate)
        with pytest.raises(ResearchRunTrackingUnavailable, match="limit of 0") as rejection:
            zero_runs.start_tracking(TEST_RESEARCHER.researcher_id, run_ids[0],
                StartTrackingCommand(request_id="zero-track-policy"))
        assert rejection.value.code == "ACTIVE_DAILY_TRACK_LIMIT_REACHED"
        assert rejection.value.limit == 0
        assert client.get("/api/daily-tracks").json()["items"] == []

        same_seed_barrier = Barrier(4)

        def start_same_seed(index: int):
            same_seed_barrier.wait(timeout=10)
            return client.post(
                f"/api/research-runs/{run_ids[0]}/daily-tracks",
                json={"request_id": f"current-track-same-seed-{index}"},
            )

        with ThreadPoolExecutor(max_workers=4) as executor:
            same_seed_futures = [executor.submit(start_same_seed, index) for index in range(4)]
            same_seed_responses = [future.result(timeout=30) for future in same_seed_futures]
        assert sorted(response.status_code for response in same_seed_responses) == [
            201,
            409,
            409,
            409,
        ]
        first_track = next(
            response.json() for response in same_seed_responses if response.status_code == 201
        )
        assert all(
            response.json() == {"detail": {"code": "DAILY_TRACK_ALREADY_EXISTS", "limit": None}}
            for response in same_seed_responses
            if response.status_code == 409
        )
        assert client.get("/api/daily-tracks").json()["items"] == [
            {**first_track, "seed_name": "Attempt-scoped current data"},
        ]

        tracks: list[dict[str, object]] = [first_track]
        for index, run_id in enumerate(run_ids[1:2], start=1):
            started = client.post(
                f"/api/research-runs/{run_id}/daily-tracks",
                json={"request_id": f"current-track-capacity-start-{index}"},
            )
            assert started.status_code == 201
            tracks.append(started.json())
        assert len(client.get("/api/daily-tracks").json()["items"]) == 2

        capacity_barrier = Barrier(2)

        def race_capacity(index: int):
            capacity_barrier.wait(timeout=10)
            return client.post(
                f"/api/research-runs/{run_ids[2 + index]}/daily-tracks",
                json={"request_id": f"current-track-capacity-race-{index}"},
            )

        with ThreadPoolExecutor(max_workers=2) as executor:
            capacity_futures = [executor.submit(race_capacity, index) for index in range(2)]
            capacity_responses = [future.result(timeout=30) for future in capacity_futures]
        assert sorted(response.status_code for response in capacity_responses) == [
            201,
            409,
        ]
        rejected_index = next(
            index
            for index, response in enumerate(capacity_responses)
            if response.status_code == 409
        )
        rejected_run_id = run_ids[2 + rejected_index]
        assert capacity_responses[rejected_index].json() == {
            "detail": {"code": "ACTIVE_DAILY_TRACK_LIMIT_REACHED", "limit": 3}
        }
        assert (
            len(
                [
                    item
                    for item in client.get("/api/daily-tracks").json()["items"]
                    if item["status"] in {"active", "blocked"}
                ]
            )
            == 3
        )

        _publish_head(
            settings,
            sessions=("2026-08-03", "2026-08-04", "2026-08-05", "2026-08-06"),
            price_offset=1,
            expected_manifest=seed_head,
        )
        stopping_prepared = Event()
        release_stopping = Event()
        stopping_child_live = Event()
        release_stopping_child = Event()

        def hold_stopping_track(stage: str, track_id: str, _target: str) -> None:
            if stage == "prepared":
                assert track_id == tracks[0]["id"]
                stopping_prepared.set()
                assert release_stopping.wait(timeout=10)

        stopping_processor = DailyTrackService(
            runtime.database,
            publication=runtime.publication,
            dataset_lifecycle=DatasetLifecycle(runtime.database, settings.data_mount),
            generation_store=MountedGenerationStore(settings.data_mount),
            progress=hold_stopping_track,
        )
        _refresh_daily_track(
            client,
            str(tracks[0]["id"]),
            "current-track-capacity-refresh",
        )

        def hold_stopping_child(event: dict[str, object]) -> None:
            if event.get("event") == "tracking_execution_child_stop_requested":
                stopping_child_live.set()
                assert release_stopping_child.wait(timeout=10)

        with ThreadPoolExecutor(max_workers=1) as executor:
            future = executor.submit(
                stopping_processor.process_next,
                on_execution_event=hold_stopping_child,
            )
            assert stopping_prepared.wait(timeout=10)
            stopped = client.post(
                f"/api/daily-tracks/{tracks[0]['id']}/stop",
                json={"request_id": "current-track-capacity-stop"},
            )
            assert stopped.status_code == 202
            assert stopped.json()["status"] == "stopping"
            assert stopping_child_live.wait(timeout=5)
            assert client.get(f"/api/daily-tracks/{tracks[0]['id']}").json()[
                "status"
            ] == "stopping"
            still_full = client.post(
                f"/api/research-runs/{rejected_run_id}/daily-tracks",
                json={"request_id": "current-track-capacity-while-stopping"},
            )
            assert still_full.status_code == 409
            release_stopping_child.set()
            release_stopping.set()
            assert future.result(timeout=5) is True
        assert client.get(f"/api/daily-tracks/{tracks[0]['id']}").json()[
            "status"
        ] == "stopped"
        admitted = client.post(
            f"/api/research-runs/{rejected_run_id}/daily-tracks",
            json={"request_id": "current-track-capacity-after-stop"},
        )
        assert admitted.status_code == 201
        final_tracks = client.get("/api/daily-tracks").json()["items"]
        assert len(final_tracks) == 4
        assert (
            len(
                [
                    item
                    for item in final_tracks
                    if item["status"] in {"active", "blocked", "stopping"}
                ]
            )
            == 3
        )

        # The same public service permits an Operator to exceed business capacity.

        extra = client.post("/api/research-runs", json=_run_command("operator-track-seed"))
        assert extra.status_code == 202
        assert runtime.research_runs.process_next() is True
        extra_id = extra.json()["id"]
        assert client.post(f"/api/research-runs/{extra_id}/daily-tracks",
            json={"request_id": "ordinary-extra-track"}).status_code == 409
        operator_tracks = DailyTrackService(runtime.database, publication=runtime.publication,
            quota_policy=lambda _researcher_id: QuotaPolicy(
                timezone="Asia/Shanghai", weekly_model_budget_nanodollars=None,
                daily_run_limit=None, active_daily_track_limit=None))
        operator_runs = ResearchRunService(runtime.database, publication=runtime.publication,
            activate_track=operator_tracks.activate)
        assert operator_runs.start_tracking(TEST_RESEARCHER.researcher_id, extra_id,
            StartTrackingCommand(request_id="operator-extra-track")) is not None
        assert sum(track["status"] in {"active", "blocked", "stopping"}
            for track in client.get("/api/daily-tracks").json()["items"]) == 4


@pytest.mark.skipif(
    not core_environment_is_configured(),
    reason="the isolated Core PostgreSQL/RustFS runtime is not configured",
)
def test_live_tracking_owner_renews_lease_and_blocks_duplicate_claim(
    tmp_path: Path,
) -> None:
    settings = replace(CoreSettings.from_environment(), data_mount=tmp_path)
    drop_product_schemas(settings)
    initialize_core(settings.database_url)
    seed_sessions = ("2026-08-03", "2026-08-04", "2026-08-05")
    seed_head = _publish_head(settings, sessions=seed_sessions, price_offset=0)
    entered_kernel = Event()
    release_kernel = Event()
    owner_events: list[dict[str, object]] = []

    with TestClient(create_app(settings)) as client:
        accepted = client.post(
            "/api/research-runs",
            json=_run_command("tracking-live-owner"),
        )
        assert accepted.status_code == 202
        run_id = str(accepted.json()["id"])
        completed = _run_worker_once(settings)
        assert completed.returncode == 0, completed.stdout + completed.stderr
        tracking = client.post(
            f"/api/research-runs/{run_id}/daily-tracks",
            json={"request_id": "tracking-live-owner-activate"},
        )
        assert tracking.status_code == 201
        track_id = str(tracking.json()["id"])
        _publish_head(
            settings,
            sessions=(*seed_sessions, "2026-08-06"),
            price_offset=1,
            expected_manifest=seed_head,
        )
        runtime = client.app.state.core_runtime
        _refresh_daily_track(client, track_id, "tracking-live-owner-refresh")

        def block_started_child(event: dict[str, object]) -> None:
            owner_events.append(event)
            if (
                event["event"] != "tracking_execution_progress"
                or event.get("phase") != "calculating"
            ):
                return
            entered_kernel.set()
            if not release_kernel.wait(timeout=10):
                raise TimeoutError("live-owner child was not released")

        owner = DailyTrackService(
            runtime.database,
            publication=runtime.publication,
            dataset_lifecycle=DatasetLifecycle(runtime.database, settings.data_mount),
            generation_store=MountedGenerationStore(settings.data_mount),
            lease_seconds=0.4,
            heartbeat_seconds=0.05,
        )
        duplicate = DailyTrackService(
            runtime.database,
            publication=runtime.publication,
            dataset_lifecycle=DatasetLifecycle(runtime.database, settings.data_mount),
            generation_store=MountedGenerationStore(settings.data_mount),
        )
        with ThreadPoolExecutor(max_workers=1) as executor:
            future = executor.submit(
                owner.process_next,
                on_execution_event=block_started_child,
            )
            assert entered_kernel.wait(timeout=10)
            live = client.get(f"/api/daily-tracks/{track_id}").json()
            assert live["progress"] == {
                "head_session": seed_sessions[-1],
                "lag_sessions": 1,
                "phase": "calculating",
                "target_start_session": "2026-08-06",
                "target_end_session": "2026-08-06",
                "target_session_count": 1,
                "completed_target_sessions": 0,
                "current_session": "2026-08-06",
                "cycle_attempt": 1,
                "cycle_attempt_limit": 3,
                "retry_wait": False,
                "next_attempt_eligible_at": None,
            }
            initial_timing = _live_tracking_attempt_timing(settings, track_id)
            try:
                renewed_timing = _wait_for_tracking_lease_renewal(
                    settings,
                    track_id,
                    after_heartbeat=initial_timing["heartbeat_at"],
                )
                assert renewed_timing["lease_expires_at"] > initial_timing["lease_expires_at"]
                duplicate_events: list[dict[str, object]] = []
                assert duplicate.process_next(on_execution_event=duplicate_events.append) is False
                assert duplicate_events == []
            finally:
                release_kernel.set()
            assert future.result(timeout=20) is True

        detail = client.get(f"/api/daily-tracks/{track_id}").json()
        assert detail["strategy_session"] == "2026-08-06"
        stored = _stored_tracking_activation(settings, track_id)
        assert stored["progression_count"] == 1
        assert stored["checkpoint_count"] == 2
        assert stored["active_pin_count"] == 0
        assert not [
            event
            for event in owner_events
            if "heartbeat" in str(event["event"])
        ]


@pytest.mark.skipif(
    not core_environment_is_configured(),
    reason="the isolated Core PostgreSQL/RustFS runtime is not configured",
)
def test_daily_track_recovers_from_its_last_authoritative_checkpoint(
    tmp_path: Path,
    pro_quota_policy: QuotaPolicy,
) -> None:
    settings = replace(CoreSettings.from_environment(), data_mount=tmp_path)
    drop_product_schemas(settings)
    initialize_core(settings.database_url)
    seed_sessions = ("2026-08-03", "2026-08-04", "2026-08-05")
    seed_head = _publish_head(settings, sessions=seed_sessions, price_offset=0)

    with TestClient(create_app(settings)) as client:
        tracks: list[dict[str, object]] = []
        for index in range(2):
            accepted = client.post(
                "/api/research-runs",
                json=_run_command(f"track-recovery-seed-{index}"),
            )
            assert accepted.status_code == 202
            run_id = accepted.json()["id"]
            completed = _run_worker_once(settings)
            assert completed.returncode == 0, completed.stdout + completed.stderr
            tracking = client.post(
                f"/api/research-runs/{run_id}/daily-tracks",
                json={"request_id": f"track-recovery-activate-{index}"},
            )
            assert tracking.status_code == 201
            tracks.append(tracking.json())

        first_track, control_track = tracks
        catch_up_sessions = (*seed_sessions, "2026-08-06", "2026-08-07", "2026-08-10")
        catch_up_head = _publish_head(
            settings,
            sessions=catch_up_sessions,
            price_offset=1,
            expected_manifest=seed_head,
        )
        runtime = client.app.state.core_runtime

        failing = DailyTrackService(
            runtime.database,
            publication=runtime.publication,
            dataset_lifecycle=DatasetLifecycle(runtime.database, settings.data_mount),
            generation_store=MountedGenerationStore(settings.data_mount),
        )
        _refresh_daily_track(
            client,
            str(first_track["id"]),
            "track-recovery-first-refresh",
        )
        _refresh_daily_track(
            client,
            str(control_track["id"]),
            "track-recovery-control-catch-up-refresh",
        )

        def kill_tracking_child(event: dict[str, object]) -> None:
            if event["event"] == "tracking_execution_child_started":
                os.kill(int(event["child_pid"]), 9)

        with pytest.raises(DailyTrackProgressionFailed):
            failing.process_next(on_execution_event=kill_tracking_child)

        blocked = client.get(f"/api/daily-tracks/{first_track['id']}")
        assert blocked.status_code == 200
        assert blocked.json()["status"] == "blocked"
        assert blocked.json()["strategy_session"] == seed_sessions[-1]
        assert blocked.json()["blocked_reason"] == (
            "DailyTrack could not process the current dataset."
        )
        assert "injected" not in blocked.text
        failed_state = _stored_tracking_activation(settings, str(first_track["id"]))
        assert failed_state["current_checkpoint_session"].isoformat() == (seed_sessions[-1])
        assert failed_state["checkpoint_count"] == 1
        assert failed_state["blocked_progression_count"] == 1
        assert failed_state["failed_attempt_count"] == 1
        assert failed_state["active_pin_count"] == 0

        completed = _run_worker_once(settings, "tracking")
        assert completed.returncode == 0, completed.stdout + completed.stderr
        control = client.get(f"/api/daily-tracks/{control_track['id']}").json()
        assert control["strategy_session"] == catch_up_sessions[-1]
        assert control["lag_sessions"] == 0
        assert client.get(f"/api/daily-tracks/{first_track['id']}").json()["status"] == "blocked"

    recovered_sessions = (*catch_up_sessions, "2026-08-11")
    recovered_head = _publish_head(
        settings,
        sessions=recovered_sessions,
        price_offset=2,
        expected_manifest=catch_up_head,
    )
    with TestClient(create_app(settings)) as restarted:
        _refresh_daily_track(
            restarted,
            str(control_track["id"]),
            "track-recovery-control-latest-refresh",
        )
        retry = restarted.post(
            f"/api/daily-tracks/{first_track['id']}/retry",
            json={"request_id": "track-recovery-retry"},
        )
        assert retry.status_code == 202
        assert retry.json()["status"] == "active"
        retry_replay = restarted.post(
            f"/api/daily-tracks/{first_track['id']}/retry",
            json={"request_id": "track-recovery-retry"},
        )
        assert retry_replay.status_code == 202
        assert retry_replay.json() == retry.json()
        retry_conflict = restarted.post(
            f"/api/daily-tracks/{control_track['id']}/retry",
            json={"request_id": "track-recovery-retry"},
        )
        assert retry_conflict.status_code == 409
        assert retry_conflict.json() == {"detail": "DailyTrack Retry request_id conflicts"}
        completed = _run_worker_once(settings, "tracking")
        assert completed.returncode == 0, completed.stdout + completed.stderr

        fair_control = restarted.get(
            f"/api/daily-tracks/{control_track['id']}"
        ).json()
        assert fair_control["strategy_session"] == recovered_sessions[-1]
        assert restarted.get(f"/api/daily-tracks/{first_track['id']}").json()[
            "strategy_session"
        ] == seed_sessions[-1]
        completed = _run_worker_once(settings, "tracking")
        assert completed.returncode == 0, completed.stdout + completed.stderr

        frozen_target = restarted.get(f"/api/daily-tracks/{first_track['id']}").json()
        assert frozen_target["strategy_session"] == catch_up_sessions[-1]
        _refresh_daily_track(
            restarted,
            str(first_track["id"]),
            "track-recovery-latest-refresh",
        )
        completed = _run_worker_once(settings, "tracking")
        assert completed.returncode == 0, completed.stdout + completed.stderr

        recovered = restarted.get(f"/api/daily-tracks/{first_track['id']}")
        assert recovered.status_code == 200
        detail = recovered.json()
        assert detail["status"] == "active"
        assert detail["strategy_session"] == recovered_sessions[-1]
        assert detail["data_through_session"] == recovered_sessions[-1]
        assert detail["lag_sessions"] == 0
        observation_sessions = [
            observation["session"] for observation in detail["strategy"]["observations"]
        ]
        assert observation_sessions == list(recovered_sessions)
        assert len(observation_sessions) == len(set(observation_sessions))
        recovered_state = _stored_tracking_activation(
            settings,
            str(first_track["id"]),
        )
        assert recovered_state["checkpoint_count"] == 3
        assert recovered_state["cancelled_progression_count"] == 0
        assert recovered_state["succeeded_progression_count"] == 2
        assert recovered_state["active_pin_count"] == 0
        recovered_canonical = open_complete_refresh_basis(
            MountedGenerationStore(settings.data_mount), recovered_head
        )
        recovered_research_data = _research_data(recovered_canonical)
        recovered_calendar = research_sessions(recovered_research_data)
        recovery_prior_data = slice_research_sessions(
            recovered_research_data,
            recovered_calendar[: len(seed_sessions)],
        )
        recovery_origin = restore_tracking_origin(
            TrackingOrigin.model_validate(recovered_state["origin"]),
            failed_state["terminal_strategy_state"],
            recovery_prior_data,
        )
        recovery_reference = advance(
            AdvanceInput(
                prior_state=recovery_origin,
                target_research_data=recovered_research_data,
                appended_sessions=list(recovered_sessions[len(seed_sessions) :]),
                continuation=advance_continuation(
                    run_input=recovery_origin.run_input_with_research_data(recovery_prior_data),
                    prior_continuation=empty_continuation(),
                    target_research_data=recovery_prior_data,
                    appended_sessions=recovered_calendar[: len(seed_sessions)],
                ),
                calculation_scope="forward_tracking",
            )
        )
        assert recovered_state["terminal_strategy_state"] == terminal_strategy_state(
            recovery_reference
        )

        stopped_control = restarted.post(
            f"/api/daily-tracks/{control_track['id']}/stop",
            json={"request_id": "track-recovery-control-stop"},
        )
        assert stopped_control.status_code == 202

        stale_sessions = (*recovered_sessions, "2026-08-12")
        stale_head = _publish_head(
            settings,
            sessions=stale_sessions,
            price_offset=3,
            expected_manifest=recovered_head,
        )
        stale_claimed = Event()
        release_stale_worker = Event()
        runtime = restarted.app.state.core_runtime

        def stale_barrier(event: dict[str, object]) -> None:
            if event["event"] == "tracking_execution_result_received":
                stale_claimed.set()
                assert release_stale_worker.wait(timeout=10)

        stale_processor = DailyTrackService(
            runtime.database,
            publication=runtime.publication,
            dataset_lifecycle=DatasetLifecycle(runtime.database, settings.data_mount),
            generation_store=MountedGenerationStore(settings.data_mount),
        )
        _refresh_daily_track(
            restarted,
            str(first_track["id"]),
            "track-recovery-stale-refresh",
        )
        with ThreadPoolExecutor(max_workers=1) as executor:
            stale_future = executor.submit(
                stale_processor.process_next,
                on_execution_event=stale_barrier,
            )
            assert stale_claimed.wait(timeout=10)
            _expire_current_tracking_attempt(settings, str(first_track["id"]))
            assert runtime.daily_tracks.process_next() is False
            lost = restarted.get(f"/api/daily-tracks/{first_track['id']}").json()
            assert lost["status"] == "active"
            assert lost["strategy_session"] == recovered_sessions[-1]
            lost_state = _stored_tracking_activation(
                settings,
                str(first_track["id"]),
            )
            assert lost_state["current_checkpoint_session"].isoformat() == (recovered_sessions[-1])
            assert lost_state["checkpoint_count"] == 3
            assert lost_state["blocked_progression_count"] == 0
            assert lost_state["latest_attempt_failure_reason"] is None
            assert lost_state["active_pin_count"] == 1
            release_stale_worker.set()
            assert stale_future.result(timeout=20) is True

        final = restarted.get(f"/api/daily-tracks/{first_track['id']}").json()
        assert final["status"] == "active"
        assert final["strategy_session"] == stale_sessions[-1]
        assert [
            observation["session"] for observation in final["strategy"]["observations"]
        ] == list(stale_sessions)

        stopped = restarted.post(
            f"/api/daily-tracks/{first_track['id']}/stop",
            json={"request_id": "track-recovery-cache-stop"},
        )
        assert stopped.status_code == 202

        cache_run_ids: list[str] = []
        for index in range(2):
            accepted = restarted.post(
                "/api/research-runs",
                json=_run_command(f"track-recovery-cache-seed-{index}"),
            )
            assert accepted.status_code == 202
            cache_run_ids.append(str(accepted.json()["id"]))
        for _run_id in cache_run_ids:
            completed = _run_worker_once(settings)
            assert completed.returncode == 0, completed.stdout + completed.stderr
        cache_tracks: list[dict[str, object]] = []
        for index, run_id in enumerate(cache_run_ids):
            tracking = restarted.post(
                f"/api/research-runs/{run_id}/daily-tracks",
                json={"request_id": f"track-recovery-cache-activate-{index}"},
            )
            assert tracking.status_code == 201
            cache_tracks.append(tracking.json())
        first_track, control_track = cache_tracks

        cache_sessions = (*stale_sessions, "2026-08-13")
        cache_head = _publish_head(
            settings,
            sessions=cache_sessions,
            price_offset=4,
            expected_manifest=stale_head,
        )
        cache_root = tmp_path / "current-working-cache"
        intact_processor = DailyTrackService(
            runtime.database,
            publication=runtime.publication,
            dataset_lifecycle=DatasetLifecycle(runtime.database, settings.data_mount),
            generation_store=MountedGenerationStore(settings.data_mount),
        )
        cache_processor = DailyTrackService(
            runtime.database,
            publication=runtime.publication,
            dataset_lifecycle=DatasetLifecycle(runtime.database, settings.data_mount),
            generation_store=MountedGenerationStore(settings.data_mount),
            working_cache_root=cache_root,
        )
        _refresh_daily_track(
            restarted,
            str(first_track["id"]),
            "track-recovery-cache-intact-first-refresh",
        )
        _refresh_daily_track(
            restarted,
            str(control_track["id"]),
            "track-recovery-cache-damaged-first-refresh",
        )
        assert intact_processor.process_next() is True
        assert cache_processor.process_next() is True
        cache_path = next(cache_root.glob("*.json"))
        cache_path.write_text("{", encoding="utf-8")
        cache_sessions = (*cache_sessions, "2026-08-14")
        cache_head = _publish_head(
            settings,
            sessions=cache_sessions,
            price_offset=4,
            expected_manifest=cache_head,
        )
        _refresh_daily_track(
            restarted,
            str(first_track["id"]),
            "track-recovery-cache-intact-second-refresh",
        )
        _refresh_daily_track(
            restarted,
            str(control_track["id"]),
            "track-recovery-cache-damaged-second-refresh",
        )
        assert intact_processor.process_next() is True
        assert cache_processor.process_next() is True
        intact_detail = restarted.get(f"/api/daily-tracks/{first_track['id']}").json()
        cache_detail = restarted.get(f"/api/daily-tracks/{control_track['id']}").json()
        assert "factor" not in intact_detail
        assert "factor" not in cache_detail
        assert intact_detail["strategy"] == cache_detail["strategy"]
        assert cache_detail["strategy_session"] == cache_sessions[-1]
        assert [item["session"] for item in cache_detail["strategy"]["observations"]] == list(
            cache_sessions
        )
        assert cache_path.exists()
        assert cache_path.stat().st_size <= MAX_WORKING_CACHE_BYTES
        intact_checkpoint = _stored_tracking_activation(
            settings,
            str(first_track["id"]),
        )
        damaged_checkpoint = _stored_tracking_activation(
            settings,
            str(control_track["id"]),
        )
        assert _checkpoint_payload(
            runtime.publication,
            intact_checkpoint,
        ) == _checkpoint_payload(runtime.publication, damaged_checkpoint)

        authoritative = _stored_tracking_activation(
            settings,
            str(first_track["id"]),
        )
        checkpoint_manifest = str(authoritative["current_checkpoint_manifest_sha256"])
        _remove_manifest_object_reference(settings, checkpoint_manifest)
        unavailable_sessions = (*cache_sessions, "2026-08-24")
        _publish_head(
            settings,
            sessions=unavailable_sessions,
            price_offset=4,
            expected_manifest=cache_head,
        )
        _refresh_daily_track(
            restarted,
            str(first_track["id"]),
            "track-recovery-cache-unavailable-refresh",
        )
        _refresh_daily_track(
            restarted,
            str(control_track["id"]),
            "track-recovery-cache-control-final-refresh",
        )
        completed = _run_worker_once(settings, "tracking")
        assert completed.returncode == 0, completed.stdout + completed.stderr
        next_track = _run_worker_once(settings, "tracking")
        assert next_track.returncode == 0, next_track.stdout + next_track.stderr
        intact_after_failure = restarted.get(f"/api/daily-tracks/{control_track['id']}").json()
        assert intact_after_failure["strategy_session"] == unavailable_sessions[-1]
        unavailable = restarted.get(f"/api/daily-tracks/{first_track['id']}")
        assert unavailable.status_code == 503
        assert unavailable.json() == {"detail": "DailyTrack detail is unavailable"}
        unavailable_state = _stored_tracking_activation(
            settings,
            str(first_track["id"]),
        )
        assert unavailable_state["track_status"] == "blocked"
        assert unavailable_state["current_checkpoint_session"].isoformat() == (cache_sessions[-1])
        assert unavailable_state["checkpoint_count"] == authoritative["checkpoint_count"]
        assert unavailable_state["active_pin_count"] == 0


@pytest.mark.skipif(
    not core_environment_is_configured(),
    reason="the isolated Core PostgreSQL/RustFS runtime is not configured",
)
def test_daily_track_uses_overlap_corrections_only_for_future_sessions(
    tmp_path: Path,
) -> None:
    settings = replace(
        CoreSettings.from_environment(),
        data_mount=tmp_path / "canonical-data",
        benchmark_mount=tmp_path / "benchmark-data",
    )
    drop_product_schemas(settings)
    initialize_core(settings.database_url)
    seed_sessions = (
        "2010-01-04",
        "2026-07-31",
        "2026-08-03",
        "2026-08-04",
        "2026-08-05",
    )
    seed_canonical = _two_instrument_canonical(seed_sessions, corrected=False)
    benchmark = PreparedBenchmarkSnapshots(settings.benchmark_mount).prepare(
        (
            *(
                BenchmarkLevel(session, str(3001 + index))
                for index, session in enumerate(seed_sessions)
            ),
        ),
        published_at=datetime(2026, 8, 5, 8, tzinfo=UTC),
    )
    seed_head = _publish_composite_head(
        settings,
        sessions=seed_sessions,
        operation_id="forward-only-seed",
        benchmark_snapshot_sha256=benchmark.sha256,
    )
    with TestClient(create_app(settings)) as client:
        accepted = client.post(
            "/api/research-runs",
            json=_run_command("forward-only-seed-run", formula="ts_mean(close, 2)"),
        )
        assert accepted.status_code == 202
        run_id = str(accepted.json()["id"])
        completed = _run_worker_once(settings)
        assert completed.returncode == 0, completed.stdout + completed.stderr
        tracking = client.post(
            f"/api/research-runs/{run_id}/daily-tracks",
            json={"request_id": "forward-only-track"},
        )
        assert tracking.status_code == 201
        track_id = str(tracking.json()["id"])
        runtime = client.app.state.core_runtime

        before_state = _stored_tracking_activation(settings, track_id)
        before_history = _tracking_checkpoint_history(settings, track_id)
        before_payload = _checkpoint_payload(runtime.publication, before_state)
        before_checkpoint_text = json.dumps(before_payload, sort_keys=True)
        assert '"orders"' not in before_checkpoint_text
        assert '"fills"' not in before_checkpoint_text
        before_detail = client.get(f"/api/daily-tracks/{track_id}").json()
        assert _position_ids(before_state["terminal_strategy_state"]) == {"equity:000001.SZ"}

        corrected = _two_instrument_canonical(seed_sessions, corrected=True)
        replay_root = tmp_path / "operator-replays"
        replay_root.mkdir()
        correction_outcome = _refresh_via_private_operator(
            settings,
            replay_root=replay_root,
            idempotency_key="forward-only-correction",
            canonical=corrected,
            request_start=seed_sessions[0],
        )
        assert correction_outcome["status"] == "succeeded"
        assert correction_outcome["outcome"] == "published"
        correction_head = DatasetLifecycle(
            runtime.database,
            settings.data_mount,
        ).current_pointer()
        assert correction_head is not None
        assert correction_head.generation_manifest_sha256 != seed_head
        assert correction_head.data_through_session == seed_sessions[-1]

        assert runtime.daily_tracks.process_next() is False
        assert _tracking_checkpoint_history(settings, track_id) == before_history
        unchanged_state = _stored_tracking_activation(settings, track_id)
        assert (
            unchanged_state["current_checkpoint_manifest_sha256"]
            == before_state["current_checkpoint_manifest_sha256"]
        )
        assert _checkpoint_payload(runtime.publication, unchanged_state) == before_payload
        assert client.get(f"/api/daily-tracks/{track_id}").json() == before_detail
        overview = client.get("/api/data")
        assert overview.status_code == 200
        assert set(overview.json()) == {
            "catalog", "generation_manifest_sha256", "available_field_ids", "field_families",
            "market_coverage",
            "financial_coverage",
            "industry_coverage",
            "benchmark_coverage",
            "benchmark_snapshot_sha256",
            "benchmark_last_published_at",
            "data_through_session",
            "last_market_refresh_at",
            "last_financial_refresh_at",
            "last_industry_refresh_at",
            "industry_refresh_status",
            "industry_refresh_failure_code",
            "market_research_readiness",
            "benchmark_research_readiness",
            "financial_research_readiness",
            "industry_research_readiness",
        }
        assert overview.json()["generation_manifest_sha256"] == (
            correction_head.generation_manifest_sha256
        )
        assert overview.json()["catalog"]["generation_manifest_sha256"] == (
            overview.json()["generation_manifest_sha256"]
        )
        assert {field["field_id"] for field in overview.json()["catalog"]["fields"]} == set(
            overview.json()["available_field_ids"]
        )
        assert "correction" not in overview.text.lower()

        impact_sessions = (
            *seed_sessions,
            *_weekday_sessions_after(date.fromisoformat(seed_sessions[-1]), count=2),
        )
        corrected_impact = _two_instrument_canonical(impact_sessions, corrected=True)
        impact_outcome = _refresh_via_private_operator(
            settings,
            replay_root=replay_root,
            idempotency_key="forward-only-impact-sessions",
            canonical=corrected_impact,
            request_start=seed_sessions[0],
        )
        assert impact_outcome["status"] == "succeeded"
        assert impact_outcome["outcome"] == "published"
        _refresh_daily_track(client, track_id, "forward-only-impact-refresh")
        cold_processor = DailyTrackService(
            runtime.database, publication=runtime.publication,
            dataset_lifecycle=DatasetLifecycle(runtime.database, settings.data_mount),
            generation_store=MountedGenerationStore(settings.data_mount),
            working_cache_root=tmp_path / "fresh-forward-only-cache",
        )
        assert cold_processor.process_next() is True

        impact_detail = client.get(f"/api/daily-tracks/{track_id}")
        assert impact_detail.status_code == 200
        assert impact_detail.json()["strategy_session"] == impact_sessions[-1]
        observations = impact_detail.json()["strategy"]["observations"]
        prior_observations = before_detail["strategy"]["observations"]
        assert observations[:len(prior_observations)] == prior_observations
        by_session = {row["session"]: row for row in observations}
        # Aug 6 executes the already-frozen A target. The corrected Aug 5 close
        # affects the Aug 6 mean, whose B decision first trades on Aug 7.
        assert Decimal(by_session[impact_sessions[-2]]["transaction_cost_cny"]) == 0
        assert Decimal(by_session[impact_sessions[-1]]["transaction_cost_cny"]) > 0
        assert "correction" not in impact_detail.text.lower()
        impact_state = _stored_tracking_activation(settings, track_id)
        assert impact_state["checkpoint_count"] == 2
        impact_history = _tracking_checkpoint_history(settings, track_id)
        assert impact_history[0] == before_history[0]
        impact_payload = _checkpoint_payload(runtime.publication, impact_state)
        impact_checkpoint_text = json.dumps(impact_payload, sort_keys=True)
        assert '"orders"' not in impact_checkpoint_text
        assert '"fills"' not in impact_checkpoint_text
        assert _position_ids(impact_state["terminal_strategy_state"]) == {"equity:000002.SZ"}

        seed_research_data = _research_data(seed_canonical)
        counterfactual_prior = restore_tracking_origin(
            TrackingOrigin.model_validate(before_state["origin"]),
            before_state["terminal_strategy_state"],
            seed_research_data,
        )
        uncorrected_impact = _two_instrument_canonical(
            impact_sessions,
            corrected=False,
        )
        uncorrected_research_data = _research_data(uncorrected_impact)
        counterfactual = advance(
            AdvanceInput(
                prior_state=counterfactual_prior,
                target_research_data=uncorrected_research_data,
                appended_sessions=list(impact_sessions[len(seed_sessions) :]),
                continuation=advance_continuation(
                    run_input=counterfactual_prior.run_input_with_research_data(seed_research_data),
                    prior_continuation=empty_continuation(),
                    target_research_data=seed_research_data,
                    appended_sessions=list(seed_sessions),
                ),
                calculation_scope="forward_tracking",
            )
        )
        assert _position_ids(terminal_strategy_state(counterfactual)) == {"equity:000001.SZ"}


@pytest.mark.skipif(
    not core_environment_is_configured(),
    reason="the isolated Core PostgreSQL/RustFS runtime is not configured",
)
def test_attempt_keeps_its_pinned_generation_when_head_moves(tmp_path: Path) -> None:
    settings = replace(CoreSettings.from_environment(), data_mount=tmp_path)
    drop_product_schemas(settings)
    initialize_core(settings.database_url)
    sessions = ("2026-08-03", "2026-08-04", "2026-08-05")
    head_a = _publish_head(settings, sessions=sessions, price_offset=0)
    canonical_a = open_complete_refresh_basis(MountedGenerationStore(settings.data_mount), head_a)
    claimed = Event()
    continue_execution = Event()

    with TestClient(create_app(settings)) as client:
        accepted = client.post(
            "/api/research-runs",
            json=_run_command("attempt-pinned-head"),
        )
        run_id = accepted.json()["id"]
        runtime = client.app.state.core_runtime

        def barrier(stage: str, _run_id: str) -> None:
            if stage == "claimed":
                claimed.set()
                assert continue_execution.wait(timeout=5)

        processor = ResearchRunService(
            runtime.database,
            dataset_lifecycle=DatasetLifecycle(runtime.database, settings.data_mount),
            generation_store=MountedGenerationStore(settings.data_mount),
            publication=runtime.publication,
            execution=SupervisedResearchExecutor(settings.data_mount),
            progress=barrier,
            annualized_excess_calculator=runtime.annualized_excess_calculator,
        )
        worker = Thread(target=processor.process_next)
        worker.start()
        assert claimed.wait(timeout=5)
        assert client.get(f"/api/research-runs/{run_id}").json()["status"] == "running"
        assert client.delete(f"/api/research-runs/{run_id}").status_code == 409
        head_b = _publish_head(
            settings,
            sessions=sessions,
            price_offset=9,
            expected_manifest=head_a,
        )
        continue_execution.set()
        worker.join(timeout=10)
        assert not worker.is_alive()

        stored = _stored_execution(settings, run_id)
        assert stored["attempt_data_generation_id"] == head_a
        assert stored["attempt_data_generation_id"] != head_b
        actual = read_result_bundle(
            runtime.publication.read(
                PublishedRef(
                    manifest_sha256=str(stored["result_manifest_sha256"]),
                    kind="research.result",
                    provenance=stored["result_provenance"],
                )
            ),
            research_kind="strategy_backtest",
        )
        expected = build_result_payload(
            run(_kernel_input(canonical_a, sessions=sessions)),
            research_kind="strategy_backtest",

        )
        assert actual == expected
        assert stored["active_pin_count"] == 0


@pytest.mark.skipif(
    not core_environment_is_configured(),
    reason="the isolated Core PostgreSQL/RustFS runtime is not configured",
)
def test_claim_commits_before_execution_child_receives_generation_request(
    tmp_path: Path,
) -> None:
    settings = replace(CoreSettings.from_environment(), data_mount=tmp_path)
    drop_product_schemas(settings)
    initialize_core(settings.database_url)
    sessions = ("2026-08-03", "2026-08-04", "2026-08-05")
    _publish_head(settings, sessions=sessions, price_offset=0)
    child_started = Event()
    allow_child_request = Event()
    worker_errors: list[BaseException] = []

    with TestClient(create_app(settings)) as client:
        accepted = client.post(
            "/api/research-runs",
            json=_run_command("claim-before-generation-open"),
        )
        assert accepted.status_code == 202
        run_id = accepted.json()["id"]
        runtime = client.app.state.core_runtime
        processor = ResearchRunService(
            runtime.database,
            dataset_lifecycle=DatasetLifecycle(runtime.database, settings.data_mount),
            generation_store=MountedGenerationStore(settings.data_mount),
            publication=runtime.publication,
            execution=SupervisedResearchExecutor(settings.data_mount),
            annualized_excess_calculator=runtime.annualized_excess_calculator,
        )

        def process_one() -> None:
            try:

                def hold_before_request(event: dict[str, object]) -> None:
                    if event["event"] == "research_execution_child_started":
                        child_started.set()
                        assert allow_child_request.wait(timeout=10)

                processor.process_next(on_execution_event=hold_before_request)
            except BaseException as error:  # pragma: no cover - asserted below
                worker_errors.append(error)

        worker = Thread(target=process_one)
        worker.start()
        try:
            assert child_started.wait(timeout=5)
            status_before_child_request = client.get(f"/api/research-runs/{run_id}").json()[
                "status"
            ]
        finally:
            allow_child_request.set()
            worker.join(timeout=15)

        assert not worker.is_alive()
        assert worker_errors == []
        assert status_before_child_request == "running"
        assert client.get(f"/api/research-runs/{run_id}").json()["status"] == "succeeded"


@pytest.mark.skipif(
    not core_environment_is_configured(),
    reason="the isolated Core PostgreSQL/RustFS runtime is not configured",
)
def test_orphaned_research_child_exits_without_mutating_product_state(
    tmp_path: Path,
) -> None:
    settings = replace(CoreSettings.from_environment(), data_mount=tmp_path)
    drop_product_schemas(settings)
    initialize_core(settings.database_url)
    generation_id = _publish_head(
        settings,
        sessions=("2026-08-03", "2026-08-04", "2026-08-05"),
        price_offset=0,
    )

    with TestClient(create_app(settings)) as client:
        run_id = client.post(
            "/api/research-runs",
            json=_run_command("orphaned-research-child"),
        ).json()["id"]
        runtime = client.app.state.core_runtime
        with runtime.database.transaction() as transaction:
            immutable_input = transaction.execute(
                "SELECT immutable_input FROM research_runs.runs WHERE id = %s",
                (run_id,),
            ).fetchone()["immutable_input"]
        publication_count = _publication_manifest_count(settings)
        child_environment = {
            "PATH": os.environ.get("PATH", ""),
            "PYTHONUNBUFFERED": "1",
            "OMP_NUM_THREADS": "1",
            "OPENBLAS_NUM_THREADS": "1",
            "MKL_NUM_THREADS": "1",
            "NUMEXPR_NUM_THREADS": "1",
        }
        child = subprocess.Popen(
            [sys.executable, "-m", "thesistrace.entrypoints.research_child"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env=child_environment,
        )
        assert child.stdin is not None
        child.stdin.write(
            json.dumps(
                {
                    "schema_version": "research-child-request-v1",
                    "data_mount": str(settings.data_mount),
                    "data_generation_id": generation_id,
                    "immutable_input": immutable_input,
                },
                sort_keys=True,
                separators=(",", ":"),
            )
            + "\n"
        )
        child.stdin.flush()
        child.stdin.close()
        child.wait(timeout=15)

        assert child.returncode == 74
        assert client.get(f"/api/research-runs/{run_id}").json()["status"] == "queued"
        with runtime.database.transaction() as transaction:
            attempt_count = transaction.execute(
                "SELECT count(*) AS count FROM research_runs.attempts WHERE run_id = %s",
                (run_id,),
            ).fetchone()["count"]
        assert attempt_count == 0
        assert _publication_manifest_count(settings) == publication_count


@pytest.mark.skipif(
    not core_environment_is_configured(),
    reason="the isolated Core PostgreSQL/RustFS runtime is not configured",
)
def test_orphaned_tracking_child_exits_before_recovery_releases_its_pin(
    tmp_path: Path,
) -> None:
    settings = replace(CoreSettings.from_environment(), data_mount=tmp_path)
    drop_product_schemas(settings)
    initialize_core(settings.database_url)
    seed_sessions = ("2026-08-03", "2026-08-04", "2026-08-05")
    seed_head = _publish_head(settings, sessions=seed_sessions, price_offset=0)

    with TestClient(create_app(settings)) as client:
        run_id = client.post(
            "/api/research-runs",
            json=_run_command("orphaned-tracking-child"),
        ).json()["id"]
        assert client.app.state.core_runtime.research_runs.process_next() is True
        track_id = client.post(
            f"/api/research-runs/{run_id}/daily-tracks",
            json={"request_id": "orphaned-tracking-child-activation"},
        ).json()["id"]
        _publish_head(
            settings,
            sessions=(*seed_sessions, "2026-08-06"),
            price_offset=1,
            expected_manifest=seed_head,
        )
        publication_count = _publication_manifest_count(settings)
        _refresh_daily_track(client, str(track_id), "orphaned-tracking-child-refresh")
        owner = _start_claim_barrier_worker(
            settings,
            "tracking",
            "tracking_execution_result_received",
        )
        try:
            result_event = _wait_for_worker_event(
                owner,
                "tracking_execution_result_received",
            )
            child_pid = int(result_event["child_pid"])
            live_state = _stored_tracking_activation(settings, str(track_id))
            assert live_state["active_pin_count"] == 1
            assert live_state["current_checkpoint_session"].isoformat() == (seed_sessions[-1])

            os.kill(owner.pid, signal.SIGSTOP)
            deadline = monotonic() + 10
            while monotonic() < deadline:
                if _process_state(child_pid).startswith("Z"):
                    break
            else:
                raise AssertionError("Tracking child watchdog did not stop the child")

            owner.kill()
            owner.communicate(timeout=10)
            deadline = monotonic() + 10
            while monotonic() < deadline:
                if not _process_state(child_pid):
                    break
            else:
                raise AssertionError("orphaned Tracking child was not reaped")

            before_recovery = _stored_tracking_activation(settings, str(track_id))
            assert before_recovery["active_pin_count"] == 1
            _expire_current_tracking_attempt(settings, str(track_id))
            recovery_events: list[dict[str, object]] = []
            assert (
                client.app.state.core_runtime.daily_tracks.process_next(
                    on_execution_event=recovery_events.append
                )
                is True
            )
            assert [event["event"] for event in recovery_events] == [
                "tracking_attempt_failed",
                "tracking_retry_scheduled",
            ]
            assert all(event["level"] == "WARNING" for event in recovery_events)
            assert all(event["failure_code"] == "WORKER_LOST" for event in recovery_events)
            assert all(event["track_id"] == track_id for event in recovery_events)

            recovered = _stored_tracking_activation(settings, str(track_id))
            assert recovered["track_status"] == "active"
            assert recovered["latest_attempt_failure_reason"] == "WorkerLost"
            assert recovered["current_checkpoint_session"].isoformat() == (seed_sessions[-1])
            assert recovered["checkpoint_count"] == 1
            assert recovered["active_pin_count"] == 0
            assert _publication_manifest_count(settings) == publication_count
            retry_wait = client.get(f"/api/daily-tracks/{track_id}").json()[
                "progress"
            ]
            assert retry_wait["phase"] == "retry_wait"
            assert retry_wait["cycle_attempt"] == 1
            assert retry_wait["completed_target_sessions"] == 0
            assert (
                client.app.state.core_runtime.daily_tracks.process_next(
                    on_execution_event=recovery_events.append
                )
                is False
            )
            assert len(recovery_events) == 2

            _make_tracking_retry_eligible(settings, str(track_id))
            assert client.app.state.core_runtime.daily_tracks.process_next() is True
            completed = _stored_tracking_activation(settings, str(track_id))
            assert completed["track_status"] == "active"
            assert completed["current_checkpoint_session"].isoformat() == "2026-08-06"
            assert completed["active_pin_count"] == 0
        finally:
            if owner.poll() is None:
                owner.kill()
                owner.communicate(timeout=10)


@pytest.mark.skipif(
    not core_environment_is_configured(),
    reason="the isolated Core PostgreSQL/RustFS runtime is not configured",
)
def test_tracking_stop_survives_owner_loss_until_child_and_lease_are_dead(
    tmp_path: Path,
) -> None:
    settings = replace(CoreSettings.from_environment(), data_mount=tmp_path)
    drop_product_schemas(settings)
    initialize_core(settings.database_url)
    seed_sessions = ("2026-08-03", "2026-08-04", "2026-08-05")
    seed_head = _publish_head(settings, sessions=seed_sessions, price_offset=0)

    with TestClient(create_app(settings)) as client:
        run_id = client.post(
            "/api/research-runs",
            json=_run_command("lost-owner-tracking-stop"),
        ).json()["id"]
        assert client.app.state.core_runtime.research_runs.process_next() is True
        track_id = client.post(
            f"/api/research-runs/{run_id}/daily-tracks",
            json={"request_id": "lost-owner-tracking-stop-activation"},
        ).json()["id"]
        _publish_head(
            settings,
            sessions=(*seed_sessions, "2026-08-06"),
            price_offset=1,
            expected_manifest=seed_head,
        )
        publication_count = _publication_manifest_count(settings)
        _refresh_daily_track(client, str(track_id), "lost-owner-tracking-stop-refresh")
        owner = _start_claim_barrier_worker(
            settings,
            "tracking",
            "tracking_execution_result_received",
        )
        try:
            result_event = _wait_for_worker_event(
                owner,
                "tracking_execution_result_received",
            )
            child_pid = int(result_event["child_pid"])
            os.kill(owner.pid, signal.SIGSTOP)

            stopping = client.post(
                f"/api/daily-tracks/{track_id}/stop",
                json={"request_id": "lost-owner-tracking-stop-command"},
            )
            assert stopping.status_code == 202
            assert stopping.json()["status"] == "stopping"
            pending = _stored_tracking_activation(settings, str(track_id))
            assert pending["track_status"] == "stopping"
            assert pending["active_pin_count"] == 1
            assert client.app.state.core_runtime.daily_tracks.process_next() is False
            assert _stored_tracking_activation(settings, str(track_id))[
                "active_pin_count"
            ] == 1

            deadline = monotonic() + 10
            while monotonic() < deadline:
                if _process_state(child_pid).startswith("Z"):
                    break
            else:
                raise AssertionError("Tracking child watchdog did not stop the child")

            owner.kill()
            owner.communicate(timeout=10)
            deadline = monotonic() + 10
            while monotonic() < deadline:
                if not _process_state(child_pid):
                    break
            else:
                raise AssertionError("stopped Tracking child was not reaped")

            before_lease_expiry = _stored_tracking_activation(settings, str(track_id))
            assert before_lease_expiry["track_status"] == "stopping"
            assert before_lease_expiry["active_pin_count"] == 1
            _expire_current_tracking_attempt(settings, str(track_id))
            stop_recovery_events: list[dict[str, object]] = []
            assert (
                client.app.state.core_runtime.daily_tracks.process_next(
                    on_execution_event=stop_recovery_events.append
                )
                is True
            )
            assert [event["event"] for event in stop_recovery_events] == [
                "daily_track_stopped"
            ]
            assert stop_recovery_events[0]["track_id"] == track_id
            assert stop_recovery_events[0]["attempt_id"].startswith("track_attempt_")

            recovered = _stored_tracking_activation(settings, str(track_id))
            assert recovered["track_status"] == "stopped"
            assert recovered["cancelled_progression_count"] == 1
            assert recovered["cancelled_attempt_count"] == 1
            assert recovered["active_pin_count"] == 0
            assert recovered["current_checkpoint_session"].isoformat() == seed_sessions[-1]
            assert _publication_manifest_count(settings) == publication_count
            assert (
                client.app.state.core_runtime.daily_tracks.process_next(
                    on_execution_event=stop_recovery_events.append
                )
                is False
            )
            assert len(stop_recovery_events) == 1
        finally:
            if owner.poll() is None:
                owner.kill()
                owner.communicate(timeout=10)


@pytest.mark.skipif(
    not core_environment_is_configured(),
    reason="the isolated Core PostgreSQL/RustFS runtime is not configured",
)
def test_insufficient_warmup_is_rejected_before_run_creation(tmp_path: Path) -> None:
    settings = replace(CoreSettings.from_environment(), data_mount=tmp_path)
    drop_product_schemas(settings)
    initialize_core(settings.database_url)
    sessions = ("2026-08-03", "2026-08-04", "2026-08-05")
    _publish_head(settings, sessions=sessions, price_offset=0)

    with TestClient(create_app(settings)) as client:
        rejected = client.post(
            "/api/research-runs",
            json=_run_command(
                "attempt-insufficient-warmup",
                formula="ts_mean(close, 2)",
            ),
        )
        assert rejected.status_code == 422
        assert rejected.json()["issues"] == [
            {
                "code": "INSUFFICIENT_CALCULATION_WARMUP",
                "field": "start_date",
                "message": "Research Period requires 1 sessions before 2026-08-03",
                "severity": "error",
                "range": None,
                "details": {"kind": "warmup", "expected": 1, "actual": "2026-08-03"},
            }
        ]
        assert client.get("/api/research-runs").json()["items"] == []
        assert client.app.state.core_runtime.research_runs.process_next() is False


@pytest.mark.parametrize("session_count", [1, 2])
@pytest.mark.parametrize(
    "research_kind",
    ("factor_evaluation", "strategy_backtest"),
    ids=("factor-evaluation", "strategy-backtest"),
)
@pytest.mark.skipif(
    not core_environment_is_configured(),
    reason="the isolated Core PostgreSQL/RustFS runtime is not configured",
)
def test_short_attempt_publishes_exact_period_and_complete_terminal_state(
    tmp_path: Path,
    session_count: int,
    research_kind: str,
) -> None:
    settings = replace(CoreSettings.from_environment(), data_mount=tmp_path)
    drop_product_schemas(settings)
    initialize_core(settings.database_url)
    sessions = ("2026-08-03", "2026-08-04")[:session_count]
    _publish_head(settings, sessions=sessions, price_offset=0)

    with TestClient(create_app(settings)) as client:
        accepted = client.post(
            "/api/research-runs",
            json=_run_command(
                f"attempt-short-{research_kind}-{session_count}",
                start_date=sessions[0],
                end_date=sessions[-1],
                research_kind=research_kind,
            ),
        )
        run_id = accepted.json()["id"]
        runtime = client.app.state.core_runtime

        assert runtime.research_runs.process_next() is True

        stored = _stored_execution(settings, run_id)
        result = read_result_bundle(
            runtime.publication.read(
                PublishedRef(
                    manifest_sha256=str(stored["result_manifest_sha256"]),
                    kind="research.result",
                    provenance=stored["result_provenance"],
                )
            ),
            research_kind=research_kind,
        )
        expected_result_names = (
            {"factor_summary"}
            if research_kind == "factor_evaluation"
            else {
                "strategy_summary",
                "strategy_daily_observations",
                "terminal_strategy_state",
            }
        )
        assert set(result) == expected_result_names
        if research_kind == "factor_evaluation":
            for horizon in result["factor_summary"]["horizons"].values():
                assert horizon["summary"]["ic"]["mean"] is None
                assert horizon["summary"]["ic"]["icir"] is None
                assert horizon["summary"]["rank_ic"]["mean"] is None
                assert horizon["summary"]["rank_ic"]["icir"] is None
                assert horizon["summary"]["quantile_returns"] == {
                    "q1": None,
                    "q2": None,
                    "q3": None,
                    "q4": None,
                    "q5": None,
                }
                assert horizon["summary"]["top_bottom_return"] is None
                assert horizon["coverage"]["ic_valid_session_count"] == 0
                assert horizon["coverage"]["rank_ic_valid_session_count"] == 0
                assert horizon["coverage"]["quantile_valid_session_count"] == 0
        listed = client.get("/api/research-runs").json()["items"]
        assert len(listed) == 1
        if research_kind == "factor_evaluation":
            assert listed[0]["key_metrics"] == {
                "research_kind": "factor_evaluation",
                "one_session_rank_ic": None,
                "five_session_rank_ic": None,
                "twenty_session_rank_ic": None,
            }
        else:
            observations = result["strategy_daily_observations"]
            assert [row["session"] for row in observations] == list(sessions)
            strategy_metrics = result["strategy_summary"]["metrics"]
            assert strategy_metrics["annualized_volatility"] is None
            assert strategy_metrics["sharpe"] is None
            assert listed[0]["key_metrics"] == {
                "research_kind": "strategy_backtest",
                "annualized_excess_return": None,
                "sharpe": strategy_metrics["sharpe"],
                "maximum_drawdown": strategy_metrics["maximum_drawdown"]["value"],
            }
            public_detail = client.get(f"/api/research-runs/{run_id}").json()
            assert public_detail["status"] == "succeeded"
            assert public_detail["result"]["strategy"]["comparison"] == {
                "status": "unavailable",
                "reason": (
                    "no_entry_open" if session_count == 1 else "benchmark_snapshot_unavailable"
                ),
            }
            assert public_detail["result"]["strategy"]["summary"]["metrics"][
                "annualized_excess_return"
            ] is None
            terminal = result["terminal_strategy_state"]
            assert terminal["session"] == sessions[-1]
            assert terminal["last_daily_observation"]["session"] == sessions[-1]
            assert terminal["research_phase"]["report_session_count"] == session_count
            assert terminal["metric_state"]["session_count"] == session_count
            assert isinstance(terminal["positions"], list)
        assert stored["active_pin_count"] == 0


@pytest.mark.parametrize("incompatibility", ["coverage", "field"])
@pytest.mark.skipif(
    not core_environment_is_configured(),
    reason="the isolated Core PostgreSQL/RustFS runtime is not configured",
)
def test_attempt_is_unchanged_by_an_incompatible_later_head(
    tmp_path: Path,
    incompatibility: str,
) -> None:
    settings = replace(CoreSettings.from_environment(), data_mount=tmp_path)
    drop_product_schemas(settings)
    initialize_core(settings.database_url)
    sessions = ("2026-08-03", "2026-08-04", "2026-08-05")
    head_a = _publish_head(settings, sessions=sessions, price_offset=0)

    with TestClient(create_app(settings)) as client:
        accepted = client.post(
            "/api/research-runs",
            json=_run_command(f"attempt-revalidate-{incompatibility}"),
        )
        run_id = accepted.json()["id"]
        replacement_sessions = sessions[1:] if incompatibility == "coverage" else sessions
        _publish_head(
            settings,
            sessions=replacement_sessions,
            price_offset=2,
            expected_manifest=head_a,
            available_field_id=(
                "market.volume.shares" if incompatibility == "field" else "price.close.adjusted"
            ),
        )

        assert client.app.state.core_runtime.research_runs.process_next() is True
        assert client.app.state.core_runtime.research_runs.process_next() is False

        detail = client.get(f"/api/research-runs/{run_id}").json()
        assert detail["status"] == "succeeded"
        assert detail["start_date"] == sessions[0]
        assert detail["end_date"] == sessions[-1]
        stored = _stored_execution(settings, run_id)
        assert stored["attempt_count"] == 1
        assert stored["attempt_failure_reason"] is None
        assert stored["attempt_data_generation_id"] == head_a
        assert stored["result_manifest_sha256"] is not None
        assert stored["active_pin_count"] == 0
        assert client.delete(f"/api/research-runs/{run_id}").status_code == 204
        assert client.get(f"/api/research-runs/{run_id}").status_code == 404


@pytest.mark.skipif(
    not core_environment_is_configured(),
    reason="the isolated Core PostgreSQL/RustFS runtime is not configured",
)
@pytest.mark.parametrize("failure_stage", ["manifest_record", "final_state"])
def test_publication_failure_is_atomic_and_releases_the_generation_pin(
    tmp_path: Path,
    failure_stage: str,
) -> None:
    settings = replace(CoreSettings.from_environment(), data_mount=tmp_path)
    drop_product_schemas(settings)
    initialize_core(settings.database_url)
    sessions = ("2026-08-03", "2026-08-04", "2026-08-05")
    _publish_head(settings, sessions=sessions, price_offset=0)

    with TestClient(create_app(settings)) as client:
        accepted = client.post(
            "/api/research-runs",
            json=_run_command(f"attempt-publication-failure-{failure_stage}"),
        )
        run_id = accepted.json()["id"]
        runtime = client.app.state.core_runtime
        manifest_count = _publication_manifest_count(settings)
        _install_publication_rejection(settings, failure_stage=failure_stage)
        try:
            assert runtime.research_runs.process_next() is True
        finally:
            _remove_publication_rejection(settings, failure_stage=failure_stage)

        detail = client.get(f"/api/research-runs/{run_id}").json()
        assert detail["status"] == "failed"
        assert "result" not in detail
        stored = _stored_execution(settings, run_id)
        assert stored["attempt_count"] == 1
        assert stored["result_manifest_sha256"] is None
        assert stored["result_provenance"] is None
        assert stored["active_pin_count"] == 0
        assert _publication_manifest_count(settings) == manifest_count


@pytest.mark.skipif(
    not core_environment_is_configured(),
    reason="the isolated Core PostgreSQL/RustFS runtime is not configured",
)
def test_denied_rustfs_write_never_publishes_or_keeps_a_pin(
    tmp_path: Path,
) -> None:
    settings = replace(CoreSettings.from_environment(), data_mount=tmp_path)
    drop_product_schemas(settings)
    initialize_core(settings.database_url)
    sessions = ("2026-08-03", "2026-08-04", "2026-08-05")
    _publish_head(settings, sessions=sessions, price_offset=0)

    with TestClient(create_app(settings)) as client:
        accepted = client.post(
            "/api/research-runs",
            json=_run_command("attempt-denied-rustfs-write"),
        )
        run_id = accepted.json()["id"]
        runtime = client.app.state.core_runtime
        denied_s3 = boto3.client(
            "s3",
            endpoint_url=settings.s3_endpoint_url,
            aws_access_key_id="ticket14-denied",
            aws_secret_access_key="ticket14-denied-secret",
            region_name=settings.s3_region,
            config=Config(connect_timeout=0.2, read_timeout=0.2, retries={"max_attempts": 0}),
        )
        processor = ResearchRunService(
            runtime.database,
            dataset_lifecycle=DatasetLifecycle(runtime.database, settings.data_mount),
            generation_store=MountedGenerationStore(settings.data_mount),
            publication=Publication(
                runtime.database,
                denied_s3,
                bucket=settings.s3_bucket,
            ),
            execution=SupervisedResearchExecutor(settings.data_mount),
        )
        manifest_count = _publication_manifest_count(settings)
        execution_events: list[dict[str, object]] = []

        assert processor.process_next(on_execution_event=execution_events.append) is True
        assert processor.process_next() is False

        detail = client.get(f"/api/research-runs/{run_id}").json()
        assert detail["status"] == "failed"
        assert "result" not in detail
        stored = _stored_execution(settings, run_id)
        assert stored["attempt_status"] == "failed"
        assert stored["attempt_failure_reason"] == "PermanentExecutionFailure"
        assert stored["result_manifest_sha256"] is None
        assert stored["active_pin_count"] == 0
        assert _publication_manifest_count(settings) == manifest_count
        assert [event["event"] for event in execution_events] == [
            "research_attempt_started",
            "research_run_state_changed",
            "research_execution_child_started",
            "research_execution_chunk_received",
            "research_execution_child_exited",
            "research_attempt_failed",
            "research_run_failed",
        ]
        child_exit = next(
            event
            for event in execution_events
            if event["event"] == "research_execution_child_exited"
        )
        assert child_exit["acknowledged"] is False


@pytest.mark.skipif(
    not core_environment_is_configured(),
    reason="the isolated Core PostgreSQL/RustFS runtime is not configured",
)
def test_result_read_failure_stays_sanitized(tmp_path: Path) -> None:
    settings = replace(CoreSettings.from_environment(), data_mount=tmp_path)
    drop_product_schemas(settings)
    initialize_core(settings.database_url)
    sessions = ("2026-08-03", "2026-08-04", "2026-08-05")
    _publish_head(settings, sessions=sessions, price_offset=0)

    with TestClient(create_app(settings)) as client:
        accepted = client.post(
            "/api/research-runs",
            json=_run_command("attempt-result-read-failure"),
        )
        run_id = accepted.json()["id"]
        runtime = client.app.state.core_runtime
        assert runtime.research_runs.process_next() is True

        stored = _stored_execution(settings, run_id)
        digest = _strategy_summary_object_sha256(
            settings,
            str(stored["result_manifest_sha256"]),
        )
        s3 = _s3_client(settings)
        key = f"publication/v1/sha256/{digest[:2]}/{digest}"
        original = s3.get_object(Bucket=settings.s3_bucket, Key=key)
        content = original["Body"].read()
        content_type = str(original["ContentType"])
        metadata = dict(original["Metadata"])
        s3.put_object(
            Bucket=settings.s3_bucket,
            Key=key,
            Body=b"!" * len(content),
            ContentLength=len(content),
            ContentType=content_type,
            Metadata=metadata,
        )
        try:
            response = client.get(f"/api/research-runs/{run_id}")
        finally:
            s3.put_object(
                Bucket=settings.s3_bucket,
                Key=key,
                Body=content,
                ContentLength=len(content),
                ContentType=content_type,
                Metadata=metadata,
            )

        assert response.status_code == 503
        assert response.json() == {"detail": "ResearchRun Result unavailable"}
        assert "checksum" not in response.text.lower()
        assert "bucket" not in response.text.lower()
        assert "object" not in response.text.lower()


@pytest.mark.skipif(
    not core_environment_is_configured(),
    reason="the isolated Core PostgreSQL/RustFS runtime is not configured",
)
def test_admission_rechecks_head_after_catalog_read(tmp_path: Path) -> None:
    settings = replace(CoreSettings.from_environment(), data_mount=tmp_path)
    drop_product_schemas(settings)
    initialize_core(settings.database_url)
    sessions = ("2010-01-04", "2010-04-20", "2010-04-21",
                "2026-08-03", "2026-08-04", "2026-08-05")
    head_a = _publish_composite_head(settings, sessions=sessions, all_market_fields=True)
    with TestClient(create_app(settings)) as client:
        snapshot = client.get("/api/data").json()
        assert snapshot["generation_manifest_sha256"] == head_a
        assert snapshot["catalog"]["generation_manifest_sha256"] == head_a
        assert len(snapshot["catalog"]["fields"]) == 48
        assert "revenue" in {field["identifier"] for field in snapshot["catalog"]["fields"]}

        head_b = _publish_head(
            settings, sessions=sessions, price_offset=2, expected_manifest=head_a,
        )
        rejected = client.post(
            "/api/research-runs", json=_run_command("stale-catalog-finance", formula="revenue"),
        )
        assert rejected.status_code == 422
        assert rejected.json()["issues"][0]["code"] == "FIELD_UNAVAILABLE_IN_CURRENT_DATA"
        runtime = client.app.state.core_runtime
        with runtime.database.transaction() as transaction:
            row = transaction.execute("SELECT count(*) AS n FROM research_runs.runs").fetchone()
            assert row["n"] == 0
        accepted = client.post(
            "/api/research-runs", json=_run_command("new-head-market", formula="close"),
        )
        assert accepted.status_code == 202
        run_id = accepted.json()["id"]
        assert runtime.research_runs.process_next() is True
        assert client.get(f"/api/research-runs/{run_id}").json()["status"] == "succeeded"
        assert _stored_execution(settings, run_id)["attempt_data_generation_id"] == head_b


@pytest.mark.skipif(
    not core_environment_is_configured(),
    reason="the isolated Core PostgreSQL/RustFS runtime is not configured",
)
def test_daily_fields_http_research_and_track_use_their_frozen_generations(tmp_path: Path) -> None:
    settings = replace(CoreSettings.from_environment(), data_mount=tmp_path)
    drop_product_schemas(settings)
    initialize_core(settings.database_url)
    sessions = ("2010-01-04", "2010-04-20", "2010-04-21",
                "2026-08-03", "2026-08-04", "2026-08-05")
    prior = _publish_composite_head(settings, sessions=sessions, all_market_fields=True)
    formula = "rank(close_raw / pe + turnover_rate)"
    with TestClient(create_app(settings)) as client:
        runtime = client.app.state.core_runtime
        before = client.get("/api/data").json()
        assert "pe" not in {field["identifier"] for field in before["catalog"]["fields"]}
        rejected = client.post("/api/research-runs", json=_run_command(
            "daily-not-yet-available", formula=formula,
        ))
        assert rejected.status_code == 422
        assert rejected.json()["issues"][0]["code"] == "FIELD_UNAVAILABLE_IN_CURRENT_DATA"
        expanded = _publish_composite_head(
            settings, sessions=sessions, all_market_fields=True, daily_fields=True,
            expected_manifest=prior, operation_id="daily-fields-first-publication",
        )
        snapshot = client.get("/api/data").json()
        assert snapshot["generation_manifest_sha256"] == expanded
        fields = {field["identifier"] for field in snapshot["catalog"]["fields"]}
        assert len(fields) == 63
        assert {"close_raw", "pe", "turnover_rate", "revenue"} <= fields
        accepted = client.post("/api/research-runs", json=_run_command(
            "daily-mixed-research", formula=formula,
        ))
        assert accepted.status_code == 202, accepted.text
        run_id = accepted.json()["id"]
        assert runtime.research_runs.process_next()
        detail = client.get(f"/api/research-runs/{run_id}").json()
        assert detail["status"] == "succeeded"
        assert _stored_execution(settings, run_id)["attempt_data_generation_id"] == expanded
        started = client.post(f"/api/research-runs/{run_id}/daily-tracks", json={
            "request_id": "daily-mixed-track",
        })
        assert started.status_code == 201, started.text
        track_id = started.json()["id"]
        advanced = _publish_composite_head(
            settings, sessions=(*sessions, "2026-08-06"), all_market_fields=True,
            daily_fields=True, expected_manifest=expanded, operation_id="daily-fields-next-session",
        )
        _refresh_daily_track(client, track_id, "daily-mixed-track-refresh")
        assert runtime.daily_tracks.process_next()
        tracked = client.get(f"/api/daily-tracks/{track_id}").json()
        assert tracked["status"] == "active"
        assert tracked["strategy_session"] == "2026-08-06"
        assert client.get("/api/data").json()["generation_manifest_sha256"] == advanced
        assert _stored_execution(settings, run_id)["attempt_data_generation_id"] == expanded
        old_fields = (
            MountedGenerationStore(settings.data_mount).inspect_root(prior).field_availability
        )
        assert "market.valuation.pe" not in old_fields



def test_statement_stock_formula_completes_through_http_and_real_worker(tmp_path: Path) -> None:
    settings = replace(CoreSettings.from_environment(), data_mount=tmp_path)
    drop_product_schemas(settings)
    initialize_core(settings.database_url)
    sessions = ("2010-01-04", "2010-04-20", "2010-04-21",
                "2026-08-03", "2026-08-04", "2026-08-05")
    generation = _publish_composite_head(settings, sessions=sessions, all_market_fields=True)
    with TestClient(create_app(settings)) as client:
        runtime = client.app.state.core_runtime
        overview = client.get("/api/data").json()
        catalog = {field["identifier"]: field for field in overview["catalog"]["fields"]}
        assert overview["generation_manifest_sha256"] == generation
        assert len(catalog) == 48
        assert catalog["cash_equivalents"]["report_period_selection"] == (
            "latest_visible_quarterly_or_annual"
        )
        assert catalog["monetary_funds"]["unit"] == "CNY"
        accepted = client.post("/api/research-runs", json=_run_command(
            "statement-stock-mixed",
            formula="rank((monetary_funds + cash_equivalents) / assets)",
        ))
        assert accepted.status_code == 202, accepted.text
        run_id = accepted.json()["id"]
        assert runtime.research_runs.process_next()
        detail = client.get(f"/api/research-runs/{run_id}").json()
        assert detail["status"] == "succeeded", detail
        assert _stored_execution(settings, run_id)["attempt_data_generation_id"] == generation


@pytest.mark.parametrize("mismatched", [False, True])
def test_ttm_http_research_uses_windows_without_extra_ui_contract(
    tmp_path: Path, mismatched: bool,
) -> None:
    settings = replace(CoreSettings.from_environment(), data_mount=tmp_path)
    drop_product_schemas(settings)
    initialize_core(settings.database_url)
    sessions = ("2010-01-04", "2010-04-20", "2010-04-21",
                "2026-08-03", "2026-08-04", "2026-08-05")
    generation = _publish_composite_head(
        settings, sessions=sessions, all_market_fields=True, mismatched_ttm=mismatched,
    )
    with TestClient(create_app(settings)) as client:
        runtime = client.app.state.core_runtime
        catalog = client.get("/api/data").json()["catalog"]["fields"]
        ttm = [field for field in catalog
               if field["report_period_selection"] == "latest_visible_ttm"]
        assert len(ttm) == 19
        assert all(field["unit"] == "CNY" for field in ttm)
        accepted = client.post("/api/research-runs", json=_run_command(
            f"ttm-window-{mismatched}",
            formula="rank((revenue_ttm * 2) / (operating_cash_flow_ttm * 2))",
        ))
        assert accepted.status_code == 202, accepted.text
        run_id = accepted.json()["id"]
        assert runtime.research_runs.process_next()
        stored = _stored_execution(settings, run_id)
        assert stored["status"] == "succeeded", stored
        assert stored["attempt_data_generation_id"] == generation
        result = read_result_bundle(runtime.publication.read(PublishedRef(
            manifest_sha256=str(stored["result_manifest_sha256"]), kind="research.result",
            provenance=stored["result_provenance"],
        )), research_kind="strategy_backtest")
        assert bool(result["terminal_strategy_state"]["positions"]) is not mismatched

        batch_response = client.post("/api/research-batches", json={
            "request_id": f"ttm-shared-{mismatched}",
            "batch_kind": "strategy_sweep",
            "start_date": "2026-08-03", "end_date": "2026-08-05",
            "universe": "top300", "neutralization": "none",
            "alpha": {
                "formula": "rank((revenue_ttm * 2) / (operating_cash_flow_ttm * 2))",
                "hypothesis": "TTM windows survive shared calculation",
            },
            "strategies": [
                {"item_key": "daily", "name": "Daily", "holdings_count": 1,
                 "initial_cash_cny": "10000000", "selection_every_sessions": 1},
                {"item_key": "alternate", "name": "Alternate", "holdings_count": 1,
                 "initial_cash_cny": "10000000", "selection_every_sessions": 2},
            ],
        })
        assert batch_response.status_code == 202, batch_response.text
        batch_id = batch_response.json()["id"]
        assert runtime.research_batches.process_next()
        batch = client.get(f"/api/research-batches/{batch_id}").json()
        assert batch["status"] == "succeeded", json.dumps(batch, ensure_ascii=False)
        assert batch["progress"]["shared_alpha_factor_status"] == "succeeded"
        for item in batch["items"]:
            with runtime.database.transaction() as transaction:
                batch_stored = transaction.execute(
                    "SELECT result_manifest_sha256, result_provenance "
                    "FROM research_runs.runs WHERE id = %s",
                    (item["research_run_id"],),
                ).fetchone()
            assert batch_stored is not None
            assert batch_stored["result_provenance"]["data_generation_id"] == generation
            batch_result = read_result_bundle(runtime.publication.read(PublishedRef(
                manifest_sha256=str(batch_stored["result_manifest_sha256"]),
                kind="research.result", provenance=batch_stored["result_provenance"],
            )), research_kind="strategy_backtest")
            assert bool(batch_result["terminal_strategy_state"]["positions"]) is not mismatched
            if item["item_key"] == "daily":
                assert canonical_json_bytes(batch_result) == canonical_json_bytes(result)

        started = client.post(f"/api/research-runs/{run_id}/daily-tracks", json={
            "request_id": f"ttm-track-{mismatched}",
        })
        assert started.status_code == 201, started.text
        track_id = started.json()["id"]
        before = _tracking_checkpoint_history(settings, track_id)
        origin = _stored_tracking_activation(settings, track_id)["origin"]
        advanced = _publish_composite_head(
            settings, sessions=(*sessions, "2026-08-06", "2026-08-07"),
            all_market_fields=True, mismatched_ttm=not mismatched,
            expected_manifest=generation, operation_id=f"ttm-track-new-window-{mismatched}",
        )
        _refresh_daily_track(client, track_id, f"ttm-track-refresh-{mismatched}")
        assert runtime.daily_tracks.process_next()
        tracked = client.get(f"/api/daily-tracks/{track_id}").json()
        assert tracked["status"] == "active"
        assert tracked["strategy_session"] == "2026-08-07"
        state = _stored_tracking_activation(settings, track_id)
        assert state["origin"] == origin
        assert bool(state["terminal_strategy_state"]["positions"]) is mismatched
        assert _tracking_checkpoint_history(settings, track_id)[:len(before)] == before
        assert client.get("/api/data").json()["generation_manifest_sha256"] == advanced
        assert _stored_execution(settings, run_id)["attempt_data_generation_id"] == generation


def _run_command(
    request_id: str,
    *,
    formula: str = "close",
    start_date: str = "2026-08-03",
    end_date: str = "2026-08-05",
    neutralization: str = "none",
    research_kind: str = "strategy_backtest",
    holdings_count: int = 1,
    selection_every_sessions: int = 1,
) -> dict[str, object]:
    command: dict[str, object] = {
        "request_id": request_id,
        "folder_id": "folder_default",
        "name": "Attempt-scoped current data",
        "start_date": start_date,
        "end_date": end_date,
        "formula": formula,
        "universe": "top300",
        "neutralization": neutralization,
        "research_kind": research_kind,
    }
    if research_kind == "strategy_backtest":
        command.update(
            {"volatility_window": 20, "weighting": "equal_weight",
                "initial_cash_cny": "10000000",
                "holdings_count": holdings_count,
                "selection_every_sessions": selection_every_sessions,
            }
        )
    return command


def _canonical(
    sessions: tuple[str, ...],
    *,
    price_offset: int,
    available_field_id: str,
) -> dict[str, object]:
    template = build_minimal_canonical_fixture(price_offset=price_offset)
    instrument_id = str(template["instruments"][0]["instrument_id"])
    price = template["prices"][0]
    state = template["trading_states"][0]
    limit = template["price_limits"][0]
    universe = {"instrument_ids": [instrument_id], "status": "available"}
    return {
        **template,
        "field_catalog": [
            {
                **template["field_catalog"][0],
                "name": (
                    "close" if available_field_id == "price.close.adjusted" else "volume"
                ),
                "field_id": available_field_id,
            }
        ],
        "research_calendar": list(sessions),
        "prices": [{**price, "session": session} for session in sessions],
        "trading_states": [{**state, "session": session} for session in sessions],
        "price_limits": [{**limit, "session": session} for session in sessions],
        "base_pool": [
            {"session": session, "instrument_ids": [instrument_id]} for session in sessions
        ],
        "liquidity_universes": {
            name: [{"session": session, **universe} for session in sessions]
            for name in ("top300", "top1000", "top2000", "top3000")
        },
    }


def _two_instrument_canonical(
    sessions: tuple[str, ...],
    *,
    corrected: bool,
) -> dict[str, object]:
    template = build_minimal_canonical_fixture()
    instrument_ids = ("equity:000001.SZ", "equity:000002.SZ")
    ts_codes = ("000001.SZ", "000002.SZ")
    instruments: list[dict[str, object]] = []
    industries: list[dict[str, object]] = []
    for instrument_id, ts_code in zip(instrument_ids, ts_codes, strict=True):
        instrument = copy.deepcopy(template["instruments"][0])
        instrument.update(instrument_id=instrument_id, ts_code=ts_code)
        instruments.append(instrument)
        industry = copy.deepcopy(template["industry_membership"][0])
        industry.update(
            instrument_id=instrument_id,
            sw2021_l1="801010",
            sw2021_l2="801011",
            sw2021_l3="850111",
        )
        industries.append(industry)

    prices: list[dict[str, object]] = []
    states: list[dict[str, object]] = []
    limits: list[dict[str, object]] = []
    price_template = template["prices"][0]
    for session in sessions:
        closes = ("1", "30") if corrected and session == "2026-08-05" else ("20", "10")
        for instrument_id, close, open_price in zip(
            instrument_ids,
            closes,
            ("20", "10"),
            strict=True,
        ):
            price = copy.deepcopy(price_template)
            high = str(max(int(close), int(open_price)))
            low = str(min(int(close), int(open_price)))
            price.update(
                instrument_id=instrument_id,
                session=session,
                open_raw=open_price,
                open_adj=f"{int(open_price):.8f}",
                close_raw=close,
                close_adj=f"{int(close):.8f}",
                high_raw=high,
                high_adj=f"{int(high):.8f}",
                low_raw=low,
                low_adj=f"{int(low):.8f}",
                pre_close_raw=close,
                change_raw="0",
                pct_change_raw="0",
            )
            prices.append(price)
            states.append(
                {
                    "instrument_id": instrument_id,
                    "session": session,
                    "state": "normal",
                }
            )
            limits.append(
                {
                    "instrument_id": instrument_id,
                    "session": session,
                    "lower": "0.01",
                    "upper": "100",
                }
            )
    universe = {
        name: [
            {
                "session": session,
                "instrument_ids": list(instrument_ids),
                "status": "available",
            }
            for session in sessions
        ]
        for name in ("top300", "top1000", "top2000", "top3000")
    }
    return {
        **template,
        "field_catalog": [
            next(
                row
                for row in field_catalog(sessions[0])
                if row["field_id"] == "price.close.adjusted"
            )
        ],
        "instruments": instruments,
        "industry_membership": industries,
        "research_calendar": list(sessions),
        "prices": prices,
        "trading_states": states,
        "price_limits": limits,
        "base_pool": [
            {"session": session, "instrument_ids": list(instrument_ids)} for session in sessions
        ],
        "liquidity_universes": universe,
    }


def _weekday_sessions_after(start: date, *, count: int) -> tuple[str, ...]:
    sessions: list[str] = []
    cursor = start
    while len(sessions) < count:
        cursor += timedelta(days=1)
        if cursor.weekday() < 5:
            sessions.append(cursor.isoformat())
    return tuple(sessions)


def _weekday_sessions_between(start: date, end: date) -> tuple[str, ...]:
    sessions: list[str] = []
    cursor = start
    while cursor <= end:
        if cursor.weekday() < 5:
            sessions.append(cursor.isoformat())
        cursor += timedelta(days=1)
    return tuple(sessions)


def _write_refresh_replay(
    path: Path,
    canonical: dict[str, object],
    *,
    request_start: str,
) -> None:
    calendar = canonical["research_calendar"]
    instruments = canonical["instruments"]
    prices = canonical["prices"]
    limits = canonical["price_limits"]
    industries = canonical["industry_membership"]
    assert isinstance(calendar, list)
    assert isinstance(instruments, list)
    assert isinstance(prices, list)
    assert isinstance(limits, list)
    assert isinstance(industries, list)
    open_dates = {str(session).replace("-", "") for session in calendar}
    calendar_dates: list[str] = []
    cursor = date.fromisoformat(request_start)
    request_end = date.fromisoformat(str(calendar[-1]))
    while cursor <= request_end:
        calendar_dates.append(cursor.strftime("%Y%m%d"))
        cursor += timedelta(days=1)
    daily = [
        {
            "ts_code": _ts_code(canonical, str(price["instrument_id"])),
            "trade_date": str(price["session"]).replace("-", ""),
            "open": price["open_raw"],
            "high": price["high_raw"],
            "low": price["low_raw"],
            "close": price["close_raw"],
            "pre_close": price["pre_close_raw"],
            "change": price["change_raw"],
            "pct_chg": price["pct_change_raw"],
            "vol": str(Decimal(str(price["volume_shares"])) / Decimal(100)),
            "amount": str(Decimal(str(price["turnover_cny"])) / Decimal(1000)),
        }
        for price in prices
        if isinstance(price, dict)
    ]
    snapshot = {
        "daily_basic": [],
        "benchmark_index_daily": [
            {
                "ts_code": "399300.SZ",
                "trade_date": session.replace("-", ""),
                "open": str(Decimal("3000") + Decimal(index)),
            }
            for index, session in enumerate(calendar, start=1)
        ],
        "calendar_sse": [
            {
                "exchange": "SSE",
                "cal_date": calendar_date,
                "is_open": "1" if calendar_date in open_dates else "0",
            }
            for calendar_date in calendar_dates
        ],
        "calendar_szse": [
            {
                "exchange": "SZSE",
                "cal_date": calendar_date,
                "is_open": "1" if calendar_date in open_dates else "0",
            }
            for calendar_date in calendar_dates
        ],
        "stock_basic": [
            {
                "ts_code": instrument["ts_code"],
                "exchange": "SZSE",
                "market": "主板",
                "list_date": str(instrument["listed_from"]).replace("-", ""),
                "delist_date": str(instrument["listed_to"]).replace("-", ""),
            }
            for instrument in instruments
            if isinstance(instrument, dict)
        ],
        "daily": daily,
        "adjustments": [
            {
                "ts_code": _ts_code(canonical, str(price["instrument_id"])),
                "trade_date": str(price["session"]).replace("-", ""),
                "adj_factor": price["adjustment_factor"],
            }
            for price in prices
            if isinstance(price, dict)
        ],
        "suspensions": [],
        "price_limits": [
            {
                "ts_code": _ts_code(canonical, str(limit["instrument_id"])),
                "trade_date": str(limit["session"]).replace("-", ""),
                "up_limit": limit["upper"],
                "down_limit": limit["lower"],
            }
            for limit in limits
            if isinstance(limit, dict)
        ],
        "industry_classification": [
            {"index_code": "801010", "industry_name": "Agriculture",
             "level": "L1", "src": "SW2021"},
        ],
        "industry_membership": [
            {
                "ts_code": _ts_code(canonical, str(industry["instrument_id"])),
                "in_date": str(industry["active_from"]).replace("-", ""),
                "out_date": str(industry["active_to"]).replace("-", ""),
                "l1_code": "801010",
                "l2_code": "801011",
                "l3_code": "850111",
                "is_new": "Y",
            }
            for industry in industries
            if isinstance(industry, dict)
        ],
    }
    financial_replay = _daily_financial_replay(has_gap=False)
    replay = {
        "format": "thesistrace-tushare-refresh-replay",
        "version": 3,
        "request_start": request_start,
        "request_end": str(calendar[-1]),
        "snapshot": snapshot,
        "financial": financial_replay["financial"],
        "financial_refresh": {
            **financial_replay["financial_refresh"],
            # Both refreshes begin with financial coverage through Aug 5.
            "request_start": "2026-07-30",
            "request_end": str(calendar[-1]),
        },
    }
    path.write_text(
        json.dumps(replay, sort_keys=True, separators=(",", ":")),
        encoding="utf-8",
    )


def _refresh_via_private_operator(
    settings: CoreSettings,
    *,
    replay_root: Path,
    idempotency_key: str,
    canonical: dict[str, object],
    request_start: str,
) -> dict[str, object]:
    calendar = canonical["research_calendar"]
    assert isinstance(calendar, list) and calendar
    replay = replay_root / f"{idempotency_key}.json"
    _write_refresh_replay(replay, canonical, request_start=request_start)
    submitted = _run_data_operator(
        settings,
        [
            "refresh",
            "--idempotency-key",
            idempotency_key,
            "--as-of",
            f"{calendar[-1]}T09:00:00+00:00",
        ],
    )
    assert submitted["status"] == "accepted"
    processed = _run_data_operator(
        settings,
        ["worker", "--once", "--replay", os.fspath(replay)],
    )
    assert processed == {"status": "processed"}
    return _run_data_operator(
        settings,
        ["inspect-refresh", "--idempotency-key", idempotency_key],
    )


def _ts_code(canonical: dict[str, object], instrument_id: str) -> str:
    instruments = canonical["instruments"]
    assert isinstance(instruments, list)
    for instrument in instruments:
        if isinstance(instrument, dict) and instrument["instrument_id"] == instrument_id:
            return str(instrument["ts_code"])
    raise AssertionError(f"unknown fixture instrument: {instrument_id}")


def _publish_canonical_head(
    settings: CoreSettings,
    canonical: dict[str, object],
    *,
    operation_id: str,
    benchmark_snapshot_sha256: str | None = None,
) -> str:
    generation = MountedGenerationStore(settings.data_mount).materialize(
        canonical,
        prepared_at=datetime(2026, 8, 9, 12, tzinfo=UTC),
        source_name="forward-only-test",
        source_lineage={"fixture": operation_id},
    )
    database = PostgresDatabase(settings.database_url)
    database.open()
    try:
        lifecycle = DatasetLifecycle(database, settings.data_mount)
        lifecycle.protect_candidate(
            operation_id=operation_id,
            generation_manifest_sha256=generation.manifest_sha256,
            lease_seconds=60,
        )
        lifecycle.compare_and_swap_head(
            expected_generation_manifest_sha256=None,
            candidate_generation_manifest_sha256=generation.manifest_sha256,
            operation_id=operation_id,
            benchmark_snapshot_sha256=benchmark_snapshot_sha256,
        )
    finally:
        database.close()
    return generation.manifest_sha256


def _publish_composite_head(
    settings: CoreSettings,
    *,
    sessions: tuple[str, ...],
    all_market_fields: bool = False,
    daily_fields: bool = False,
    mismatched_ttm: bool = False,
    financial_through: str | None = None,
    financial_readiness_status: str = "ready",
    industry_through: str | None = None,
    expected_manifest: str | None = None,
    operation_id: str = "composite-e2e",
    benchmark_snapshot_sha256: str | None = None,
) -> str:
    observation_through = financial_through or sessions[-1]
    finished_date = max(observation_through, "2026-08-05")
    store = MountedGenerationStore(settings.data_mount)
    market_canonical = _two_instrument_canonical(sessions, corrected=False)
    if all_market_fields:
        market_canonical["field_catalog"] = [
            row for row in field_catalog(sessions[0]) if row["alpha_authorable"]
        ]
    if daily_fields:
        from thesistrace.data.canonical_mapping import daily_basic_field_catalog
        from thesistrace.data.fields import DAILY_BASIC_FIELDS

        market_canonical["daily_basic_sessions"] = [{"session": session} for session in sessions]
        market_canonical["daily_basic"] = [{
            **dict.fromkeys(field.source_column for field in DAILY_BASIC_FIELDS),
            "session": price["session"], "instrument_id": price["instrument_id"],
            "source_close": "999", "pe": "15", "turnover_rate": "0.025",
        } for price in market_canonical["prices"]]
        market_canonical["field_catalog"].extend(daily_basic_field_catalog(sessions[-1]))
    prepared_at = datetime(2026, 8, 5, 10, tzinfo=UTC)
    if expected_manifest is None:
        market = store.materialize(
            market_canonical,
            prepared_at=prepared_at,
            source_name="composite-alpha-test",
            source_lineage={"fixture": "composite-alpha"},
        )
    else:
        predecessor = store.validate_generation(expected_manifest)
        market = store.materialize_refresh(
            predecessor_manifest_sha256=expected_manifest,
            replacement_canonical=market_canonical,
            replace_from_session=predecessor.research_sessions[-1],
            prepared_at=prepared_at,
            source_name="composite-alpha-test",
            source_lineage={"fixture": "composite-alpha"},
        )
    if industry_through is not None:
        canonical = _two_instrument_canonical(sessions, corrected=False)
        industry = store.materialize_industry_candidate(
            market.manifest_sha256,
            list(canonical["industry_membership"]),
            observation_through_session=industry_through,
        )
        market = store.compose_industry_candidate(
            market.manifest_sha256,
            industry.manifest_sha256,
            prepared_at=datetime(2026, 8, 5, 10, 30, tzinfo=UTC),
            publication_coordinate="d" * 64,
        )
    endpoint_fields = {
        "income": (
            "ts_code",
            "ann_date",
            "f_ann_date",
            "end_date",
            "report_type",
            "comp_type",
            "end_type",
            "total_revenue",
            "n_income_attr_p",
            "revenue",
            "n_income",
            "oper_cost",
            "rd_exp",
            "invest_income",
            "fv_value_chg_gain",
            "non_oper_income",
            "non_oper_exp",
            "update_flag",
        ),
        "balancesheet": (
            "ts_code",
            "ann_date",
            "f_ann_date",
            "end_date",
            "report_type",
            "comp_type",
            "end_type",
            "total_assets",
            "total_liab",
            "total_hldr_eqy_exc_min_int",
            "money_cap", "accounts_receiv", "notes_receiv", "oth_receiv", "prepayment",
            "inventories", "acct_payable", "contract_assets", "contract_liab", "goodwill",
            "st_borr", "lt_borr", "bond_payable", "non_cur_liab_due_1y", "oth_eqt_tools",
            "update_flag",
        ),
        "cashflow": (
            "ts_code",
            "ann_date",
            "f_ann_date",
            "end_date",
            "report_type",
            "comp_type",
            "end_type",
            "n_cashflow_act",
            "c_cash_equ_end_period",
            "c_pay_acq_const_fiolta",
            "c_fr_sale_sg",
            "c_paid_goods_s",
            "n_recp_disp_fiolta",
            "n_disp_subs_oth_biz",
            "c_paid_invest",
            "c_recp_borrow",
            "c_prepay_amt_borr",
            "update_flag",
        ),
    }
    values = {
        "income": (("100", "10", *("10",) * 8),
                   ("200", "20", *("20",) * 8)),
        "balancesheet": (
            ("1000", "400", "600", "200", *("10",) * 14),
            ("2000", "800", "1200", "100", *("20",) * 14),
        ),
        "cashflow": (("30", "50", *("5",) * 8),
                     ("60", "75", *("10",) * 8)),
    }
    raw = RawFinancialBatchStore(settings.data_mount)
    checkpoints: list[FinancialShardCheckpoint] = []
    for endpoint in ("income", "balancesheet", "cashflow"):
        fields = endpoint_fields[endpoint]
        for index, (instrument_id, ts_code) in enumerate(
            (("equity:000001.SZ", "000001.SZ"), ("equity:000002.SZ", "000002.SZ"))
        ):
            item = [
                ts_code,
                "20100420",
                "",
                "20091231",
                "1",
                "1",
                "4",
                *values[endpoint][index],
                "0",
            ]
            items = [item]
            if mismatched_ttm and endpoint == "income":
                for period, amount in (("20090331", "50"), ("20100331", "60")):
                    quarter = list(item)
                    quarter[3], quarter[6], quarter[7] = period, "1", amount
                    items.append(quarter)
            payload_sha256 = hashlib.sha256(
                canonical_json_bytes({"fields": list(fields), "items": items})
            ).hexdigest()
            payload = {
                "format": "thesistrace-raw-financial-batch",
                "version": 1,
                "source_contract_version": "tushare-financial-ordinary-v2",
                "endpoint": endpoint,
                "parameters": {"ts_code": ts_code},
                "returned_fields": list(fields),
                "items": items,
                "row_count": len(items),
                "source_date_extent": ["20100420", "20100420"],
                "payload_sha256": payload_sha256,
            }
            checkpoints.append(
                FinancialShardCheckpoint(
                    ordinal=len(checkpoints),
                    endpoint=endpoint,
                    instrument_id=instrument_id,
                    ts_code=ts_code,
                    shard="complete-history",
                    status="completed",
                    batch_sha256=raw.store(canonical_json_bytes(payload)),
                    collected_at="2026-08-05T09:00:00+00:00",
                    first_observed_at="2026-08-05T09:00:00+00:00",
                )
            )
    contract = FinancialCollectionContract(
        capability_sha256="e" * 64,
        endpoint_fields=tuple(endpoint_fields.items()),
        suspected_truncation_row_counts=(
            ("income", None),
            ("balancesheet", None),
            ("cashflow", None),
        ),
        shards=(FinancialDateShard("complete-history"),),
    )
    collection = CompletedFinancialCollection(
        idempotency_key=operation_id,
        generation_manifest_sha256=market.manifest_sha256,
        contract=contract,
        finished_at=f"{finished_date}T10:00:00+00:00",
        target_count=len(checkpoints),
        shards=tuple(checkpoints),
    )
    candidates = FinancialCandidateStore(settings.data_mount)
    if financial_readiness_status == "ready":
        financial = candidates.materialize(
            collection,
            observation_through_session=observation_through,
        )
    else:
        assert financial_readiness_status in {"ready_with_pending", "ready_with_gaps"}
        assert expected_manifest is not None
        prior_generation = store.validate_generation(expected_manifest)
        prior_financial_manifest = prior_generation.financial_candidate_manifest_sha256
        assert prior_financial_manifest is not None
        prior_financial = candidates.reopen(prior_financial_manifest)
        pending_count = 1 if financial_readiness_status == "ready_with_pending" else 0
        gap_count = 1 if financial_readiness_status == "ready_with_gaps" else 0
        financial = candidates.rebuild_daily(
            collection,
            prior_candidate_manifest_sha256=prior_financial_manifest,
            discovery=FinancialDiscoveryPublication(
                baseline_session=(
                    prior_financial.discovery_baseline_session
                    or prior_financial.observation_through_session
                ),
                attempted_through_session=observation_through,
                complete_through_session=(
                    observation_through
                    if financial_readiness_status == "ready_with_pending"
                    else prior_financial.observation_through_session
                ),
                source_lineage_sha256="f" * 64,
                readiness_status=financial_readiness_status,
                pending_instrument_count=pending_count,
                discovery_gap_count=gap_count,
                earliest_unresolved_date=observation_through,
            ),
        )
    composite = store.compose_financial_candidate(
        market.manifest_sha256,
        financial.manifest_sha256,
        prepared_at=datetime.fromisoformat(f"{finished_date}T11:00:00+00:00"),
    )
    database = PostgresDatabase(settings.database_url)
    database.open()
    try:
        lifecycle = DatasetLifecycle(database, settings.data_mount)
        lifecycle.protect_candidate(
            operation_id=operation_id,
            generation_manifest_sha256=composite.manifest_sha256,
            lease_seconds=60,
        )
        lifecycle.compare_and_swap_head(
            expected_generation_manifest_sha256=expected_manifest,
            candidate_generation_manifest_sha256=composite.manifest_sha256,
            operation_id=operation_id,
            benchmark_snapshot_sha256=benchmark_snapshot_sha256,
        )
    finally:
        database.close()
    return composite.manifest_sha256


def _refresh_daily_track(
    client: TestClient,
    track_id: str,
    request_id: str,
) -> dict[str, object]:
    response = client.post(
        f"/api/daily-tracks/{track_id}/refresh",
        json={"request_id": request_id},
    )
    assert response.status_code == 202, response.text
    outcome = response.json()
    assert outcome["id"] == track_id
    assert outcome["status"] == "active"
    return outcome


def _publish_head(
    settings: CoreSettings,
    *,
    sessions: tuple[str, ...],
    price_offset: int,
    expected_manifest: str | None = None,
    available_field_id: str = "price.close.adjusted",
    include_industry: bool = True,
    benchmark_snapshot_sha256: str | None = None,
) -> str:
    canonical = _canonical(
        sessions,
        price_offset=price_offset,
        available_field_id=available_field_id,
    )
    if not include_industry:
        canonical.pop("industry_membership")
    generation = MountedGenerationStore(settings.data_mount).materialize(
        canonical,
        prepared_at=datetime(2026, 8, 9, price_offset, tzinfo=UTC),
        source_name="attempt-execution-test",
        source_lineage={"price_offset": price_offset},
    )
    database = PostgresDatabase(settings.database_url)
    database.open()
    try:
        lifecycle = DatasetLifecycle(database, settings.data_mount)
        operation_id = f"attempt-execution-{price_offset}-{len(sessions)}"
        lifecycle.protect_candidate(
            operation_id=operation_id,
            generation_manifest_sha256=generation.manifest_sha256,
            lease_seconds=60,
        )
        lifecycle.compare_and_swap_head(
            expected_generation_manifest_sha256=expected_manifest,
            candidate_generation_manifest_sha256=generation.manifest_sha256,
            operation_id=operation_id,
            benchmark_snapshot_sha256=benchmark_snapshot_sha256,
        )
    finally:
        database.close()
    return generation.manifest_sha256


def _kernel_input(
    canonical: dict[str, object],
    *,
    sessions: tuple[str, ...],
) -> RunInput:
    return RunInput(
        research_data=_research_data(canonical),
        alpha_expression={"kind": "field", "field_id": "price.close.adjusted"},
        field_bindings={"price.close.adjusted": "close"},
        effective_lookback=0,
        universe="top300",
        neutralization="none",
        research_kind="strategy_backtest",
        strategy=StrategyRunInput(
            holdings_count=1,
            selection_interval=1,
            initial_cash_cny="10000000",
            commission_rate_all_in="0.0003",
            commission_min_cny="5",
            stamp_duty_sell_rate="0.0005",
            transfer_fee_rate="0.00001", slippage_bps="0",
        ),
        research_start_session=sessions[0],
        research_end_session=sessions[-1],
    )


def _reference_result(
    settings: CoreSettings,
    generation_id: str,
    database: PostgresDatabase,
    run_id: str,
) -> dict[str, object]:
    with database.transaction() as transaction:
        row = transaction.execute(
            "SELECT immutable_input FROM research_runs.runs WHERE id = %s",
            (run_id,),
        ).fetchone()
    immutable = ImmutableRunInput.model_validate(row["immutable_input"])
    admission = MountedGenerationStore(settings.data_mount).open_admission(generation_id)
    calendar = list(admission.research_calendar)
    selected = [
        session
        for session in calendar
        if immutable.requested_start_date.isoformat()
        <= session
        <= immutable.requested_end_date.isoformat()
    ]
    start_index = calendar.index(selected[0])
    calculation_sessions = calendar[
        start_index - immutable.expression_admission.effective_lookback
        : calendar.index(selected[-1]) + 1
    ]
    research_data = (
        MountedGenerationStore(settings.data_mount)
        .read_composite_slice(
            generation_id,
            sessions=calculation_sessions,
            universe_name=immutable.universe,
            neutralization=immutable.neutralization,
            field_bindings=immutable.field_bindings,
        )
        .research_data
    )
    strategy = immutable.strategy
    costs = immutable.costs
    return build_result_payload(
        run(
            RunInput(
                research_data=research_data,
                alpha_expression=immutable.alpha_expression,
                field_bindings=immutable.field_bindings,
                effective_lookback=immutable.expression_admission.effective_lookback,
                universe=immutable.universe,
                neutralization=immutable.neutralization,
                research_kind=immutable.research_kind,
                strategy=None if strategy is None else StrategyRunInput(
                    holdings_count=int(strategy["holdings_count"]),
                    selection_interval=int(strategy["selection_every_sessions"]),
                    initial_cash_cny=str(strategy["initial_cash_cny"]),
                    commission_rate_all_in=str(costs["commission_rate_all_in"]),
                    commission_min_cny=str(costs["commission_min_cny"]),
                    stamp_duty_sell_rate=str(costs["stamp_duty_sell_rate"]),
                    transfer_fee_rate=str(costs["transfer_fee_rate"]),
                    slippage_bps=str(costs["slippage_bps"]),
                ),
                research_start_session=selected[0],
                research_end_session=selected[-1],
            )
        ),
        research_kind=immutable.research_kind,

    )


def _research_data(canonical: dict[str, object]):
    return align_canonical_market_data(
        canonical,
        field_bindings={"price.close.adjusted": "close"},
        universe="top300",
        neutralization="none",
    )


def _install_observability_result_failure(settings: CoreSettings) -> None:
    database = PostgresDatabase(settings.database_url)
    database.open()
    try:
        with database.transaction() as transaction:
            transaction.execute(
                """
                CREATE FUNCTION publication.reject_observability_result_transiently()
                RETURNS trigger
                LANGUAGE plpgsql AS $$
                BEGIN
                    RAISE EXCEPTION 'injected transient Result publication failure'
                        USING ERRCODE = '08006';
                END
                $$;
                CREATE TRIGGER reject_observability_result_transiently
                BEFORE INSERT ON publication.manifests
                FOR EACH ROW
                WHEN (NEW.kind = 'research.result')
                EXECUTE FUNCTION publication.reject_observability_result_transiently();
                """
            )
    finally:
        database.close()


def _remove_observability_result_failure(settings: CoreSettings) -> None:
    database = PostgresDatabase(settings.database_url)
    database.open()
    try:
        with database.transaction() as transaction:
            transaction.execute(
                """
                DROP TRIGGER reject_observability_result_transiently
                    ON publication.manifests;
                DROP FUNCTION publication.reject_observability_result_transiently();
                """
            )
    finally:
        database.close()


def _stored_execution(settings: CoreSettings, run_id: str) -> dict[str, object]:
    database = PostgresDatabase(settings.database_url)
    database.open()
    try:
        with database.transaction() as transaction:
            row = transaction.execute(
                """
                SELECT run.status, run.result_manifest_sha256, run.result_provenance,
                       attempt.status AS attempt_status,
                       attempt.data_generation_id AS attempt_data_generation_id,
                       attempt.data_through_session AS attempt_data_through_session,
                       attempt.failure_reason AS attempt_failure_reason,
                       (SELECT count(*)
                        FROM research_runs.attempts
                        WHERE run_id = run.id) AS attempt_count,
                       (SELECT count(*)
                        FROM data.generation_pins
                        WHERE status = 'active') AS active_pin_count
                FROM research_runs.runs AS run
                JOIN research_runs.attempts AS attempt ON attempt.run_id = run.id
                WHERE run.id = %s
                """,
                (run_id,),
            ).fetchone()
        assert row is not None
        return row
    finally:
        database.close()


def _stored_daily_track_researcher_id(
    database: PostgresDatabase,
    track_id: str,
) -> UUID:
    with database.transaction() as transaction:
        row = transaction.execute(
            """
            SELECT researcher_id
            FROM daily_tracks.tracks
            WHERE id = %s
            """,
            (track_id,),
        ).fetchone()
    assert row is not None
    researcher_id = row["researcher_id"]
    assert isinstance(researcher_id, UUID)
    return researcher_id


def _replace_research_numeric_contract(
    settings: CoreSettings,
    run_id: str,
    contract_id: str,
) -> None:
    database = PostgresDatabase(settings.database_url)
    database.open()
    try:
        with database.transaction() as transaction:
            updated = transaction.execute(
                """
                UPDATE research_runs.runs
                SET immutable_input = jsonb_set(
                    immutable_input,
                    '{numeric_execution_contract}',
                    to_jsonb(%s::text)
                )
                WHERE id = %s
                """,
                (contract_id, run_id),
            )
            assert updated.rowcount == 1
    finally:
        database.close()


def _replace_tracking_numeric_contract(
    settings: CoreSettings,
    track_id: str,
    contract_id: str,
) -> None:
    database = PostgresDatabase(settings.database_url)
    database.open()
    try:
        with database.transaction() as transaction:
            updated = transaction.execute(
                """
                UPDATE daily_tracks.tracks
                SET origin = jsonb_set(
                    origin,
                    '{calculation_contracts,numeric_execution_contract}',
                    to_jsonb(%s::text)
                )
                WHERE id = %s
                """,
                (contract_id, track_id),
            )
            assert updated.rowcount == 1
    finally:
        database.close()


def _stored_tracking_activation(
    settings: CoreSettings,
    track_id: str,
) -> dict[str, object]:
    database = PostgresDatabase(settings.database_url)
    database.open()
    try:
        with database.transaction() as transaction:
            row = transaction.execute(
                """
                SELECT track.status AS track_status,
                       state.origin_session,
                       track.origin,
                       state.current_checkpoint_manifest_sha256,
                       checkpoint.boundary_session AS current_checkpoint_session,
                       checkpoint.provenance AS current_checkpoint_provenance,
                       checkpoint.terminal_strategy_state,
                       (SELECT count(*)
                        FROM daily_tracks.session_checkpoints
                        WHERE track_id = state.track_id) AS checkpoint_count,
                       (SELECT count(*)
                        FROM daily_tracks.session_progressions
                        WHERE track_id = state.track_id) AS progression_count,
                       (SELECT count(*)
                        FROM daily_tracks.session_progression_attempts
                        WHERE track_id = state.track_id) AS attempt_count,
                       (SELECT count(*)
                        FROM daily_tracks.session_progressions
                        WHERE track_id = state.track_id
                          AND status = 'cancelled') AS cancelled_progression_count,
                       (SELECT count(*)
                        FROM daily_tracks.session_progressions
                        WHERE track_id = state.track_id
                          AND status = 'blocked') AS blocked_progression_count,
                       (SELECT count(*)
                        FROM daily_tracks.session_progressions
                        WHERE track_id = state.track_id
                          AND status = 'succeeded') AS succeeded_progression_count,
                       (SELECT count(*)
                        FROM daily_tracks.session_progression_attempts
                        WHERE track_id = state.track_id
                          AND status = 'cancelled') AS cancelled_attempt_count,
                       (SELECT count(*)
                        FROM daily_tracks.session_progression_attempts
                        WHERE track_id = state.track_id
                          AND status = 'failed') AS failed_attempt_count,
                       (SELECT count(*)
                        FROM data.generation_pins
                        WHERE status = 'active') AS active_pin_count,
                       (SELECT failure_reason
                        FROM daily_tracks.session_progression_attempts
                        WHERE track_id = state.track_id
                        ORDER BY started_at DESC, id DESC
                        LIMIT 1) AS latest_attempt_failure_reason
                FROM daily_tracks.session_tracking_states AS state
                JOIN daily_tracks.tracks AS track ON track.id = state.track_id
                JOIN daily_tracks.session_checkpoints AS checkpoint
                  ON checkpoint.track_id = state.track_id
                 AND checkpoint.manifest_sha256 =
                        state.current_checkpoint_manifest_sha256
                WHERE state.track_id = %s
                """,
                (track_id,),
            ).fetchone()
        assert row is not None
        return row
    finally:
        database.close()


def _tracking_retry_state(
    settings: CoreSettings,
    track_id: str,
) -> dict[str, object]:
    database = PostgresDatabase(settings.database_url)
    database.open()
    try:
        with database.transaction() as transaction:
            progression = transaction.execute(
                """
                SELECT track.status AS track_status,
                       progression.status AS progression_status,
                       progression.current_cycle_ordinal AS cycle_ordinal,
                       progression.target_sessions,
                       progression.next_attempt_eligible_at,
                       latest.finished_at,
                       EXTRACT(
                           EPOCH FROM progression.next_attempt_eligible_at
                                      - latest.finished_at
                       ) AS retry_delay_seconds
                FROM daily_tracks.session_progressions AS progression
                JOIN daily_tracks.tracks AS track ON track.id = progression.track_id
                LEFT JOIN LATERAL (
                    SELECT finished_at
                    FROM daily_tracks.session_progression_attempts
                    WHERE progression_id = progression.id
                    ORDER BY ordinal DESC
                    LIMIT 1
                ) AS latest ON true
                WHERE progression.track_id = %s
                ORDER BY progression.created_at DESC, progression.id DESC
                LIMIT 1
                """,
                (track_id,),
            ).fetchone()
            attempts = transaction.execute(
                """
                SELECT cycle_ordinal, cycle_attempt_ordinal, failure_reason,
                       data_generation_id
                FROM daily_tracks.session_progression_attempts
                WHERE track_id = %s
                ORDER BY ordinal
                """,
                (track_id,),
            ).fetchall()
        assert progression is not None
        return {
            **progression,
            "attempt_cycles": [int(row["cycle_ordinal"]) for row in attempts],
            "attempt_ordinals": [int(row["cycle_attempt_ordinal"]) for row in attempts],
            "attempt_failures": [row["failure_reason"] for row in attempts],
            "attempt_generations": [row["data_generation_id"] for row in attempts],
            "retry_delay_seconds": (
                None
                if progression["retry_delay_seconds"] is None
                else float(progression["retry_delay_seconds"])
            ),
        }
    finally:
        database.close()


def _make_tracking_retry_eligible(settings: CoreSettings, track_id: str) -> None:
    database = PostgresDatabase(settings.database_url)
    database.open()
    try:
        with database.transaction() as transaction:
            updated = transaction.execute(
                """
                UPDATE daily_tracks.session_progressions
                SET next_attempt_eligible_at = now()
                WHERE track_id = %s AND status = 'running'
                  AND queue_position IS NULL
                """,
                (track_id,),
            )
            assert updated.rowcount == 1
    finally:
        database.close()


def _tracking_checkpoint_history(
    settings: CoreSettings,
    track_id: str,
) -> list[dict[str, object]]:
    database = PostgresDatabase(settings.database_url)
    database.open()
    try:
        with database.transaction() as transaction:
            rows = transaction.execute(
                """
                SELECT boundary_session::text AS boundary_session,
                       manifest_sha256, provenance, terminal_strategy_state
                FROM daily_tracks.session_checkpoints
                WHERE track_id = %s
                ORDER BY boundary_session, manifest_sha256
                """,
                (track_id,),
            ).fetchall()
        return rows
    finally:
        database.close()


def _latest_tracking_progression_provenance(
    settings: CoreSettings,
    track_id: str,
) -> dict[str, object]:
    database = PostgresDatabase(settings.database_url)
    database.open()
    try:
        with database.transaction() as transaction:
            row = transaction.execute(
                """
                SELECT provenance
                FROM daily_tracks.session_progressions
                WHERE track_id = %s
                ORDER BY created_at DESC, id DESC
                LIMIT 1
                """,
                (track_id,),
            ).fetchone()
        assert row is not None
        return dict(row["provenance"])
    finally:
        database.close()


def _position_ids(value: object) -> set[str]:
    assert isinstance(value, dict)
    positions = value.get("positions")
    assert isinstance(positions, list)
    return {str(position["instrument_id"]) for position in positions if isinstance(position, dict)}


def _expire_current_tracking_attempt(settings: CoreSettings, track_id: str) -> None:
    database = PostgresDatabase(settings.database_url)
    database.open()
    try:
        with database.transaction() as transaction:
            expired = transaction.execute(
                """
                UPDATE daily_tracks.session_progression_attempts
                SET lease_expires_at = now() - interval '1 second'
                WHERE track_id = %s AND status IN ('running', 'stopping')
                """,
                (track_id,),
            )
        assert expired.rowcount == 1
    finally:
        database.close()


def _process_state(process_id: int) -> str:
    completed = subprocess.run(
        ["/bin/ps", "-o", "stat=", "-p", str(process_id)],
        check=False,
        capture_output=True,
        text=True,
    )
    return completed.stdout.strip()


def _live_tracking_attempt_timing(
    settings: CoreSettings,
    track_id: str,
) -> dict[str, datetime]:
    database = PostgresDatabase(settings.database_url)
    database.open()
    try:
        with database.transaction() as transaction:
            row = transaction.execute(
                """
                SELECT heartbeat_at, lease_expires_at
                FROM daily_tracks.session_progression_attempts
                WHERE track_id = %s AND status = 'running'
                """,
                (track_id,),
            ).fetchone()
        assert row is not None
        heartbeat_at = row["heartbeat_at"]
        lease_expires_at = row["lease_expires_at"]
        assert isinstance(heartbeat_at, datetime)
        assert isinstance(lease_expires_at, datetime)
        return {
            "heartbeat_at": heartbeat_at,
            "lease_expires_at": lease_expires_at,
        }
    finally:
        database.close()


def _wait_for_tracking_lease_renewal(
    settings: CoreSettings,
    track_id: str,
    *,
    after_heartbeat: datetime,
) -> dict[str, datetime]:
    deadline = monotonic() + 5
    poll_interval = Event()
    latest: dict[str, datetime] | None = None
    while monotonic() < deadline:
        latest = _live_tracking_attempt_timing(settings, track_id)
        if latest["heartbeat_at"] > after_heartbeat:
            return latest
        poll_interval.wait(timeout=0.02)
    raise AssertionError(f"DailyTrack lease was not renewed; latest attempt timing was {latest!r}")


def _checkpoint_payload(
    publication: Publication,
    stored: dict[str, object],
) -> dict[str, object]:
    bundle = publication.read(
        PublishedRef(
            manifest_sha256=str(stored["current_checkpoint_manifest_sha256"]),
            kind="daily-track.checkpoint",
            provenance=dict(stored["current_checkpoint_provenance"]),
        )
    )
    payload = bundle.payloads["checkpoint"]
    value = decode_compressed_json(payload)
    assert isinstance(value, dict)
    return value


def _publication_manifest_count(settings: CoreSettings) -> int:
    database = PostgresDatabase(settings.database_url)
    database.open()
    try:
        with database.transaction() as transaction:
            row = transaction.execute(
                "SELECT count(*) AS count FROM publication.manifests"
            ).fetchone()
        assert row is not None
        return int(row["count"])
    finally:
        database.close()


def _strategy_summary_object_sha256(settings: CoreSettings, manifest_sha256: str) -> str:
    database = PostgresDatabase(settings.database_url)
    database.open()
    try:
        with database.transaction() as transaction:
            row = transaction.execute(
                """
                SELECT object_sha256
                FROM publication.manifest_objects
                WHERE manifest_sha256 = %s AND logical_name = 'strategy_summary'
                """,
                (manifest_sha256,),
            ).fetchone()
        assert row is not None
        return str(row["object_sha256"])
    finally:
        database.close()


def _remove_manifest_object_reference(
    settings: CoreSettings,
    manifest_sha256: str,
) -> None:
    database = PostgresDatabase(settings.database_url)
    database.open()
    try:
        with database.transaction() as transaction:
            removed = transaction.execute(
                """
                DELETE FROM publication.manifest_objects
                WHERE manifest_sha256 = %s
                """,
                (manifest_sha256,),
            )
        assert removed.rowcount > 0
    finally:
        database.close()


def _install_publication_rejection(
    settings: CoreSettings,
    *,
    failure_stage: str,
) -> None:
    database = PostgresDatabase(settings.database_url)
    database.open()
    try:
        with database.transaction() as transaction:
            if failure_stage == "manifest_record":
                transaction.execute(
                    """
                    CREATE FUNCTION publication.reject_manifest_record() RETURNS trigger
                    LANGUAGE plpgsql AS $$
                    BEGIN
                        RAISE EXCEPTION 'injected Result manifest-record failure';
                    END
                    $$;
                    CREATE TRIGGER reject_manifest_record
                    BEFORE INSERT ON publication.manifests
                    FOR EACH ROW
                    EXECUTE FUNCTION publication.reject_manifest_record();
                    """
                )
            elif failure_stage == "final_state":
                transaction.execute(
                    """
                    CREATE FUNCTION research_runs.reject_result_success() RETURNS trigger
                    LANGUAGE plpgsql AS $$
                    BEGIN
                        RAISE EXCEPTION 'injected ResearchRun final-state failure';
                    END
                    $$;
                    CREATE TRIGGER reject_result_success
                    BEFORE UPDATE OF status ON research_runs.runs
                    FOR EACH ROW
                    WHEN (NEW.status = 'succeeded')
                    EXECUTE FUNCTION research_runs.reject_result_success();
                    """
                )
            else:
                raise AssertionError(f"unsupported failure stage: {failure_stage}")
    finally:
        database.close()


def _remove_publication_rejection(
    settings: CoreSettings,
    *,
    failure_stage: str,
) -> None:
    database = PostgresDatabase(settings.database_url)
    database.open()
    try:
        with database.transaction() as transaction:
            if failure_stage == "manifest_record":
                transaction.execute(
                    """
                    DROP TRIGGER reject_manifest_record ON publication.manifests;
                    DROP FUNCTION publication.reject_manifest_record();
                    """
                )
            elif failure_stage == "final_state":
                transaction.execute(
                    """
                    DROP TRIGGER reject_result_success ON research_runs.runs;
                    DROP FUNCTION research_runs.reject_result_success();
                    """
                )
            else:
                raise AssertionError(f"unsupported failure stage: {failure_stage}")
    finally:
        database.close()


def _run_worker_once(
    settings: CoreSettings,
    role: str = "research",
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [
            sys.executable,
            "-m",
            "thesistrace.entrypoints.worker",
            "--role",
            role,
            "--once",
        ],
        check=False,
        capture_output=True,
        text=True,
        timeout=60,
        cwd=ROOT,
        env=_worker_environment(settings),
    )


def _worker_environment(settings: CoreSettings) -> dict[str, str]:
    environment = {
        **os.environ,
        "THESISTRACE_DATABASE_URL": settings.database_url,
        "THESISTRACE_S3_ENDPOINT_URL": settings.s3_endpoint_url,
        "THESISTRACE_S3_ACCESS_KEY_ID": settings.s3_access_key_id,
        "THESISTRACE_S3_SECRET_ACCESS_KEY": settings.s3_secret_access_key,
        "THESISTRACE_S3_BUCKET": settings.s3_bucket,
        "THESISTRACE_S3_REGION": settings.s3_region,
        "THESISTRACE_DATA_MOUNT": str(settings.data_mount),
        "THESISTRACE_INTERNAL_API_ORIGIN": internal_api_origin(settings),
        "THESISTRACE_BATCH_ATTEMPT_CONTROL_DIRECTORY": str(
            settings.batch_attempt_control_directory
        ),
    }
    environment.pop("THESISTRACE_AUTH_INTERNAL_ORIGIN", None)
    environment.pop("THESISTRACE_PUBLIC_ORIGIN", None)
    return environment


def _run_worker_replicas(
    settings: CoreSettings,
    role: str,
    count: int,
) -> list[subprocess.CompletedProcess[str]]:
    with ThreadPoolExecutor(max_workers=count) as executor:
        futures = [executor.submit(_run_worker_once, settings, role) for _ in range(count)]
        return [future.result() for future in futures]


def _start_claim_barrier_worker(
    settings: CoreSettings,
    role: str,
    barrier_event: str | None = None,
) -> subprocess.Popen[str]:
    selected_barrier = barrier_event or (
        "research_run_claimed" if role == "research" else "tracking_advance_claimed"
    )
    return subprocess.Popen(
        [
            sys.executable,
            "apps/core/tests/acceptance/process_worker_with_claim_barrier.py",
            role,
            selected_barrier,
        ],
        cwd=ROOT,
        env=_worker_environment(settings),
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )


def _wait_for_barrier_claim(process: subprocess.Popen[str]) -> dict[str, object]:
    assert process.stdout is not None
    selector = selectors.DefaultSelector()
    selector.register(process.stdout, selectors.EVENT_READ)
    try:
        assert selector.select(timeout=30), "Worker did not reach its claim barrier"
        line = process.stdout.readline()
    finally:
        selector.close()
    assert line, f"Worker exited before claim: {process.stderr.read() if process.stderr else ''}"
    event = json.loads(line)
    assert event["event"] in {"research_run_claimed", "tracking_advance_claimed"}
    return event


def _wait_for_worker_event(
    process: subprocess.Popen[str],
    event_name: str,
) -> dict[str, object]:
    assert process.stdout is not None
    selector = selectors.DefaultSelector()
    selector.register(process.stdout, selectors.EVENT_READ)
    try:
        deadline = monotonic() + 30
        while monotonic() < deadline:
            # TextIO.readline can buffer the next event while the descriptor is
            # no longer readable. Read only this line when combining with select.
            line = bytearray()
            while not line.endswith(b"\n"):
                assert selector.select(timeout=max(0.01, deadline - monotonic())), (
                    f"Worker did not emit {event_name}"
                )
                character = os.read(process.stdout.fileno(), 1)
                if not character:
                    break
                line.extend(character)
            assert line, (
                f"Worker exited before {event_name}: "
                f"{process.stderr.read() if process.stderr else ''}"
            )
            event = json.loads(line)
            if event.get("event") == event_name:
                return event
    finally:
        selector.close()
    raise AssertionError(f"Worker did not emit {event_name}")


def _release_claim_barrier_worker(process: subprocess.Popen[str]) -> None:
    assert process.stdin is not None
    process.stdin.write("release\n")
    process.stdin.flush()
    try:
        stdout, stderr = process.communicate(timeout=30)
    except subprocess.TimeoutExpired:
        process.kill()
        stdout, stderr = process.communicate(timeout=10)
        pytest.fail(f"Claim barrier Worker did not exit after release:\n{stdout}\n{stderr}")
    assert process.returncode == 0, stdout + stderr


def _worker_events(
    completed: subprocess.CompletedProcess[str],
) -> list[dict[str, object]]:
    return [json.loads(line) for line in completed.stderr.splitlines() if line.startswith("{")]


def _claim_kill_and_expire_research_worker(
    settings: CoreSettings,
    run_id: str,
) -> str:
    owner = _start_claim_barrier_worker(settings, "research")
    try:
        claim = _wait_for_worker_event(owner, "research_run_claimed")
        assert claim["run_id"] == run_id
        attempt_id = str(claim["attempt_id"])
    finally:
        owner.kill()
        owner.communicate(timeout=10)
    database = PostgresDatabase(settings.database_url)
    database.open()
    try:
        with database.transaction() as transaction:
            expired = transaction.execute(
                """
                UPDATE research_runs.attempts
                SET lease_expires_at = now() - interval '1 second'
                WHERE id = %s AND run_id = %s AND status = 'running'
                """,
                (attempt_id, run_id),
            )
        assert expired.rowcount == 1
    finally:
        database.close()
    return attempt_id


def _claim_and_expire_research_attempt(
    service: ResearchRunService,
    database: PostgresDatabase,
    run_id: str,
) -> str:
    claimed_attempt_id = ""

    def stop_claimed_worker(claimed_run_id: str, attempt_id: str) -> None:
        nonlocal claimed_attempt_id
        assert claimed_run_id == run_id
        claimed_attempt_id = attempt_id
        raise SystemExit("simulated Worker loss after committed claim")

    with pytest.raises(SystemExit, match="simulated Worker loss"):
        service.process_next(on_claim=stop_claimed_worker)
    assert claimed_attempt_id
    with database.transaction() as transaction:
        expired = transaction.execute(
            """
            UPDATE research_runs.attempts
            SET lease_expires_at = now() - interval '1 second'
            WHERE id = %s AND run_id = %s AND status = 'running'
            """,
            (claimed_attempt_id, run_id),
        )
    assert expired.rowcount == 1
    return claimed_attempt_id


def _run_data_operator(
    settings: CoreSettings,
    arguments: list[str],
) -> dict[str, object]:
    environment = {
        **os.environ,
        "THESISTRACE_DATABASE_URL": settings.database_url,
        "THESISTRACE_DATA_MOUNT": os.fspath(settings.data_mount),
        "THESISTRACE_BENCHMARK_MOUNT": os.fspath(settings.benchmark_mount),
    }
    completed = subprocess.run(
        [sys.executable, "-m", "thesistrace.entrypoints.data_operator", *arguments],
        check=True,
        capture_output=True,
        env=environment,
        text=True,
        timeout=30,
    )
    value = json.loads(completed.stdout)
    assert isinstance(value, dict)
    return value


def _s3_client(settings: CoreSettings):
    return boto3.client(
        "s3",
        endpoint_url=settings.s3_endpoint_url,
        aws_access_key_id=settings.s3_access_key_id,
        aws_secret_access_key=settings.s3_secret_access_key,
        region_name=settings.s3_region,
    )
