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
        sessions = publish_current_data(
            settings, market=momentum_market(), benchmark_closes={"2025-09-02": "103.02"}
        )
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
        too_large = {
            **run,
            "initial_state": {"kind": "cash", "currency": "CNY", "amount": "1000000000.01"},
        }
        preview = {"plan": args["plan"], "context": {"mode": "historical", "run": too_large}}
        observed = (await mcp.call_tool("validate_plan", preview)).structured_content
        assert observed == rest.post("/api/research-plans/validate", json=preview).json()
        assert observed["issues"][0]["path"] == "/context/run/initial_state/amount"
        over = {**args, "run": too_large, "request_id": "oversized-cash"}
        assert rest.post("/api/experiments", json=over).status_code == 422
        failure = (await mcp.call_tool("run_experiment", over)).structured_content
        assert failure["error"]["code"] == "INVALID_PLAN"
        invalid = {"plan": {"plan_ref": receipt["plan_ref"]}, "run": run, "request_id": "missing"}
        rejection = rest.post("/api/experiments", json=invalid).json()["error"]
        assert rejection["code"] == "INVALID_PLAN"
        error = (await mcp.call_tool("run_experiment", invalid)).structured_content["error"]
        assert {k: error[k] for k in rejection} == rejection
    assert_worker_succeeded(run_research_worker_once(settings))
    detail = rest.get("/api/experiments/" + receipt["experiment_id"]).json()
    ref = detail["result_ref"]
    baseline = rest.get("/api/results/" + ref).json()["benchmark_baseline"]
    assert baseline["level"] is None and baseline["reason"] == "benchmark_close_unavailable"
    daily = rest.get(
        f"/api/results/{ref}/tables/portfolio_daily_account",
        params={"select": ["cash", "net_asset_value", "benchmark_close", "benchmark_return"]},
    ).json()["rows"]
    assert daily[-1]["values"] == {
        "cash": "3999.70",
        "net_asset_value": "4999.70",
        "benchmark_close": 103.02,
        "benchmark_return": None,
    }
    with rest.app.state.core_runtime.database.transaction() as tx:
        assert tx.execute("SELECT count(*) AS n FROM research_runs.runs").fetchone()["n"] == 1


@pytest.mark.skipif(not core_environment_is_configured(), reason="requires isolated Core runtime")
def test_cash_account_open_and_close_settlements_are_published(tmp_path):
    settings = isolated_core_settings(tmp_path / "data")
    settings.data_mount.mkdir(parents=True)
    drop_product_schemas(settings)
    initialize_core(settings.database_url)
    try:
        market = momentum_market()
        # The first decision is Sep 1. Sep 2 opens at 10 and closes at 10.50.
        quote = market["prices"][21 * 30]
        for column in ("close", "high"):
            quote[column + "_raw"] = "10.5000"
            quote[column + "_adj"] = "10.50000000"
        sessions = publish_current_data(
            settings,
            market=market,
            benchmark_closes={"2025-09-01": "102", "2025-09-02": "103.02"},
        )
        with TestClient(create_initialized_test_app(settings)) as rest:
            anyio.run(_check_settlement, rest, settings, sessions, tmp_path)
    finally:
        drop_product_schemas(settings)


