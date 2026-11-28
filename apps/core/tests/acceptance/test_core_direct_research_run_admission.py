from __future__ import annotations

import os
import subprocess
from dataclasses import replace
from datetime import date, timedelta
from pathlib import Path
from uuid import UUID

import pytest
from core_runtime import TEST_RESEARCHER, drop_product_schemas
from core_runtime import create_initialized_test_app as create_app
from fastapi.testclient import TestClient
from psycopg.errors import CheckViolation
from psycopg.types.json import Jsonb
from pydantic import TypeAdapter
from research_agent_mcp_runtime import publish_current_data
from test_policy_backtest import monthly_cash
from test_research_plans import momentum

from thesistrace._postgres import PostgresDatabase
from thesistrace.alpha_language import alpha_language
from thesistrace.data import DatasetAdmissionSnapshot
from thesistrace.data.models import DatasetCoverage
from thesistrace.entrypoints.quota_policy import quota_policy_lookup
from thesistrace.entrypoints.runtime import (
    CoreSettings,
    core_environment_is_configured,
)
from thesistrace.research_run import ResearchRunService
from thesistrace.research_run.models import ResearchRunAdmissionCommand
from thesistrace.researcher import ResearcherIdentity, ResearcherService

DIRECT_RESEARCHER = ResearcherIdentity(
    researcher_id=UUID("4a2df9d3-ecf2-4fe6-8ce2-49f90bf43d3f"),
    email="direct-researcher@example.com",
    display_label="direct-researcher",
)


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
@pytest.mark.database_restart
def test_research_kinds_and_factor_checkpoint_resume_after_database_restart(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    if os.environ.get("THESISTRACE_DATABASE_RESTART_PHASE") != "1":
        pytest.skip("database restart acceptance runs in its isolated final phase")
    settings = replace(CoreSettings.from_environment(), data_mount=tmp_path)
    drop_product_schemas(settings)
    with TestClient(create_app(settings)) as client:
        sessions = publish_current_data(settings)
        catalog = client.get("/api/catalog/entries", params={"ids": "close"}).json()
        preview = momentum(catalog["catalog_ref"], sessions)
        factor_command = {
            "request_id": "factor-restart", "plan": preview["plan"],
            "run": {**preview["context"]["run"], "evidence_level": "standard"},
        }
        strategy_command = monthly_cash(catalog, sessions)
        factor_accepted = client.post("/api/experiments", json=factor_command)
        assert factor_accepted.status_code == 202, factor_accepted.text
        run_id = str(factor_accepted.json()["experiment_id"])
        _install_transient_result_failure(settings)
        try:
            assert client.app.state.core_runtime.research_runs.process_next() is True
        finally:
            _remove_transient_result_failure(settings)
        retry_wait = client.get(f"/api/experiments/{run_id}").json()
        assert retry_wait["state"] == "running"
        before_restart = _factor_resume_storage(settings, run_id)
        assert before_restart["attempt_count"] == 1
        assert before_restart["latest_failure_reason"] == "InfrastructureUnavailable"
        assert before_restart["checkpoint_count"] == len(
            before_restart["immutable_input"]["execution_plan"]["chunks"]
        )
        frozen_input = before_restart["immutable_input"]
        strategy_accepted = client.post("/api/experiments", json=strategy_command)
        assert strategy_accepted.status_code == 202, strategy_accepted.text
        expected_strategy = strategy_accepted.json()

    restarted_port = _restart_dependency("postgres")
    restarted_settings = replace(
        settings,
        database_url=(
            "postgresql://thesistrace_owner:owner-test-password@127.0.0.1:"
            f"{restarted_port}/thesistrace"
        ),
    )
    monkeypatch.setenv("THESISTRACE_DATABASE_URL", restarted_settings.database_url)

    with TestClient(create_app(restarted_settings)) as restarted:
        assert restarted.get(f"/api/experiments/{run_id}").json()["state"] == "running"
        strategy_replay = restarted.post("/api/experiments", json=strategy_command)
        assert strategy_replay.status_code == 202
        assert strategy_replay.json() == {**expected_strategy, "replayed": True}
        assert restarted.app.state.core_runtime.research_runs.process_next() is True
        detail = restarted.get(f"/api/experiments/{run_id}").json()
        assert detail["state"] == "succeeded"
        manifest = restarted.get("/api/results/" + detail["result_ref"]).json()
        assert "factor_summary" in {table["name"] for table in manifest["tables"]}
        after_restart = _factor_resume_storage(restarted_settings, run_id)
        assert after_restart["immutable_input"] == frozen_input
        assert after_restart["attempt_count"] == 2
        assert after_restart["succeeded_attempt_count"] == 1
        assert after_restart["checkpoint_count"] == 0
        assert after_restart["active_pin_count"] == 0
        assert after_restart["result_manifest_sha256"] is not None
        factor_replay = restarted.post("/api/experiments", json=factor_command)
        assert factor_replay.status_code == 202
        assert factor_replay.json()["experiment_id"] == run_id
        assert factor_replay.json()["replayed"]
        assert factor_replay.json()["state"] == "queued"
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


def _restart_dependency(service: str) -> int:
    completed = subprocess.run(
        ["./tooling/test/cli.mjs", f"restart-{service}"],
        check=True, capture_output=True, text=True, timeout=120,
    )
    return int(completed.stdout.strip().rsplit(":", 1)[-1])


@pytest.mark.dependency_restart
def test_published_experiment_reopens_after_object_store_outage(tmp_path):
    if os.environ.get("THESISTRACE_DATABASE_RESTART_PHASE") != "1":
        pytest.skip("the object store restart requires the isolated restart phase")
    settings = replace(CoreSettings.from_environment(), data_mount=tmp_path)
    drop_product_schemas(settings)
    with TestClient(create_app(settings)) as client:
        sessions = publish_current_data(settings)
        catalog = client.get("/api/catalog/entries", params={"ids": "close"}).json()
        command = monthly_cash(catalog, sessions)
        admitted = client.post("/api/experiments", json=command)
        assert admitted.status_code == 202, admitted.text
        run_id = admitted.json()["experiment_id"]
        assert client.app.state.core_runtime.research_runs.process_next()
        report_ref = client.get(f"/api/experiments/{run_id}").json()["result_ref"]
        before = client.get("/api/results/" + report_ref)
        assert before.status_code == 200, before.text
        subprocess.run(["./tooling/test/cli.mjs", "stop-rustfs"], check=True, timeout=90)
        try:
            unavailable = client.get("/api/results/" + report_ref)
            assert unavailable.status_code == 503, unavailable.text
        finally:
            port = _restart_dependency("rustfs")
    recovered = replace(settings, s3_endpoint_url=f"http://127.0.0.1:{port}")
    with TestClient(create_app(recovered)) as client:
        assert client.get("/api/results/" + report_ref).json() == before.json()
        replay = client.post("/api/experiments", json=command).json()
        assert replay["experiment_id"] == run_id and replay["replayed"]
