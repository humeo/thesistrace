from __future__ import annotations

import os
import subprocess
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from uuid import UUID

import boto3
import pytest
from core_runtime import TEST_RESEARCHER, drop_product_schemas
from core_runtime import create_initialized_test_app as create_app
from fastapi.testclient import TestClient
from psycopg.errors import CheckViolation
from psycopg.types.json import Jsonb
from pydantic import TypeAdapter

from thesistrace._postgres import PostgresDatabase
from thesistrace.alpha_language import alpha_language
from thesistrace.data import DatasetAdmissionSnapshot, DatasetLifecycle, MountedGenerationStore
from thesistrace.data.canonical_mapping import field_catalog
from thesistrace.data.models import DatasetCoverage
from thesistrace.entrypoints.quota_policy import quota_policy_lookup
from thesistrace.entrypoints.runtime import (
    CoreSettings,
    core_environment_is_configured,
    open_core_runtime,
)
from thesistrace.fixture import build_minimal_canonical_fixture
from thesistrace.research_run import ResearchRunService
from thesistrace.research_run.models import ResearchRunAdmissionCommand
from thesistrace.researcher import ResearcherIdentity, ResearcherService

SESSIONS = (
    "2026-08-03",
    "2026-08-04",
    "2026-08-05",
    "2026-08-06",
    "2026-08-07",
    "2026-08-10",
    "2026-08-11",
)


def _weekday_sessions(start: date, count: int) -> tuple[str, ...]:
    sessions: list[str] = []
    cursor = start
    while len(sessions) < count:
        if cursor.weekday() < 5:
            sessions.append(cursor.isoformat())
        cursor += timedelta(days=1)
    return tuple(sessions)


LONG_FACTOR_SESSIONS = _weekday_sessions(date(2025, 1, 2), 140)
DIRECT_RESEARCHER = ResearcherIdentity(
    researcher_id=UUID("4a2df9d3-ecf2-4fe6-8ce2-49f90bf43d3f"),
    email="direct-researcher@example.com",
    display_label="direct-researcher",
)


@pytest.mark.skipif(
    not core_environment_is_configured(),
    reason="the isolated Core PostgreSQL/RustFS runtime is not configured",
)
def test_formula_rejection_matches_preview_and_replays_durable_outcome() -> None:
    settings = CoreSettings.from_environment()
    drop_product_schemas(settings)

    with TestClient(create_app(settings)) as client:
        preview = client.post(
            "/api/alpha/diagnostics",
            json={"source": "unknown_field"},
        )
        rejected = client.post(
            "/api/research-runs",
            json={**_valid_command("direct-invalid"), "formula": "unknown_field"},
        )
        replay = client.post(
            "/api/research-runs",
            json={
                **_valid_command("direct-invalid"),
                "name": "  Direct Research  ",
                "formula": "unknown_field",
            },
        )
        conflict = client.post(
            "/api/research-runs",
            json=_valid_command("direct-invalid"),
        )

        assert preview.status_code == 200
        assert rejected.status_code == 422
        diagnostic = preview.json()["diagnostics"][0]
        issue = rejected.json()["issues"][0]
        assert issue["code"] == diagnostic["code"]
        assert issue["range"] == diagnostic["range"]
        assert issue["field"] == "formula"
        assert replay.status_code == 422
        assert replay.json() == rejected.json()
        assert conflict.status_code == 409
        blank_request_id = client.post(
            "/api/research-runs",
            json={**_valid_command("   "), "formula": "unknown_field"},
        )
        assert blank_request_id.status_code == 422
        assert client.get("/api/definitions").status_code == 404
        assert (
            client.post(
                "/api/research-runs/run_missing/rerun",
                json={"request_id": "removed-rerun"},
            ).status_code
            == 404
        )

    assert _admission_counts(settings) == {"requests": 1, "runs": 0}


