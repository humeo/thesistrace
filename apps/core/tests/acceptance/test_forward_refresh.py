import json
from datetime import UTC, datetime, timedelta, timezone
from decimal import Decimal

import anyio
import pytest
from core_runtime import create_initialized_test_app, drop_product_schemas, isolated_core_settings
from fastapi.testclient import TestClient
from research_agent_mcp_runtime import (
    assert_worker_succeeded,
    field_catalog,
    publish_current_data,
    run_research_worker_once,
)
from test_core_research_agent_mcp_runs import _mcp_client
from test_momentum_research import momentum_market
from test_policy_backtest import monthly_cash

from thesistrace.entrypoints.runtime import core_environment_is_configured
from thesistrace.entrypoints.schema import initialize_core
from thesistrace.research_authoring.catalog import DATA_SOURCE


@pytest.mark.skipif(not core_environment_is_configured(), reason="requires isolated Core runtime")
def test_manual_refresh_advances_a_fresh_strategy_once_per_session(tmp_path):
    settings = isolated_core_settings(tmp_path / "data")
    settings.data_mount.mkdir(parents=True)
    drop_product_schemas(settings)
    initialize_core(settings.database_url)
    try:
        days = publish_tracking_data(settings, gap=True)
        with TestClient(create_initialized_test_app(settings)) as rest:
            anyio.run(_advance, rest, settings, days, tmp_path)
    finally:
        drop_product_schemas(settings)


@pytest.mark.skipif(not core_environment_is_configured(), reason="requires isolated Core runtime")
def test_refresh_revalues_the_same_lot_in_the_new_dataset_units(tmp_path):
    settings = isolated_core_settings(tmp_path / "data")
    settings.data_mount.mkdir(parents=True)
    drop_product_schemas(settings)
    initialize_core(settings.database_url)
    try:
        market = momentum_market()
        market["field_catalog"] = field_catalog(market["research_calendar"][0])
        benchmark = {day: "100" for day in market["research_calendar"][20:24]}
        asset = "equity:000001.SZ"
        for quote in market["prices"]:
            if quote["instrument_id"] == asset:
                for field in ("open", "high", "low", "close"):
                    quote[field + "_raw"], quote[field + "_adj"] = "10.0000", "10.00000000"
        days = publish_current_data(settings, market=market, benchmark_closes=benchmark)
        with TestClient(create_initialized_test_app(settings)) as rest:
            runtime = rest.app.state.core_runtime
            runtime.forward_tests.clock = lambda: datetime.fromisoformat(
                days[20] + "T14:55:00+08:00"
            )
            catalog = rest.get("/api/catalog/entries", params={"ids": "close"}).json()
            strategy = monthly_cash(catalog, days)
            strategy["plan"]["task"]["strategy"]["execution"]["cost_model_ref"] = "zero_costs_v1"
            strategy["run"]["initial_state"]["amount"] = "1000.00"
            receipt = rest.post(
                "/api/forward-tests",
                json={
                    "request_id": "open-forward-account",
                    "plan": strategy["plan"],
                    "initial_state": strategy["run"]["initial_state"],
                    "data_source_ref": DATA_SOURCE,
                },
            )
            assert receipt.status_code == 201, receipt.text
            route = "/api/forward-tests/" + receipt.json()["forward_test_id"]

            def advance(day):
                runtime.forward_tests.clock = lambda: datetime.fromisoformat(
                    day + "T15:01:00+08:00"
                )
                refreshed = rest.post(route + "/refresh", json={"request_id": day}).json()
                assert refreshed["outcome"] == "queued", refreshed
                assert_worker_succeeded(run_research_worker_once(settings, role="tracking"))
                tracker = rest.get(route).json()
                assert tracker["decision_through"] == day, tracker
                return tracker["result_ref"]

            first = advance(days[21])
            for quote in market["prices"]:
                if quote["instrument_id"] == asset:
                    quote["adjustment_factor"] = "2.00000000"
                    for field in ("open", "high", "low", "close"):
                        quote[field + "_adj"] = f"{Decimal(quote[field + '_raw']) * 2:.8f}"
            publish_current_data(
                settings, market=market, previous=catalog["data_ref"], benchmark_closes=benchmark
            )
            revised = rest.get("/api/catalog/entries", params={"ids": "close"}).json()
            second = advance(days[22])
            assert first != second
            for ref in (first, second):
                values = rest.get(
                    f"/api/results/{ref}/tables/terminal_holdings",
                    params={"select": ["shares", "close_value"]},
                ).json()["rows"][0]["values"]
                assert values == {"shares": 100, "close_value": "1000.00"}
            page = rest.get(
                f"/api/results/{second}/tables/portfolio_daily_account",
                params={"select": ["session", "net_asset_value", "cash"]},
            ).json()
            assert page["rows"][-1]["values"] == {
                "session": days[22],
                "net_asset_value": "1000.00",
                "cash": "0.00",
            }
            account = rest.get(f"/api/results/{second}").json()["account_snapshot"]["account_ref"]
            strategy["request_id"] = "receive-forward-account"
            strategy["run"].update(
                data_ref=revised["data_ref"],
                period={"decision_from": days[23], "decision_to": days[23]},
                initial_state={"kind": "snapshot", "account_ref": account},
            )
            child = rest.post("/api/experiments", json=strategy)
            assert child.status_code == 202, child.text
            assert_worker_succeeded(run_research_worker_once(settings))
            detail = rest.get("/api/experiments/" + child.json()["experiment_id"]).json()
            assert detail["state"] == "succeeded", detail
            report = rest.get("/api/results/" + detail["result_ref"]).json()
            assert report["return_baseline"]["net_asset_value"] == "1000.00"
    finally:
        drop_product_schemas(settings)


