from copy import deepcopy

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
from test_policy_backtest import monthly_cash

from thesistrace.entrypoints.runtime import core_environment_is_configured
from thesistrace.entrypoints.schema import initialize_core

SOURCE = """from quantgrove import target_weights

def decide(data, account, state):
    if not account.positions:
        return target_weights({data.candidates[0]: 1.0})
    if data.session == "2025-09-03":
        return target_weights({})
    return None
"""


@pytest.mark.skipif(not core_environment_is_configured(), reason="requires isolated Core runtime")
def test_settled_assets_restart_with_the_previous_close_and_new_risk_basis(tmp_path):
    settings = isolated_core_settings(tmp_path / "data")
    settings.data_mount.mkdir(parents=True)
    drop_product_schemas(settings)
    initialize_core(settings.database_url)
    try:
        market = momentum_market()
        for day, price in ((23, 11), (24, 12)):
            quote = market["prices"][day * 30]
            for field in ("close", "high", "low", "open"):
                quote[field + "_raw"] = f"{price:.4f}"
                quote[field + "_adj"] = f"{price:.8f}"
        days = publish_current_data(
            settings, market=market, benchmark_closes={"2025-09-04": "110", "2025-09-05": "121"}
        )
        with TestClient(create_initialized_test_app(settings)) as rest:
            anyio.run(_handover, rest, settings, days, tmp_path)
    finally:
        drop_product_schemas(settings)