@pytest.mark.skipif(
    not core_environment_is_configured(),
    reason="the isolated Core PostgreSQL/RustFS runtime is not configured",
)
def test_every_data_or_folder_rejection_records_one_durable_outcome(
    tmp_path: Path,
) -> None:
    settings = replace(CoreSettings.from_environment(), data_mount=tmp_path)
    drop_product_schemas(settings)

    with TestClient(create_app(settings)) as client:
        not_ready = client.post(
            "/api/research-runs",
            json=_valid_command("direct-data-not-ready"),
        )
        assert _only_issue_code(not_ready) == "DATA_NOT_READY"
        assert _admission_counts(settings) == {"requests": 1, "runs": 0}

        _publish_current_data(settings)
        cases = (
            (
                {"start_date": "2026-08-02"},
                "RESEARCH_PERIOD_OUTSIDE_COVERAGE",
            ),
            (
                {"start_date": "2026-08-08", "end_date": "2026-08-09"},
                "RESEARCH_PERIOD_HAS_NO_SESSIONS",
            ),
            ({"formula": "volume"}, "FIELD_UNAVAILABLE_IN_CURRENT_DATA"),
            (
                {"formula": "ts_mean(close, 2)"},
                "INSUFFICIENT_CALCULATION_WARMUP",
            ),
            ({"folder_id": "folder_missing"}, "FOLDER_NOT_FOUND"),
        )
        for index, (changes, expected_code) in enumerate(cases):
            command = {
                **_valid_command(f"direct-rejection-{index}"),
                **changes,
            }
            rejected = client.post("/api/research-runs", json=command)
            assert _only_issue_code(rejected) == expected_code
            assert _admission_counts(settings) == {
                "requests": index + 2,
                "runs": 0,
            }

        incomplete = _valid_command("direct-folder-required")
        incomplete.pop("folder_id")
        missing_folder = client.post("/api/research-runs", json=incomplete)
        assert missing_folder.status_code == 422
        assert _admission_counts(settings) == {"requests": 6, "runs": 0}


@pytest.mark.skipif(
    not core_environment_is_configured(),
    reason="the isolated Core PostgreSQL runtime is not configured",
)
def test_current_schema_rejects_missing_null_or_malformed_research_kind_contract() -> None:
    settings = CoreSettings.from_environment()
    drop_product_schemas(settings)

    with TestClient(create_app(settings)):
        malformed_inputs = (
            {},
            {"research_kind": None},
            {"research_kind": 1},
            {
                "research_kind": "factor_evaluation",
                "strategy": None,
            },
            {
                "research_kind": "strategy_backtest",
                "strategy": None,
                "costs": {},
                "risk_free_rate": "0",
            },
            {
                "research_kind": "strategy_backtest",
                "strategy": {},
                "costs": None,
                "risk_free_rate": "0",
            },
            {
                "research_kind": "strategy_backtest",
                "strategy": {},
                "costs": {},
                "risk_free_rate": None,
            },
        )
        database = PostgresDatabase(settings.database_url)
        database.open()
        try:
            for index, immutable_input in enumerate(malformed_inputs):
                run_id = f"run_malformed_{index}"
                with database.transaction() as transaction:
                    transaction.execute(
                        """
                        INSERT INTO research_runs.run_ownership (
                            researcher_id, run_id
                        ) VALUES (%s, %s)
                        """,
                        (TEST_RESEARCHER.researcher_id, run_id),
                    )
                with pytest.raises(CheckViolation):
                    with database.transaction() as transaction:
                        transaction.execute(
                            """
                            INSERT INTO research_runs.runs (
                                researcher_id, id, folder_id, name, requested_start_date,
                                requested_end_date, status, immutable_input
                            ) VALUES (%s, %s, 'folder_default', 'Malformed', %s, %s, 'queued', %s)
                            """,
                            (
                                TEST_RESEARCHER.researcher_id,
                                run_id,
                                date(2026, 8, 3),
                                date(2026, 8, 4),
                                Jsonb(immutable_input),
                            ),
                        )
            malformed_outcomes = (
                {},
                {"outcome": None},
                {"outcome": "accepted"},
                {"outcome": "rejected"},
                {"outcome": "rejected", "issues": []},
                {
                    "outcome": "rejected",
                    "issues": [{"code": "INVALID", "field": "formula", "message": "bad"}],
                    "unexpected": True,
                },
            )
            for index, outcome in enumerate(malformed_outcomes):
                with pytest.raises(CheckViolation):
                    with database.transaction() as transaction:
                        transaction.execute(
                            """
                            INSERT INTO research_runs.admission_requests (
                                researcher_id, request_id, request_fingerprint,
                                run_id, outcome
                            ) VALUES (%s, %s, %s, NULL, %s)
                            """,
                            (
                                TEST_RESEARCHER.researcher_id,
                                f"malformed_receipt_{index}",
                                "f" * 64,
                                Jsonb(outcome),
                            ),
                        )
        finally:
            database.close()