async def _check_settlement(rest, settings, sessions, tmp_path):
    catalog = rest.get("/api/catalog/entries", params={"ids": "close"}).json()
    async with _mcp_client(settings, tmp_path / "settlement.stderr.log") as mcp:
        for phase, cash, nav, shares in [
            ("next_open", "3999.70", "5049.70", 100),
            ("next_close", "5000.00", "5000.00", 0),
        ]:
            args = monthly_cash(catalog, sessions, execute_at=phase)
            args["request_id"] = phase
            if phase == "next_open":
                receipt = (await mcp.call_tool("run_experiment", args)).structured_content
            else:
                receipt = rest.post("/api/experiments", json=args).json()
            assert_worker_succeeded(run_research_worker_once(settings))
            detail = rest.get("/api/experiments/" + receipt["experiment_id"]).json()
            assert detail["state"] == "succeeded", detail
            ref = detail["result_ref"]
            request = {"result_ref": ref}
            manifest = rest.get("/api/results/" + ref).json()
            result = (await mcp.call_tool("read_result", request)).structured_content
            assert result == manifest, result
            assert manifest["account_snapshot"]["cash"] == cash
            assert manifest["return_baseline"] == {"as_of": None, "net_asset_value": "5000.00"}
            assert manifest["benchmark_baseline"]["level"] == 102
            tables = "/api/results/" + ref + "/tables/"
            observed = rest.get(
                tables + "portfolio_daily_account",
                params={"select": ["benchmark_close", "benchmark_return"]},
            ).json()["rows"]
            assert [row["values"]["benchmark_return"] for row in observed] == [0, 0.01]
            select = ["cash", "net_asset_value", "fees"]
            day = rest.get(tables + "portfolio_daily_account", params={"select": select}).json()
            assert day["rows"][-1]["values"] == {
                "cash": cash,
                "net_asset_value": nav,
                "fees": "0.30" if shares else "0.00",
            }
            holdings = rest.get(tables + "terminal_holdings").json()["rows"]
            assert [item["values"]["shares"] for item in holdings] == ([shares] if shares else [])
            evidence = next(t for t in manifest["tables"] if t["name"] == "execution_events")
            params = {"evidence_ref": evidence["evidence_ref"]}
            events = (await mcp.call_tool("read_evidence", params)).structured_content
            assert events["availability"] == "available"
            with rest.app.state.core_runtime.database.transaction() as tx:
                saved = tx.execute(
                    "SELECT published_at,last_read_at,expires_at "
                    "FROM publication.payload_retention "
                    "WHERE manifest_sha256=%s",
                    (ref,),
                ).fetchone()
                assert saved["last_read_at"] > saved["published_at"]
                from datetime import timedelta

                assert saved["expires_at"] == saved["last_read_at"] + timedelta(days=7)
            assert rest.get(tables + "portfolio_summary").status_code == 200
            with rest.app.state.core_runtime.database.transaction() as tx:
                assert (
                    tx.execute(
                        "SELECT expires_at FROM publication.payload_retention "
                        "WHERE manifest_sha256=%s",
                        (ref,),
                    ).fetchone()["expires_at"]
                    == saved["expires_at"]
                )
                tx.execute(
                    "UPDATE publication.payload_retention SET "
                    "last_read_at=last_read_at-interval '8 days', "
                    "published_at=published_at-interval '8 days', "
                    "expires_at=expires_at-interval '8 days' "
                    "WHERE manifest_sha256=%s",
                    (ref,),
                )
            expired = rest.get("/api/evidence/" + evidence["evidence_ref"]).json()
            assert expired["availability"] == "expired" and expired["rows"] == []
            assert (
                rest.get(tables + "portfolio_daily_account", params={"select": select}).json()
                == day
            )
            assert rest.get(tables + "terminal_holdings").json()["rows"] == holdings
            assert any(item["values"]["filled_shares"] == shares for item in events["rows"])


@pytest.mark.skipif(not core_environment_is_configured(), reason="requires isolated Core runtime")
def test_partial_day_requires_published_first_trade_and_never_adds_a_close(tmp_path):
    settings = isolated_core_settings(tmp_path / "data")
    settings.data_mount.mkdir(parents=True)
    drop_product_schemas(settings)
    initialize_core(settings.database_url)
    try:
        market = momentum_market()
        market["first_trades"] = [
            {
                "session": "2025-09-02",
                "instrument_id": "equity:000001.SZ",
                "first_trade_at": "2025-09-02T10:30:00+08:00",
            }
        ]
        sessions = publish_current_data(settings, market=market)
        with TestClient(create_initialized_test_app(settings)) as rest:
            anyio.run(_check_cutoff, rest, settings, sessions, tmp_path)
    finally:
        drop_product_schemas(settings)


