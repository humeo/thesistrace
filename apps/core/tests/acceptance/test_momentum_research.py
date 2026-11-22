from datetime import date
from decimal import Decimal

import anyio
import pytest
from core_runtime import create_initialized_test_app, drop_product_schemas, isolated_core_settings
from fastapi.testclient import TestClient
from research_agent_mcp_runtime import (
    _weekday_sessions,
    assert_worker_succeeded,
    canonical_market,
    publish_current_data,
    run_research_worker_once,
)
from test_core_research_agent_mcp_runs import _mcp_client
from test_research_plans import momentum

from thesistrace.entrypoints.runtime import core_environment_is_configured
from thesistrace.entrypoints.schema import initialize_core


def momentum_market(asset_count=30):
    sessions = _weekday_sessions(date(2025, 8, 4), 45)
    market = canonical_market(sessions, asset_count)
    signals = [*range(1, 13), *range(-18, 0)]
    returns = [-5, -6, -3, -4, -1, -2, 1, 0, 3, 2, 5, 4, *range(-24, -6)]
    previous = {}
    for i, quote in enumerate(market["prices"]):
        day, asset = divmod(i, asset_count)
        start = Decimal(10) / (1 + Decimal(signals[asset]) / 100)
        price = (
            start + (10 - start) * day / 20
            if day <= 20
            else (10 + Decimal(returns[asset]) * min(day - 21, 5) / 50)
        )
        price = price.quantize(Decimal(".0001"))
        prior = previous.get(asset, price)
        for field in ("open", "high", "low", "close"):
            quote[field + "_adj"] = f"{price:.8f}"
            quote[field + "_raw"] = f"{price:.4f}"
        quote["pre_close_raw"] = f"{prior:.4f}"
        quote["change_raw"] = f"{price - prior:.4f}"
        quote["pct_change_raw"] = f"{(price / prior - 1) * 100:.6f}"
        previous[asset] = price
        limit = market["price_limits"][i]
        limit["upper"] = f"{price if day == 21 and asset == 11 else price * 2:.4f}"
        limit["lower"] = f"{price / 2:.4f}"
    return market


@pytest.mark.skipif(not core_environment_is_configured(), reason="requires isolated Core runtime")
def test_measured_momentum_on_thirty_stocks_through_both_clients(tmp_path):
    settings = isolated_core_settings(tmp_path / "data")
    settings.data_mount.mkdir(parents=True)
    drop_product_schemas(settings)
    initialize_core(settings.database_url)
    try:
        sessions = publish_current_data(settings, market=momentum_market())
        with TestClient(create_initialized_test_app(settings)) as rest:
            anyio.run(_compare_runs, rest, settings, sessions, tmp_path)
    finally:
        drop_product_schemas(settings)