@pytest.mark.skipif(
    not core_environment_is_configured(),
    reason="the isolated Core PostgreSQL runtime is not configured",
)
def test_long_research_is_admitted_by_peak_capacity_and_freezes_its_chunk_plan() -> None:
    settings = CoreSettings.from_environment()
    drop_product_schemas(settings)
    sessions = tuple(date(2024, 1, 1) + timedelta(days=index) for index in range(505))
    snapshot = DatasetAdmissionSnapshot(
        family_coverage={
            "equity.eod_price": DatasetCoverage(start=sessions[0], end=sessions[-1]),
        },
        generation_manifest_sha256="a" * 64,
        data_through_session=sessions[-1],
        coverage_start=sessions[0],
        coverage_end=sessions[-1],
        research_sessions=sessions,
        available_field_ids=frozenset({"price.close.adjusted"}),
        maximum_universe_cardinality=lambda _universe, _start, _end: 3000,
        universe_member_union_cardinalities=lambda _universe, windows: tuple(3000 for _ in windows),
        financial_research_readiness="not_ready",
    )
    command = TypeAdapter(ResearchRunAdmissionCommand).validate_python(
        {
            **_valid_command("direct-over-budget"),
            "formula": "ts_mean(close, 252)",
            "start_date": sessions[252],
            "end_date": sessions[-1],
            "universe": "top3000",
        }
    )

    with TestClient(create_app(settings)) as client:
        ResearcherService(client.app.state.core_runtime.database).bootstrap(
            DIRECT_RESEARCHER
        )
        service = ResearchRunService(
            client.app.state.core_runtime.database,
            quota_policy=quota_policy_lookup(os.environ["THESISTRACE_AUTH_INTERNAL_ORIGIN"]),
            compile_formula=alpha_language.compile,
            current_dataset=lambda: snapshot,
        )
        admitted = service.admit(DIRECT_RESEARCHER.researcher_id, command)

    assert admitted.status == "queued"
    frozen = _stored_run(settings, admitted.id)["immutable_input"]
    assert frozen["expression_admission"]["estimated_run_work"] > 15_000_000
    plan = frozen["execution_plan"]
    assert plan["execution_memory_bytes"] == 1536 * 1024**2
    assert 1 <= plan["chunk_session_count"] <= 128
    assert plan["calculation_sessions"] == [session.isoformat() for session in sessions[1:]]
    assert plan["research_session_offset"] == 251
    assert plan["research_session_count"] == 253
    assert plan["chunks"][0]["first_session"] == sessions[1].isoformat()
    assert plan["chunks"][-1]["last_session"] == sessions[-1].isoformat()
    assert all(
        chunk["session_count"] == plan["chunk_session_count"] for chunk in plan["chunks"][:-1]
    )
    assert _admission_counts(settings) == {"requests": 1, "runs": 1}


@pytest.mark.skipif(
    not core_environment_is_configured(),
    reason="the isolated Core PostgreSQL runtime is not configured",
)
def test_degraded_financial_readiness_is_admitted_and_frozen() -> None:
    settings = CoreSettings.from_environment()
    drop_product_schemas(settings)
    sessions = tuple(date(2026, 8, 3) + timedelta(days=index) for index in range(4))
    snapshot = DatasetAdmissionSnapshot(
        family_coverage={
            "equity.eod_price": DatasetCoverage(start=sessions[0], end=sessions[-1]),
            "equity.financial_pit": DatasetCoverage(start=sessions[0], end=sessions[-1]),
        },
        generation_manifest_sha256="b" * 64,
        data_through_session=sessions[-1],
        coverage_start=sessions[0],
        coverage_end=sessions[-1],
        research_sessions=sessions,
        available_field_ids=frozenset({
            "financial.income.total_revenue.latest_fy", "price.close.adjusted",
        }),
        maximum_universe_cardinality=lambda _universe, _start, _end: 300,
        universe_member_union_cardinalities=lambda _universe, windows: tuple(300 for _ in windows),
        financial_research_readiness="ready_with_pending",
    )
    command = TypeAdapter(ResearchRunAdmissionCommand).validate_python(
        {
            **_valid_command("degraded-financial-readiness"),
            "formula": "revenue",
            "start_date": sessions[0],
            "end_date": sessions[-1],
        }
    )

    with TestClient(create_app(settings)) as client:
        ResearcherService(client.app.state.core_runtime.database).bootstrap(
            DIRECT_RESEARCHER
        )
        service = ResearchRunService(
            client.app.state.core_runtime.database,
            quota_policy=quota_policy_lookup(os.environ["THESISTRACE_AUTH_INTERNAL_ORIGIN"]),
            compile_formula=alpha_language.compile,
            current_dataset=lambda: snapshot,
        )
        admitted = service.admit(DIRECT_RESEARCHER.researcher_id, command)

    assert admitted.status == "queued"
    frozen = _stored_run(settings, admitted.id)["immutable_input"]
    assert frozen["data_admission"]["financial_research_readiness"] == (
        "ready_with_pending"
    )