async def _check_cutoff(rest, settings, sessions, tmp_path):
    catalog = rest.get("/api/catalog/entries", params={"ids": "close"}).json()
    async with _mcp_client(settings, tmp_path / "cutoff.stderr.log") as mcp:
        for cutoff, cash, expected, last_close in [
            (None, "5000.00", "pending_at_cutoff", sessions[20]),
            ("09:30", "5000.00", "pending_at_cutoff", sessions[20]),
            ("10:30", "3999.70", "filled", sessions[20]),
            ("15:00", "3999.70", "filled", sessions[21]),
        ]:
            args = monthly_cash(catalog, sessions)
            args["request_id"] = "cutoff-" + (cutoff or "default").replace(":", "")
            args["run"]["period"]["decision_to"] = sessions[20]
            if cutoff:
                args["run"]["period"]["observe_through"] = f"{sessions[21]}T{cutoff}:00+08:00"
            accepted = rest.post("/api/experiments", json=args)
            assert accepted.status_code == 202, accepted.text
            assert_worker_succeeded(run_research_worker_once(settings))
            detail = rest.get("/api/experiments/" + accepted.json()["experiment_id"]).json()
            assert detail["state"] == "succeeded", detail
            ref = detail["result_ref"]
            manifest = (await mcp.call_tool("read_result", {"result_ref": ref})).structured_content
            assert manifest["last_valued_at"][:10] == last_close
            assert manifest["account_snapshot"]["cash"] == cash
            path = f"/api/results/{ref}/tables/"
            day = rest.get(path + "portfolio_daily_account", params={"select": ["session"]}).json()
            assert day["rows"][-1]["values"]["session"] == last_close
            event = next(t for t in manifest["tables"] if t["name"] == "execution_events")
            page = rest.get("/api/evidence/" + event["evidence_ref"]).json()
            assert [r["values"]["event_kind"] for r in page["rows"]] == [expected]
            if cutoff == "10:30":
                import json

                from thesistrace.publication import PublishedRef

                runtime = rest.app.state.core_runtime
                with runtime.database.transaction() as tx:
                    provenance = tx.execute(
                        "SELECT result_provenance FROM research_runs.runs WHERE id=%s",
                        (detail["experiment_id"],),
                    ).fetchone()["result_provenance"]
                public = runtime.publication.read_selected(
                    PublishedRef(manifest_sha256=ref, kind="research.result",
                                 provenance=provenance),
                    frozenset({"strategy_daily_observations"}),
                )
                descriptor = json.loads(public.payloads["strategy_daily_observations"].content)
                assert descriptor["partitions"][-1]["last_session"] == sessions[20]
                detail_response = rest.get("/api/research-runs/" + detail["experiment_id"])
                assert detail_response.status_code == 200, detail_response.text
                public_strategy = detail_response.json()["result"]["strategy"]
                assert public_strategy["observations"][-1]["session"] == sessions[20]
                metrics = public_strategy["summary"]["metrics"]
                assert metrics["net_cumulative_return"] == metrics["maximum_drawdown"]["value"] == 0
                assert metrics["transaction_costs"]["cumulative_amount"] == 0.30
                assert event["window"]["to"] == sessions[21]
                assert next(t for t in manifest["tables"] if t["name"] ==
                            "portfolio_daily_account")["window"]["to"] == sessions[20]
                sums = rest.get(path + "portfolio_summary",
                    params={"select": ["metric_id", "period_to", "value"]}).json()["rows"]
                by_metric = {r["values"]["metric_id"]: r["values"] for r in sums}
                assert by_metric["total_fees"]["period_to"] == sessions[21]
                assert by_metric["turnover"]["period_to"] == sessions[21]
                assert by_metric["total_return"]["period_to"] == sessions[20]
                assert (
                    manifest["account_snapshot"]["as_of"]
                    == args["run"]["period"]["observe_through"]
                )
                holding = rest.get(path + "terminal_holdings").json()["rows"][0]["values"]
                assert holding["close_value"] is None and holding["sellable_shares"] == 0
        args["request_id"] = "unknown-timing"
        args["plan"]["task"]["strategy"]["policy"]["asset"] = "000002.SZ"
        args["run"]["period"]["observe_through"] = f"{sessions[21]}T09:30:00+08:00"
        query = {"plan": args["plan"], "context": {"mode": "historical", "run": args["run"]}}
        preview = (await mcp.call_tool("validate_plan", query)).structured_content
        assert preview["issues"][0]["code"] == "OPEN_TIME_UNVERIFIABLE"
        rejected = rest.post("/api/experiments", json=args)
        assert rejected.status_code == 422
        assert rejected.json()["error"]["issues"][0]["path"] == "/run/period/observe_through"