async def _compare_runs(rest, settings, sessions, tmp_path):
    info = rest.get("/api/catalog/entries", params={"ids": "close"}).json()
    draft = momentum(info["catalog_ref"], info["data_ref"], sessions)
    run = {**draft["context"]["run"], "evidence_level": "standard"}
    args = {"plan": draft["plan"], "run": run, "hypothesis": "20-day momentum"}
    async with _mcp_client(settings, tmp_path / "momentum.stderr.log") as mcp:

        async def call(tool, payload):
            result = await mcp.call_tool(tool, payload)
            assert not result.is_error, result.structured_content
            return result.structured_content

        bad = {**args, "run": {**run, "data_ref": "unavailable"}, "request_id": "missing-data"}
        rejected = rest.post("/api/experiments", json=bad)
        assert (
            rejected.status_code == 409
            and rejected.json()["error"]["code"] == "DATA_REF_UNAVAILABLE"
        )
        rejected_mcp = await mcp.call_tool("run_experiment", bad)
        assert (
            rejected_mcp.is_error
            and rejected_mcp.structured_content["error"]["code"] == "DATA_REF_UNAVAILABLE"
        )
        ids = []
        for via_mcp in (True, False):
            submit = {**args, "request_id": "momentum-mcp" if via_mcp else "momentum-rest"}
            receipt = (
                (await call("run_experiment", submit))
                if via_mcp
                else (rest.post("/api/experiments", json=submit).json())
            )
            assert list(receipt["signals"]) == ["subject"]
            ids.append(receipt["experiment_id"])
            assert_worker_succeeded(run_research_worker_once(settings))
            detail = (
                rest.get(f"/api/experiments/{ids[-1]}", params={"include_plan": True}).json()
                if via_mcp
                else (await call("get_experiment", {"id": ids[-1], "include_plan": True}))
            )
            assert detail["state"] == "succeeded" and detail["hypothesis"] == "20-day momentum"
            assert (
                detail["resolved_signals"]["subject"]["definition"]
                == draft["plan"]["task"]["signal"]
            )
            ref = detail["result_ref"]
            for name in ("factor_summary", "factor_daily_stats"):
                select = (
                    {"select": ["session", "scored", "paired", "rank_ic"]}
                    if name == "factor_daily_stats"
                    else {}
                )
                table = (
                    rest.get(f"/api/results/{ref}/tables/{name}", params=select).json()
                    if via_mcp
                    else (await call("read_result", {"result_ref": ref, "table": name, **select}))
                )
                rows = [row["values"] for row in table["rows"]]
                if name == "factor_summary":
                    assert rows[0]["valid_sessions"] == 1
                    assert round(rows[0]["value"], 6) == 0.997330
                else:
                    assert [r["session"] for r in rows] == list(sessions[20:27])
                    assert sum(r["scored"] for r in rows) == 210
                    assert [r["paired"] for r in rows] == [30, 0, 0, 0, 0, 0, 0]
                    assert round(rows[0]["rank_ic"], 6) == 0.997330
                    assert all(r["rank_ic"] is None for r in rows[1:])
        assert ids[0] != ids[1]
        with rest.app.state.core_runtime.database.transaction() as tx:
            assert tx.execute("SELECT count(*) AS n FROM research_runs.runs").fetchone()["n"] == 2


@pytest.mark.skipif(not core_environment_is_configured(), reason="requires isolated Core runtime")
def test_frozen_entry_offset_and_each_selected_horizon_reach_worker(tmp_path):
    settings = isolated_core_settings(tmp_path / "data")
    settings.data_mount.mkdir(parents=True)
    drop_product_schemas(settings)
    initialize_core(settings.database_url)
    try:
        sessions = publish_current_data(settings, market=momentum_market())
        with TestClient(create_initialized_test_app(settings)) as rest:
            catalog = rest.get("/api/catalog/entries", params={"ids": "close"}).json()
            request = momentum(catalog["catalog_ref"], catalog["data_ref"], sessions)
            request["plan"]["task"]["label"].update(
                entry_offset_sessions=2, holding_sessions=[5, 2]
            )
            admitted = rest.post(
                "/api/experiments",
                json={
                    "plan": request["plan"],
                    "run": {**request["context"]["run"], "evidence_level": "standard"},
                    "request_id": "offset-two-horizons",
                },
            )
            assert admitted.status_code == 202, admitted.text
            assert_worker_succeeded(run_research_worker_once(settings))
            detail = rest.get(f"/api/experiments/{admitted.json()['experiment_id']}").json()
            assert detail["state"] == "succeeded", detail
            table = rest.get(
                f"/api/results/{detail['result_ref']}/tables/factor_daily_stats",
                params={"select": ["session", "horizon_sessions", "paired"]},
            ).json()
            by_horizon = {
                h: [
                    r["values"]["paired"]
                    for r in table["rows"]
                    if r["values"]["horizon_sessions"] == h
                ]
                for h in (2, 5)
            }
            assert by_horizon == {2: [30, 30, 30, 0, 0, 0, 0], 5: [0] * 7}
            assert {m["key"]["horizon_sessions"] for m in detail["metrics"]} == {2, 5}
    finally:
        drop_product_schemas(settings)