@pytest.mark.skipif(
    not core_environment_is_configured(),
    reason="the isolated Core PostgreSQL/RustFS runtime is not configured",
)
def test_direct_admission_is_atomic_idempotent_and_executes_the_frozen_expression(
    tmp_path: Path,
) -> None:
    settings = replace(CoreSettings.from_environment(), data_mount=tmp_path)
    drop_product_schemas(settings)

    with TestClient(create_app(settings)) as client:
        _publish_current_data(settings)
        command = _valid_command("direct-success")
        accepted = client.post("/api/research-runs", json=command)
        replay = client.post("/api/research-runs", json=command)
        conflict = client.post(
            "/api/research-runs",
            json={**command, "formula": "volume"},
        )

        assert accepted.status_code == 202
        queued = accepted.json()
        assert replay.status_code == 202
        assert replay.json() == queued
        assert conflict.status_code == 409
        assert queued == {
            "id": queued["id"],
            "status": "queued",
            "name": "Direct Research",
            "folder_id": "folder_default",
            "created_at": queued["created_at"],
            "start_date": "2026-08-03",
            "end_date": "2026-08-04",
            "formula_summary": "close",
            "universe": "top300",
            "research_kind": "strategy_backtest",
        }
        queued_detail = client.get(f"/api/research-runs/{queued['id']}").json()
        assert queued_detail["execution_timing"] == {
            "started_at": None,
            "finished_at": None,
            "elapsed_seconds": None,
            "is_final": False,
        }

        concurrent_command = _valid_command("direct-concurrent")
        with ThreadPoolExecutor(max_workers=8) as executor:
            responses = list(
                executor.map(
                    lambda _index: client.post(
                        "/api/research-runs",
                        json=concurrent_command,
                    ),
                    range(8),
                )
            )
        assert {response.status_code for response in responses} == {202}
        assert len({response.json()["id"] for response in responses}) == 1
        assert _admission_counts(settings) == {"requests": 2, "runs": 2}

        renamed = client.patch(f"/api/research-runs/{queued['id']}", json={"name": "Renamed"})
        assert renamed.status_code == 200
        assert renamed.json()["name"] == "Renamed"
        assert client.post("/api/research-runs", json=command).json() == queued
        assert client.get(f"/api/research-runs/{queued['id']}").json()["name"] == "Renamed"

        frozen = _stored_run(settings, queued["id"])
        assert frozen["name"] == "Renamed"
        assert frozen["folder_id"] == "folder_default"
        frozen_input = frozen["immutable_input"]
        plan = frozen_input["execution_plan"]
        assert 0 < plan["estimated_peak_bytes"] <= settings.research_execution_memory_bytes
        assert plan["estimated_chunk_work"] > 0
        assert {
            **frozen_input,
            "execution_plan": {
                key: value for key, value in plan.items()
                if key not in {"estimated_peak_bytes", "estimated_chunk_work"}
            },
        } == {
            "formula_source": "close",
            "alpha_expression": {"kind": "field", "field_id": "price.close.adjusted"},
            "hypothesis": None,
            "requested_start_date": "2026-08-03",
            "requested_end_date": "2026-08-04",
            "field_bindings": {"price.close.adjusted": "close"},
            "universe": "top300",
            "neutralization": "none",
            "research_kind": "strategy_backtest",
            "strategy": {"volatility_window": 20, "weighting": "equal_weight",
                "kind": "framework",
                "modules": {
                    "universe_selection": "dataset_universe/v1",
                    "alpha": "alpha_formula/v1",
                    "portfolio_construction": "periodic_top_n/v1",
                    "risk_management": "no_risk/v1",
                },
                "holdings_count": 1,
                "selection_every_sessions": 1,
                "initial_cash_cny": "10000000",
                "execution": "next_open_full_fill",
                "exposure_source": "1",
                "exposure_expression": {"kind": "number", "value": 1},
            },
            "costs": {
                "commission_rate_all_in": "0.0003",
                "commission_min_cny": "5",
                "stamp_duty_sell_rate": "0.0005",
                "transfer_fee_rate": "0.00001",
                "slippage_bps": "0",
            },
            "risk_free_rate": "0",
            "numeric_execution_contract": "thesistrace-numeric-v1",
            "semantic_versions": {
                "factor": "factor-v1",
                "strategy": "strategy-v10",
                "kernel": "kernel-v14",
            },
            "expression_admission": {
                "effective_lookback": 0,
                "node_count": 2,
                "depth": 1,
                "formula_work": 2,
                "estimated_run_work": 4,
            },
            "data_admission": {
                "generation_manifest_sha256": frozen["immutable_input"]["data_admission"][
                    "generation_manifest_sha256"
                ],
                "data_through_session": "2026-08-11",
                "coverage_start": "2026-08-03",
                "coverage_end": "2026-08-11",
                "first_research_session": "2026-08-03",
                "last_research_session": "2026-08-04",
                "calculation_session_count": 2,
                "universe_instrument_count": 1,
                "financial_research_readiness": "not_ready",
            },
            "execution_plan": {
                "execution_memory_bytes": 1536 * 1024**2,
                "chunk_time_target_seconds": 30,
                "chunk_session_count": 128,
                "time_target_exceeded": False,
                "maximum_universe_cardinality": 1,
                "calculation_sessions": ["2026-08-03", "2026-08-04"],
                "research_session_offset": 0,
                "research_session_count": 2,
                "chunks": [
                    {
                        "ordinal": 1,
                        "first_session": "2026-08-03",
                        "last_session": "2026-08-04",
                        "session_count": 2,
                        "warmup_session_count": 0,
                        "research_session_count": 2,
                    }
                ],
            },
        }
        _assert_obsolete_schema_is_absent(settings)

        with open_core_runtime(settings) as runtime:
            assert runtime.research_runs.process_next() is True
        completed = client.get(f"/api/research-runs/{queued['id']}")
        assert completed.status_code == 200
        assert completed.json()["status"] == "succeeded"
        assert _stored_run(settings, queued["id"])["immutable_input"] == frozen_input
        assert completed.json()["execution_timing"]["started_at"] is not None
        assert completed.json()["execution_timing"]["finished_at"] is not None
        assert completed.json()["execution_timing"]["elapsed_seconds"] >= 0
        assert completed.json()["execution_timing"]["is_final"] is True
        assert completed.json()["input"] == {"volatility_window": 20, "weighting": "equal_weight",
            "strategy_mode": "framework",
            "formula": "close",
            "hypothesis": None,
            "start_date": "2026-08-03",
            "end_date": "2026-08-04",
            "universe": "top300",
            "neutralization": "none",
            "research_kind": "strategy_backtest",
            "initial_cash_cny": "10000000",
            "holdings_count": 1,
            "selection_every_sessions": 1,
            "exposure_expression": "1",
            "costs": {
                "commission_rate_all_in": "0.0003",
                "commission_min_cny": "5",
                "stamp_duty_sell_rate": "0.0005",
                "transfer_fee_rate": "0.00001",
                "slippage_bps": "0",
            },
            "modules": {
                "universe_selection": "dataset_universe/v1",
                "alpha": "alpha_formula/v1",
                "portfolio_construction": "periodic_top_n/v1",
                "risk_management": "no_risk/v1",
            },
        }
        assert completed.json()["result"]["provenance"]["research_run_id"] == queued["id"]