def publish_tracking_data(settings, *, gap=False, previous=None, session_count=45):
    market = momentum_market(session_count=session_count)
    market["field_catalog"] = field_catalog(market["research_calendar"][0])
    if gap:
        missing = "2025-09-03"
        market["research_calendar"].remove(missing)
        for table in ("prices", "trading_states", "price_limits", "base_pool"):
            market[table] = [row for row in market[table] if row["session"] != missing]
        for universe, rows in market["liquidity_universes"].items():
            market["liquidity_universes"][universe] = [
                row for row in rows if row["session"] != missing
            ]
    return publish_current_data(
        settings,
        market=market,
        previous=previous,
        benchmark_closes={"2025-09-01": "100", "2025-09-02": "101", "2025-09-03": "102"},
    )


async def _advance(rest, settings, days, tmp_path):
    runtime = rest.app.state.core_runtime
    api = "/api/forward-tests"
    cat = rest.get("/api/catalog/entries", params={"ids": "close"}).json()
    strategy = monthly_cash(cat, days)
    runtime.forward_tests.clock = lambda: datetime.fromisoformat("2025-09-01T14:59:00+08:00")
    start = rest.post(
        api,
        json={
            "request_id": "start",
            "plan": strategy["plan"],
            "initial_state": strategy["run"]["initial_state"],
            "data_source_ref": DATA_SOURCE,
        },
    )
    assert start.status_code == 201, start.text
    tid = start.json()["forward_test_id"]
    route = api + "/" + tid
    snapshot = rest.get(route).json()
    assert snapshot["first_session"] == "2025-09-01" and snapshot["decision_through"] is None
    async with _mcp_client(settings, tmp_path / "refresh.log") as mcp:

        async def call(name, **args):
            response = await mcp.call_tool(name, args)
            assert not response.is_error, response.structured_content
            return response.structured_content

        assert (await call("list_forward_tests"))["items"][0]["result_ref"] is None
        for index, day in enumerate(("2025-09-01", "2025-09-02")):
            runtime.forward_tests.clock = lambda d=day: datetime.fromisoformat(
                d + "T15:01:00+08:00"
            )
            if index:
                runtime.forward_tests.clock = lambda: datetime.fromisoformat(
                    "2025-09-04T15:01:00+08:00"
                )
            request = {"request_id": "advance-" + day}
            result = rest.post(route + "/refresh", json=request)
            assert result.status_code == 200, result.text
            receipt = result.json()
            assert receipt["outcome"] == "queued", receipt
            assert receipt["target"]["from_session"] == receipt["target"]["through_session"] == day
            assert await call("refresh_forward_test", id=tid, **request) == {
                **receipt,
                "replayed": True,
            }
            assert (await call("refresh_forward_test", id=tid, request_id="other-" + day))[
                "outcome"
            ] == "already_queued"
            if index:
                assert runtime.forward_worker.process_next(capacity=1)
                old = runtime.forward_tests.snapshots.current().generation_manifest_sha256
                publish_tracking_data(settings, gap=True, previous=old, session_count=46)
                assert (
                    runtime.forward_tests.snapshots.current().publication_ref
                    != receipt["target"]["data_ref"]
                )
                blocked = await call("refresh_forward_test", id=tid, request_id="no-capacity")
                assert (
                    blocked["outcome"] == "execution_blocked"
                    and blocked["target"] == receipt["target"]
                )
                assert (
                    blocked["reason"]["code"] == "QUOTA_EXCEEDED"
                    and blocked["decision_through"] == "2025-09-01"
                )
                assert rest.post(route + "/refresh", json={"request_id": "no-capacity"}).json() == {
                    **blocked,
                    "replayed": True,
                }
                assert not runtime.forward_worker.process_next(
                    capacity=settings.tracking_execution_memory_bytes
                )
                retry = rest.post(route + "/refresh", json={"request_id": "restore"}).json()
                assert retry["outcome"] == "queued" and retry["target"] == receipt["target"]
            assert_worker_succeeded(run_research_worker_once(settings, role="tracking"))
            detail = await call("get_forward_test", id=tid)
            assert detail["decision_through"] == day, detail
            manifest = await call("read_result", result_ref=detail["result_ref"])
            assert manifest["owner"] == {"kind": "forward_test", "forward_test_id": tid}
            assert manifest["account_snapshot"]["cash"] == ("5000.00" if not index else "3999.70")
            assert manifest["benchmark_baseline"]["level"] == 100
            assert rest.get("/api/results/" + detail["result_ref"]).json() == manifest
        gap = rest.post(route + "/refresh", json={"request_id": "missing-wednesday"}).json()
        assert gap["outcome"] == "waiting_for_data" and gap["decision_through"] == "2025-09-02"
        assert gap["reason"]["missing_input"] == {"session": "2025-09-03", "catalog_id": "close"}
        reports = await call("get_forward_test", id=tid, view="publications")
        assert [r["decision_through"] for r in reports["items"]] == ["2025-09-02", "2025-09-01"]
        result_ref = reports["items"][0]["result_ref"]
        nav = await call(
            "read_result",
            result_ref=result_ref,
            table="portfolio_daily_account",
            select=["session", "cash"],
        )
        assert [row["values"]["cash"] for row in nav["rows"]] == ["5000.00", "3999.70"]
        timestamp_columns = ["observed_at", "recorded_at"]
        selected = ["session", "data_ref", *timestamp_columns]
        versions = await call(
            "read_result", result_ref=result_ref, table="input_versions", select=selected
        )
        assert [row["values"]["session"] for row in versions["rows"]] == [
            "2025-09-01",
            "2025-09-02",
        ]
        path = f"/api/results/{result_ref}/tables/input_versions"
        for field in timestamp_columns:
            instant = datetime.fromisoformat(versions["rows"][0]["values"][field])
            utc = instant.astimezone(UTC).isoformat().replace("+00:00", "Z")
            local = instant.astimezone(timezone(timedelta(hours=8))).isoformat()
            expected = [
                r for r in versions["rows"] if datetime.fromisoformat(r["values"][field]) == instant
            ]
            for predicate in (
                utc,
                utc.replace("T", "t"),
                {"in": [utc]},
                {"gte": local, "lte": utc},
            ):
                where = {field: predicate}
                rows = await call(
                    "read_result",
                    result_ref=result_ref,
                    table="input_versions",
                    select=selected,
                    where=where,
                )
                http = rest.get(path, params={"select": selected, "where": json.dumps(where)})
                assert http.status_code == 200, http.text
                assert http.json() == rows and rows["rows"] == expected
            later = (
                instant.astimezone(UTC).isoformat(timespec="microseconds").removesuffix("+00:00")
                + "1Z"
            )
            for predicate in (later, {"in": [later]}, {"gte": later}):
                where = {field: predicate}
                rows = await call(
                    "read_result",
                    result_ref=result_ref,
                    table="input_versions",
                    select=selected,
                    where=where,
                )
                http = rest.get(path, params={"select": selected, "where": json.dumps(where)})
                assert http.status_code == 200 and http.json() == rows
                assert all(row not in rows["rows"] for row in expected)
            earlier = (instant - timedelta(seconds=1)).isoformat()
            for predicate in (
                "tomorrow",
                instant.replace(tzinfo=None).isoformat(),
                {"gte": utc, "lte": earlier},
                {"gte": later, "lte": utc},
            ):
                where = {field: predicate}
                refused = await mcp.call_tool(
                    "read_result",
                    {"result_ref": result_ref, "table": "input_versions", "where": where},
                )
                http = rest.get(path, params={"where": json.dumps(where)})
                assert refused.is_error and http.status_code == 422
                for error in (refused.structured_content["error"], http.json()["error"]):
                    assert (error["code"], error["path"]) == ("INVALID_INPUT", f"/where/{field}")
        old = runtime.forward_tests.snapshots.current().generation_manifest_sha256
        publish_tracking_data(settings, previous=old, session_count=47)
        runtime.forward_tests.clock = lambda: datetime.fromisoformat("2025-09-03T15:01:00+08:00")
        resumed = rest.post(route + "/refresh", json={"request_id": "filled-gap"}).json()
        assert resumed["target"]["from_session"] == "2025-09-03"
        assert resumed["target"]["data_ref"] != receipt["target"]["data_ref"]
        assert_worker_succeeded(run_research_worker_once(settings, role="tracking"))
        assert rest.get(route).json()["decision_through"] == "2025-09-03"
        assert (
            rest.post(route + "/refresh", json={"request_id": "caught-up"}).json()["outcome"]
            == "up_to_date"
        )