async def _handover(rest, settings, days, tmp_path):
    cat = rest.get("/api/catalog/entries", params={"ids": "close"}).json()
    source = monthly_cash(cat, days)
    source["run"]["period"]["decision_to"] = days[22]
    source["run"]["initial_state"]["amount"] = "1000.00"
    strategy = source["plan"]["task"]["strategy"]
    strategy["execution"]["cost_model_ref"] = "zero_costs_v1"
    strategy["schedule"] = {"at": "after_close", "rule": "every_session"}
    strategy["policy"] = {
        "kind": "direct_python",
        "universe_ref": "top300",
        "program": {"source": SOURCE, "runtime_ref": "python.daily.v5"},
    }
    submitted = rest.post("/api/experiments", json=source)
    assert submitted.status_code == 202, submitted.text
    assert_worker_succeeded(run_research_worker_once(settings))
    source_detail = rest.get("/api/experiments/" + submitted.json()["experiment_id"]).json()
    assert source_detail["state"] == "succeeded", source_detail
    source_ref = source_detail["result_ref"]
    origin = rest.get("/api/results/" + source_ref).json()
    assert origin["account_snapshot"]["cash"] == "0.00"
    assert (
        rest.get(f"/api/results/{source_ref}/tables/terminal_holdings").json()["rows"][0]["values"][
            "sellable_shares"
        ]
        == 100
    )
    account_ref = origin["account_snapshot"]["account_ref"]
    target = monthly_cash(cat, days)
    target["request_id"] = "new-account"
    target["run"].update(
        period={"decision_from": days[24], "decision_to": days[24]},
        initial_state={"kind": "snapshot", "account_ref": account_ref},
    )

    async with _mcp_client(settings, tmp_path / "handover.stderr.log") as mcp:

        async def call(tool, params):
            result = await mcp.call_tool(tool, params)
            assert not result.is_error, result.structured_content
            return result.structured_content

        validate = {"plan": target["plan"], "context": {"mode": "historical", "run": target["run"]}}
        preview = await call("validate_plan", validate)
        assert preview["valid"], preview
        assert rest.post("/api/research-plans/validate", json=validate).json() == preview
        target["expected_compile_hash"] = preview["compile_hash"]
        receipt = await call("run_experiment", target)
        assert_worker_succeeded(run_research_worker_once(settings))
        detail = rest.get("/api/experiments/" + receipt["experiment_id"]).json()
        assert detail["state"] == "succeeded", detail
        ref = detail["result_ref"]
        manifest = await call("read_result", {"result_ref": ref})
        assert manifest == rest.get("/api/results/" + ref).json()
        assert manifest["return_baseline"] == {
            "as_of": days[23] + "T15:00:00+08:00",
            "net_asset_value": "1100.00",
        }
        assert manifest["benchmark_baseline"]["level"] == 110
        for name, columns, expected in [
            (
                "portfolio_daily_account",
                ["cash", "net_asset_value", "daily_return", "fees", "benchmark_return"],
                [
                    {
                        "cash": "0.00",
                        "net_asset_value": "1200.00",
                        "daily_return": pytest.approx(1 / 11),
                        "fees": "0.00",
                        "benchmark_return": 0.1,
                    }
                ],
            ),
            (
                "terminal_holdings",
                ["asset", "shares", "sellable_shares", "close_value"],
                [
                    {
                        "asset": "000001.SZ",
                        "shares": 100,
                        "sellable_shares": 100,
                        "close_value": "1200.00",
                    }
                ],
            ),
        ]:
            page = await call("read_result", {"result_ref": ref, "table": name, "select": columns})
            assert (
                rest.get(f"/api/results/{ref}/tables/{name}", params={"select": columns}).json()
                == page
            )
            assert [row["values"] for row in page["rows"]] == expected
        summary = await call(
            "read_result",
            {"result_ref": ref, "table": "portfolio_summary", "select": ["metric_id", "value"]},
        )
        values = {r["values"]["metric_id"]: r["values"]["value"] for r in summary["rows"]}
        assert values["total_return"] == pytest.approx(1 / 11)
        assert values["benchmark_return"] == 0.1 and values["total_fees"] == 0
        evidence = next(
            t["evidence_ref"] for t in manifest["tables"] if t["name"] == "execution_events"
        )
        fills = await call(
            "read_evidence", {"evidence_ref": evidence, "where": {"event_kind": "filled"}}
        )
        assert fills["availability"] == "available" and fills["rows"] == []
        wrong_kind = deepcopy(target)
        wrong_kind["request_id"] = "wrong-account-ref"
        for wrong_ref in (source_ref, evidence):
            wrong_kind["run"]["initial_state"]["account_ref"] = wrong_ref
            rejected_kind = rest.post("/api/experiments", json=wrong_kind)
            assert rejected_kind.status_code == 422
            assert rejected_kind.json()["error"]["code"] == "REF_KIND_MISMATCH"
        rejected = deepcopy(target)
        rejected["request_id"] = "account-too-late"
        rejected["run"]["period"] = {"decision_from": days[22], "decision_to": days[22]}
        invalid = await call(
            "validate_plan",
            {"plan": rejected["plan"], "context": {"mode": "historical", "run": rejected["run"]}},
        )
        assert invalid["issues"][0]["path"] == "/context/run/initial_state/account_ref"
        error = rest.post("/api/experiments", json=rejected)
        assert error.status_code == 422
        assert error.json()["error"]["path"] == "/run/initial_state/account_ref"

        await _account_permissions(rest, settings, target)
        missing = momentum_market()
        for table in ("prices", "price_limits"):
            missing[table] = [
                row
                for row in missing[table]
                if not (row["session"] == days[23] and row["instrument_id"] == "equity:000001.SZ")
            ]
        for state in missing["trading_states"]:
            if state["session"] == days[23] and state["instrument_id"] == "equity:000001.SZ":
                state["state"] = "full_session_suspension"
        publish_current_data(settings, market=missing, previous=cat["data_ref"])
        newer = rest.get("/api/catalog/entries", params={"ids": "close"}).json()
        no_close = deepcopy(target)
        no_close["run"]["data_ref"] = newer["data_ref"]
        no_close["request_id"] = "account-missing-close"
        refused = await call(
            "validate_plan",
            {"plan": no_close["plan"], "context": {"mode": "historical", "run": no_close["run"]}},
        )
        assert refused["issues"][0]["path"] == "/context/run/initial_state/account_ref"
        assert rest.post("/api/experiments", json=no_close).status_code == 422
        with rest.app.state.core_runtime.database.transaction() as tx:
            assert tx.execute("SELECT count(*) AS n FROM research_runs.runs").fetchone()["n"] == 2
            tx.execute("UPDATE research_runs.runs SET result_provenance='{}'::jsonb WHERE id=%s",
                       (submitted.json()["experiment_id"],))
        damaged = {**target, "request_id":"damaged-account"}
        assert rest.post("/api/experiments", json=damaged).status_code == 503
        refused = await mcp.call_tool("validate_plan", validate)
        assert refused.is_error
        assert refused.structured_content["error"]["code"] == "TEMPORARILY_UNAVAILABLE"