@pytest.mark.skipif(
    not core_environment_is_configured(),
    reason="the isolated Core PostgreSQL/RustFS runtime is not configured",
)
def test_research_organization_changes_without_changing_evidence(tmp_path: Path) -> None:
    settings = replace(CoreSettings.from_environment(), data_mount=tmp_path)
    drop_product_schemas(settings)

    with TestClient(create_app(settings)) as client:
        _publish_current_data(settings)
        first = client.post(
            "/api/research-runs",
            json=_valid_command("organization-first"),
        ).json()
        second = client.post(
            "/api/research-runs",
            json=_valid_command("organization-second"),
        ).json()
        assert client.app.state.core_runtime.research_runs.process_next() is True
        before = _stored_evidence(settings, first["id"])

        folder = client.post("/api/research-folders", json={"name": "Signals"}).json()
        duplicate_name = client.patch(
            f"/api/research-runs/{first['id']}",
            json={"name": second["name"]},
        )
        moved = client.patch(
            f"/api/research-runs/{first['id']}",
            json={"folder_id": folder["id"]},
        )
        missing = client.patch(
            f"/api/research-runs/{first['id']}",
            json={"folder_id": "folder_missing"},
        )

        assert duplicate_name.status_code == 200
        assert moved.status_code == 200
        assert moved.json()["name"] == second["name"]
        assert moved.json()["folder_id"] == folder["id"]
        assert missing.status_code == 409
        assert missing.json()["detail"] == {"code": "FOLDER_NOT_FOUND"}
        assert client.get(f"/api/research-runs/{first['id']}").json()["folder_id"] == folder["id"]
        assert _stored_evidence(settings, first["id"]) == before

        custom_page = client.get(
            "/api/research-runs",
            params={"folder_id": folder["id"], "page_size": 1},
        ).json()
        default_page = client.get(
            "/api/research-runs",
            params={"folder_id": "folder_default", "page_size": 1},
        ).json()
        assert [item["id"] for item in custom_page["items"]] == [first["id"]]
        assert [item["id"] for item in default_page["items"]] == [second["id"]]
        assert (
            client.get("/api/research-runs", params={"page": 0}).status_code == 422
        )
        factor = client.post(
            "/api/research-runs",
            json=_valid_command(
                "organization-factor-filter",
                research_kind="factor_evaluation",
            ),
        ).json()
        factor_page = client.get(
            "/api/research-runs",
            params={"research_kind": "factor_evaluation"},
        ).json()
        strategy_page = client.get(
            "/api/research-runs",
            params={"research_kind": "strategy_backtest"},
        ).json()
        combined_page = client.get(
            "/api/research-runs",
            params={
                "folder_id": "folder_default",
                "research_kind": "factor_evaluation",
            },
        ).json()

        assert [item["id"] for item in factor_page["items"]] == [factor["id"]]
        assert {item["id"] for item in strategy_page["items"]} == {
            first["id"],
            second["id"],
        }
        assert [item["id"] for item in combined_page["items"]] == [factor["id"]]
        assert (
            client.get(
                "/api/research-runs",
                params={"research_kind": "not_a_research_kind"},
            ).status_code
            == 422
        )


