import anyio
import pytest
from core_runtime import create_initialized_test_app, drop_product_schemas, isolated_core_settings
from fastapi.testclient import TestClient
from research_agent_mcp_runtime import (
    assert_worker_succeeded,
    publish_current_data,
    run_research_worker_once,
)
from test_core_research_agent_mcp_runs import _mcp_client
from test_momentum_research import momentum_market

from thesistrace.entrypoints.runtime import core_environment_is_configured
from thesistrace.entrypoints.schema import initialize_core


def monthly_cash(catalog, sessions, *, execute_at="next_open"):
    return {
        "request_id": "monthly-cash",
        "plan": {
            "language_version": 1,
            "catalog_ref": catalog["catalog_ref"],
            "task": {
                "kind": "strategy_backtest",
                "strategy": {
                    "schedule": {"at": "after_close", "rule": "first_session_of_month"},
                    "policy": {
                        "kind": "buy_notional",
                        "asset": "000001.SZ",
                        "amount": "1000.00",
                        "currency": "CNY",
                        "fee_budget": "in_addition",
                    },
                    "execution": {
                        "at": execute_at,
                        "market_rules_ref": "cn_a_daily_lots_v1",
                        "cost_model_ref": "cn_a_commission_3bp_v1",
                    },
                },
            },
        },
        "run": {
            "data_ref": catalog["data_ref"],
            "period": {"decision_from": sessions[20], "decision_to": sessions[21]},
            "initial_state": {"kind": "cash", "currency": "CNY", "amount": "5000.00"},
        },
    }


@pytest.mark.skipif(not core_environment_is_configured(), reason="requires isolated Core runtime")
def test_owned_saved_strategy_requires_a_starting_account_on_both_transports(tmp_path):
    settings = isolated_core_settings(tmp_path / "data")
    settings.data_mount.mkdir(parents=True)
    drop_product_schemas(settings)
    initialize_core(settings.database_url)
    try:
        sessions = publish_current_data(settings, market=momentum_market())
        with TestClient(create_initialized_test_app(settings)) as rest:
            anyio.run(_missing_account, rest, settings, sessions, tmp_path)
    finally:
        drop_product_schemas(settings)


async def _missing_account(rest, settings, sessions, tmp_path):
    catalog = rest.get("/api/catalog/entries", params={"ids": "close"}).json()
    args = monthly_cash(catalog, sessions)
    submitted = rest.post("/api/experiments", json=args)
    assert submitted.status_code == 202, submitted.text
    receipt = submitted.json()
    assert receipt["signals"] == {}
    run = {k: v for k, v in args["run"].items() if k != "initial_state"}
    async with _mcp_client(settings, tmp_path / "cash.stderr.log") as mcp:
        for plan in [args["plan"], {"plan_ref": receipt["plan_ref"]}]:
            preview = {"plan": plan, "context": {"mode": "historical", "run": run}}
            expected = rest.post("/api/research-plans/validate", json=preview).json()
            observed = (await mcp.call_tool("validate_plan", preview)).structured_content
            assert observed == expected
            assert (
                not observed["valid"] and observed["issues"][0]["code"] == "INITIAL_STATE_REQUIRED"
            )
            assert observed["issues"][0]["path"] == "/context/run/initial_state"
        invalid = {"plan": {"plan_ref": receipt["plan_ref"]}, "run": run, "request_id": "missing"}
        rejection = rest.post("/api/experiments", json=invalid).json()["error"]
        assert rejection["code"] == "INVALID_PLAN"
        error = (await mcp.call_tool("run_experiment", invalid)).structured_content["error"]
        assert {k: error[k] for k in rejection} == rejection
    assert_worker_succeeded(run_research_worker_once(settings))
    with rest.app.state.core_runtime.database.transaction() as tx:
        assert tx.execute("SELECT count(*) AS n FROM research_runs.runs").fetchone()["n"] == 1