async def _account_permissions(rest, settings, target):
    from uuid import uuid4

    from core_runtime import TEST_RESEARCHER
    from test_core_research_agent_mcp_http import _app, _DeterministicOAuthIssuer
    from test_core_research_agent_mcp_http import _mcp_client as http_mcp

    from thesistrace.entrypoints.http import research_session_actor
    from thesistrace.research_access import ResearchActor, ResearchScope

    def session_dependency(actor):
        return lambda: actor

    issuer = _DeterministicOAuthIssuer()
    app = _app(settings, issuer)
    command = {**target, "request_id": "account-permissions"}
    async with app.router.lifespan_context(app):
        try:
            for scope in [ResearchScope.RESEARCH_EXECUTE, ResearchScope.RESEARCH_READ]:
                delegate = ResearchActor(
                    subject="delegate",
                    researcher_id=TEST_RESEARCHER.researcher_id,
                    scopes=frozenset({scope}),
                )
                rest.app.dependency_overrides[research_session_actor] = session_dependency(delegate)
                replay = rest.post("/api/experiments", json=target)
                assert replay.status_code == 403
                error = rest.post("/api/experiments", json=command)
                assert (error.status_code, error.json()["error"]["code"]) == (403, "FORBIDDEN")
                token = issuer.issue(scopes=(scope.value,))
                async with http_mcp(app, token) as client:
                    denied = await client.call_tool("run_experiment", command)
                    assert (
                        denied.is_error
                        and denied.structured_content["error"]["code"] == "FORBIDDEN"
                    )
            foreign = ResearchActor.owner(uuid4())
            rest.app.dependency_overrides[research_session_actor] = session_dependency(foreign)
            assert rest.post("/api/experiments", json=command).status_code == 404
        finally:
            rest.app.dependency_overrides.pop(research_session_actor)


@pytest.mark.skipif(not core_environment_is_configured(), reason="requires isolated Core runtime")
def test_gains_on_settled_assets_can_exceed_the_new_cash_contribution_limit(tmp_path):
    settings = isolated_core_settings(tmp_path / "data")
    settings.data_mount.mkdir(parents=True)
    drop_product_schemas(settings)
    initialize_core(settings.database_url)
    try:
        # A buys one lot from a billion of funding. One yuan of appreciation adds 100 to equity.
        market = momentum_market()
        for day in (22, 23):
            quote = market["prices"][day * 30]
            for field in ("close", "high", "low", "open"):
                quote[field + "_raw"], quote[field + "_adj"] = "11.0000", "11.00000000"
        days = publish_current_data(settings, market=market)
        with TestClient(create_initialized_test_app(settings)) as rest:
            catalog = rest.get("/api/catalog/entries", params={"ids": "close"}).json()
            source = monthly_cash(catalog, days)
            source["run"]["initial_state"]["amount"] = "1000000000.00"
            source["plan"]["task"]["strategy"]["execution"]["cost_model_ref"] = "zero_costs_v1"
            a = rest.post("/api/experiments", json=source)
            assert a.status_code == 202, a.text
            assert_worker_succeeded(run_research_worker_once(settings))
            a_ref = rest.get("/api/experiments/" + a.json()["experiment_id"]).json()["result_ref"]
            account = rest.get("/api/results/" + a_ref).json()["account_snapshot"]
            assert account["cash"] == "999999000.00"
            target = monthly_cash(catalog, days)
            target["request_id"] = "appreciated-account"
            target["run"].update(
                period={"decision_from": days[23], "decision_to": days[23]},
                initial_state={"kind": "snapshot", "account_ref": account["account_ref"]},
            )
            b = rest.post("/api/experiments", json=target)
            assert b.status_code == 202, b.text
            assert_worker_succeeded(run_research_worker_once(settings))
            detail = rest.get("/api/experiments/" + b.json()["experiment_id"]).json()
            assert detail["state"] == "succeeded", detail
            report = rest.get("/api/results/" + detail["result_ref"]).json()
            assert report["return_baseline"]["net_asset_value"] == "1000000100.00"
            assert report["account_snapshot"]["cash"] == account["cash"]
            service = rest.app.state.core_runtime.research_runs
            from core_runtime import TEST_RESEARCHER
            polling = service.get_polling_detail(TEST_RESEARCHER.researcher_id, detail["experiment_id"])
            assert polling.input.initial_cash_cny == "1000000100"

    finally:
        drop_product_schemas(settings)