@pytest.mark.skipif(
    not core_environment_is_configured(),
    reason="the isolated Core PostgreSQL/RustFS runtime is not configured",
)
def test_research_organization_updates_compose_concurrently_and_pages_are_stable(
    tmp_path: Path,
) -> None:
    settings = replace(CoreSettings.from_environment(), data_mount=tmp_path)
    drop_product_schemas(settings)

    with TestClient(create_app(settings)) as client:
        _publish_current_data(settings)
        created = [
            client.post(
                "/api/research-runs",
                json=_valid_command(f"organization-page-{index}"),
            ).json()
            for index in range(3)
        ]
        folder = client.post("/api/research-folders", json={"name": "Signals"}).json()
        first_page = client.get("/api/research-runs", params={"page_size": 1}).json()
        assert len(first_page["items"]) == 1
        assert first_page["total_count"] == 3

        with ThreadPoolExecutor(max_workers=2) as executor:
            responses = list(
                executor.map(
                    lambda change: client.patch(
                        f"/api/research-runs/{created[0]['id']}",
                        json=change,
                    ),
                    ({"name": "Duplicate"}, {"folder_id": folder["id"]}),
                )
            )
        assert {response.status_code for response in responses} == {200}
        organized = client.get(f"/api/research-runs/{created[0]['id']}").json()
        assert organized["name"] == "Duplicate"
        assert organized["folder_id"] == folder["id"]

        second_page = client.get(
            "/api/research-runs",
            params={"page_size": 1, "page": 2},
        ).json()
        assert len(second_page["items"]) == 1
        assert second_page["items"][0]["id"] != first_page["items"][0]["id"]
        assert second_page["total_count"] == 3
        assert (
            client.get(
                "/api/research-runs",
                params={
                    "folder_id": "folder_default",
                    "page_size": 1,
                    "page": 2,
                },
            ).status_code
            == 200
        )
        assert (
            client.get(
                "/api/research-runs",
                params={
                    "research_kind": "strategy_backtest",
                    "page_size": 1,
                    "page": 2,
                },
            ).status_code
            == 200
        )


@pytest.mark.skipif(
    not core_environment_is_configured(),
    reason="the isolated Core PostgreSQL/RustFS runtime is not configured",
)
@pytest.mark.database_restart
def test_research_kinds_and_factor_checkpoint_resume_after_database_restart(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    if os.environ.get("THESISTRACE_DATABASE_RESTART_PHASE") != "1":
        pytest.skip("database restart acceptance runs in its isolated final phase")
    settings = replace(CoreSettings.from_environment(), data_mount=tmp_path)
    drop_product_schemas(settings)
    factor_command = {
        **_valid_command(
            "factor-checkpoint-database-restart",
            research_kind="factor_evaluation",
        ),
        "start_date": LONG_FACTOR_SESSIONS[0],
        "end_date": LONG_FACTOR_SESSIONS[-1],
    }
    strategy_command = {
        **_valid_command("strategy-admission-database-restart"),
        "start_date": LONG_FACTOR_SESSIONS[0],
        "end_date": LONG_FACTOR_SESSIONS[1],
    }

    with TestClient(create_app(settings)) as client:
        _publish_current_data(settings, sessions=LONG_FACTOR_SESSIONS)
        factor_accepted = client.post("/api/research-runs", json=factor_command)
        assert factor_accepted.status_code == 202, factor_accepted.text
        run_id = str(factor_accepted.json()["id"])
        _install_transient_result_failure(settings)
        try:
            assert client.app.state.core_runtime.research_runs.process_next() is True
        finally:
            _remove_transient_result_failure(settings)
        retry_wait = client.get(f"/api/research-runs/{run_id}").json()
        assert retry_wait["status"] == "running"
        before_restart = _factor_resume_storage(settings, run_id)
        assert before_restart["attempt_count"] == 1
        assert before_restart["latest_failure_reason"] == "InfrastructureUnavailable"
        assert before_restart["checkpoint_count"] == len(
            before_restart["immutable_input"]["execution_plan"]["chunks"]
        )
        frozen_input = before_restart["immutable_input"]
        strategy_accepted = client.post("/api/research-runs", json=strategy_command)
        assert strategy_accepted.status_code == 202, strategy_accepted.text
        expected_strategy = strategy_accepted.json()

    restarted_port = _restart_isolated_postgres()
    restarted_settings = replace(
        settings,
        database_url=(
                "postgresql://thesistrace_owner:owner-test-password@127.0.0.1:"
                f"{restarted_port}/thesistrace"
        ),
    )
    monkeypatch.setenv("THESISTRACE_DATABASE_URL", restarted_settings.database_url)

    with TestClient(create_app(restarted_settings)) as restarted:
        assert restarted.get(f"/api/research-runs/{run_id}").json()["status"] == "running"
        strategy_replay = restarted.post("/api/research-runs", json=strategy_command)
        assert strategy_replay.status_code == 202
        assert strategy_replay.json() == expected_strategy
        assert restarted.app.state.core_runtime.research_runs.process_next() is True
        detail = restarted.get(f"/api/research-runs/{run_id}").json()
        assert detail["status"] == "succeeded"
        assert detail["research_kind"] == "factor_evaluation"
        assert set(detail["result"]) == {"factor", "provenance"}
        after_restart = _factor_resume_storage(restarted_settings, run_id)
        assert after_restart["immutable_input"] == frozen_input
        assert after_restart["attempt_count"] == 2
        assert after_restart["succeeded_attempt_count"] == 1
        assert after_restart["checkpoint_count"] == 0
        assert after_restart["active_pin_count"] == 0
        assert after_restart["result_manifest_sha256"] is not None
        factor_replay = restarted.post("/api/research-runs", json=factor_command)
        assert factor_replay.status_code == 202
        assert factor_replay.json()["id"] == run_id
        assert factor_replay.json()["research_kind"] == "factor_evaluation"
        assert factor_replay.json()["status"] == "queued"
    assert _admission_counts(restarted_settings) == {"requests": 2, "runs": 2}


def _valid_command(
    request_id: str,
    *,
    research_kind: str = "strategy_backtest",
) -> dict[str, object]:
    command: dict[str, object] = {
        "request_id": request_id,
        "folder_id": "folder_default",
        "name": "Direct Research",
        "formula": "close",
        "hypothesis": None,
        "start_date": "2026-08-03",
        "end_date": "2026-08-04",
        "universe": "top300",
        "neutralization": "none",
        "research_kind": research_kind,
    }
    if research_kind == "strategy_backtest":
        command.update(
            {"volatility_window": 20, "weighting": "equal_weight",
                "initial_cash_cny": "10000000",
                "holdings_count": 1,
                "selection_every_sessions": 1,
            }
        )
    return command


def _only_issue_code(response: object) -> str:
    assert hasattr(response, "status_code") and response.status_code == 422
    issues = response.json()["issues"]
    assert len(issues) == 1
    return str(issues[0]["code"])


def _admission_counts(settings: CoreSettings) -> dict[str, int]:
    database = PostgresDatabase(settings.database_url)
    database.open()
    try:
        with database.transaction() as transaction:
            row = transaction.execute(
                """
                SELECT
                    (SELECT count(*) FROM research_runs.admission_requests) AS requests,
                    (SELECT count(*) FROM research_runs.runs) AS runs
                """
            ).fetchone()
        assert row is not None
        return {name: int(row[name]) for name in ("requests", "runs")}
    finally:
        database.close()


def _stored_evidence(settings: CoreSettings, run_id: str) -> dict[str, object]:
    database = PostgresDatabase(settings.database_url)
    database.open()
    try:
        with database.transaction() as transaction:
            row = transaction.execute(
                """
                SELECT immutable_input::text AS immutable_input,
                       status, execution_fence, result_manifest_sha256,
                       result_provenance::text AS result_provenance,
                       failure_reason,
                       (SELECT count(*) FROM research_runs.attempts
                        WHERE run_id = %s) AS attempt_count
                FROM research_runs.runs
                WHERE id = %s
                """,
                (run_id, run_id),
            ).fetchone()
        assert row is not None
        return dict(row)
    finally:
        database.close()


def _stored_run(settings: CoreSettings, run_id: str) -> dict[str, object]:
    database = PostgresDatabase(settings.database_url)
    database.open()
    try:
        with database.transaction() as transaction:
            row = transaction.execute(
                "SELECT * FROM research_runs.runs WHERE id = %s",
                (run_id,),
            ).fetchone()
        assert row is not None
        return row
    finally:
        database.close()


def _assert_obsolete_schema_is_absent(settings: CoreSettings) -> None:
    database = PostgresDatabase(settings.database_url)
    database.open()
    try:
        with database.transaction() as transaction:
            row = transaction.execute(
                """
                SELECT to_regnamespace('definitions') AS definitions,
                       to_regclass('research_runs.rerun_receipts') AS rerun_receipts
                """
            ).fetchone()
        assert row == {"definitions": None, "rerun_receipts": None}
    finally:
        database.close()


def _publish_current_data(
    settings: CoreSettings,
    *,
    sessions: tuple[str, ...] = SESSIONS,
) -> None:
    s3 = boto3.client(
        "s3",
        endpoint_url=settings.s3_endpoint_url,
        aws_access_key_id=settings.s3_access_key_id,
        aws_secret_access_key=settings.s3_secret_access_key,
        region_name=settings.s3_region,
    )
    try:
        try:
            s3.create_bucket(Bucket=settings.s3_bucket)
        except s3.exceptions.BucketAlreadyOwnedByYou:
            pass
    finally:
        s3.close()
    template = build_minimal_canonical_fixture()
    instrument_id = str(template["instruments"][0]["instrument_id"])
    price = template["prices"][0]
    state = template["trading_states"][0]
    limit = template["price_limits"][0]
    universe = {"instrument_ids": [instrument_id], "status": "available"}
    canonical = {
        **template,
        "field_catalog": [
            next(
                row
                for row in field_catalog(sessions[0])
                if row["field_id"] == "price.close.adjusted"
            )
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
    generation = MountedGenerationStore(settings.data_mount).materialize(
        canonical,
        prepared_at=datetime(2026, 8, 11, 12, tzinfo=UTC),
        source_name="direct-admission-test",
        source_lineage={"contract": "direct-research-run"},
    )
    database = PostgresDatabase(settings.database_url)
    database.open()
    try:
        lifecycle = DatasetLifecycle(database, settings.data_mount)
        lifecycle.protect_candidate(
            operation_id="direct-admission-head",
            generation_manifest_sha256=generation.manifest_sha256,
            lease_seconds=60,
        )
        lifecycle.compare_and_swap_head(
            expected_generation_manifest_sha256=None,
            candidate_generation_manifest_sha256=generation.manifest_sha256,
            operation_id="direct-admission-head",
        )
    finally:
        database.close()


def _install_transient_result_failure(settings: CoreSettings) -> None:
    database = PostgresDatabase(settings.database_url)
    database.open()
    try:
        with database.transaction() as transaction:
            transaction.execute(
                """
                CREATE FUNCTION publication.reject_ticket03_result_transiently()
                RETURNS trigger
                LANGUAGE plpgsql AS $$
                BEGIN
                    IF NEW.kind = 'research.result' THEN
                        RAISE EXCEPTION 'injected transient Result publication failure'
                            USING ERRCODE = '08006';
                    END IF;
                    RETURN NEW;
                END
                $$;
                CREATE TRIGGER reject_ticket03_result_transiently
                BEFORE INSERT ON publication.manifests
                FOR EACH ROW
                EXECUTE FUNCTION publication.reject_ticket03_result_transiently();
                """
            )
    finally:
        database.close()


def _remove_transient_result_failure(settings: CoreSettings) -> None:
    database = PostgresDatabase(settings.database_url)
    database.open()
    try:
        with database.transaction() as transaction:
            transaction.execute(
                """
                DROP TRIGGER reject_ticket03_result_transiently ON publication.manifests;
                DROP FUNCTION publication.reject_ticket03_result_transiently();
                """
            )
    finally:
        database.close()


def _factor_resume_storage(settings: CoreSettings, run_id: str) -> dict[str, object]:
    database = PostgresDatabase(settings.database_url)
    database.open()
    try:
        with database.transaction() as transaction:
            row = transaction.execute(
                """
                SELECT run.immutable_input, run.result_manifest_sha256,
                       (SELECT count(*) FROM research_runs.attempts AS attempt
                        WHERE attempt.run_id = run.id) AS attempt_count,
                       (SELECT count(*) FROM research_runs.attempts AS attempt
                        WHERE attempt.run_id = run.id
                          AND attempt.status = 'succeeded') AS succeeded_attempt_count,
                       (SELECT attempt.failure_reason
                        FROM research_runs.attempts AS attempt
                        WHERE attempt.run_id = run.id
                        ORDER BY attempt.ordinal DESC
                        LIMIT 1) AS latest_failure_reason,
                       (SELECT count(*)
                        FROM research_runs.execution_checkpoints AS checkpoint
                        WHERE checkpoint.run_id = run.id) AS checkpoint_count,
                       (SELECT count(*) FROM data.generation_pins
                        WHERE status = 'active') AS active_pin_count
                FROM research_runs.runs AS run
                WHERE run.id = %s
                """,
                (run_id,),
            ).fetchone()
        assert row is not None
        return dict(row)
    finally:
        database.close()


def _restart_isolated_postgres() -> int:
    if not os.environ.get("THESISTRACE_TEST_PROJECT_NAME"):
        pytest.skip("an isolated Core Compose project is required for database restart")
    restarted = subprocess.run(
        ["./tooling/test/cli.mjs", "restart-postgres"],
        check=False,
        capture_output=True,
        text=True,
        timeout=90,
    )
    assert restarted.returncode == 0, restarted.stderr
    host_port = restarted.stdout.strip().rsplit(":", maxsplit=1)[-1]
    assert host_port.isdigit(), restarted.stdout
    return int(host_port)
