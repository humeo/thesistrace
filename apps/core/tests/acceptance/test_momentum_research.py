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


def momentum_market(asset_count=30, session_count=45):
    sessions = _weekday_sessions(date(2025, 8, 4), session_count)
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
            descriptor = rest.get(f"/api/results/{ref}").json()["tables"]
            samples = next(t for t in descriptor if t["name"] == "factor_samples")
            assert samples["availability"] == "not_recorded" and samples["expires_at"] is None
            no_samples = await call("read_evidence", {"evidence_ref": samples["evidence_ref"]})
            assert no_samples["availability"] == "not_recorded" and no_samples["rows"] == []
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


@pytest.mark.skipif(not core_environment_is_configured(), reason="requires isolated Core runtime")
def test_detailed_samples_follow_the_original_publication_deadline(tmp_path):
    settings = isolated_core_settings(tmp_path / "data")
    settings.data_mount.mkdir(parents=True)
    drop_product_schemas(settings)
    initialize_core(settings.database_url)
    try:
        sessions = publish_current_data(settings, market=momentum_market())
        with TestClient(create_initialized_test_app(settings)) as rest:
            anyio.run(_read_samples, rest, settings, sessions, tmp_path)
    finally:
        drop_product_schemas(settings)


async def _read_samples(rest, settings, sessions, tmp_path):
    import json
    from datetime import datetime, timedelta

    info = rest.get("/api/catalog/entries", params={"ids": "close"}).json()
    draft = momentum(info["catalog_ref"], info["data_ref"], sessions)
    draft["plan"]["task"]["label"]["holding_sessions"] = [1, 5, 20]
    args = {"plan": draft["plan"], "run": draft["context"]["run"]}
    receipt = rest.post("/api/experiments", json={**args, "request_id": "collect-samples"}).json()
    assert_worker_succeeded(run_research_worker_once(settings))
    ref = rest.get(f"/api/experiments/{receipt['experiment_id']}").json()["result_ref"]
    manifest = rest.get(f"/api/results/{ref}").json()
    samples = next(t for t in manifest["tables"] if t["name"] == "factor_samples")
    evidence = samples["evidence_ref"]
    path = f"/api/evidence/{evidence}"
    deadline = datetime.fromisoformat(samples["expires_at"])
    assert deadline - datetime.fromisoformat(manifest["published_at"]) == timedelta(days=7)
    where = {"session": sessions[20], "asset": "000012.SZ", "horizon_sessions": 5}
    cols = ["score", "forward_return", "asset"]
    page = rest.get(path, params={"where": json.dumps(where), "select": cols}).json()
    assert page["availability"] == "available" and len(page["rows"]) == 1, page
    values = page["rows"][0]["values"]
    assert values["score"] == 1.0 and values["forward_return"] == pytest.approx(0.04)
    async with _mcp_client(settings, tmp_path / "samples.stderr.log") as mcp:
        result = await mcp.call_tool(
            "read_evidence",
            {"evidence_ref": evidence, "where": where, "select": cols},
        )
        assert result.structured_content == page
        empty = rest.get(path, params={"where": json.dumps({"asset": "absent"})}).json()
        assert empty["rows"] == [] and empty["availability"] == "available"
        first = rest.get(path, params={"limit": 1}).json()
        cursor = first["next_cursor"]
        assert cursor
        with rest.app.state.core_runtime.database.transaction() as tx:
            row = tx.execute(
                "SELECT expires_at FROM publication.payload_retention WHERE manifest_sha256=%s",
                (ref,),
            ).fetchone()
            assert row["expires_at"] == deadline
            tx.execute(
                "UPDATE publication.payload_retention SET "
                "published_at=published_at-interval '8 days', "
                "expires_at=expires_at-interval '8 days' WHERE manifest_sha256=%s",
                (ref,),
            )
        expired = await mcp.call_tool(
            "read_evidence",
            {"evidence_ref": evidence, "cursor": cursor, "limit": 1},
        )
        assert (
            expired.structured_content
            == rest.get(path, params={"cursor": cursor, "limit": 1}).json()
        )
        invalid_cursor = rest.get(path, params={"cursor": cursor, "select": ["score"]})
        assert invalid_cursor.status_code == 422
        assert invalid_cursor.json()["error"]["code"] == "INVALID_INPUT"
        assert expired.structured_content["availability"] == "expired"
        assert (
            expired.structured_content["rows"] == []
            and not expired.structured_content["next_cursor"]
        )
    replay = rest.post("/api/experiments", json={**args, "request_id": "collect-again"}).json()
    assert replay["experiment_id"] != receipt["experiment_id"]
    assert_worker_succeeded(run_research_worker_once(settings))
    ref2 = rest.get(f"/api/experiments/{replay['experiment_id']}").json()["result_ref"]
    manifest2 = rest.get(f"/api/results/{ref2}").json()
    later = next(t for t in manifest2["tables"] if t["name"] == "factor_samples")
    assert later["availability"] == "available" and later["evidence_ref"] != evidence
    assert datetime.fromisoformat(later["expires_at"]) > deadline
    daily = rest.get(f"/api/results/{ref}/tables/factor_summary").json()
    assert [r["values"]["valid_sessions"] for r in daily["rows"]] == [5, 1, 0]


@pytest.mark.skipif(not core_environment_is_configured(), reason="requires isolated Core runtime")
@pytest.mark.parametrize("count", [12, 30])
def test_group_returns_and_rank_ic_have_separate_valid_days(tmp_path, count):
    settings = isolated_core_settings(tmp_path / "data")
    settings.data_mount.mkdir(parents=True)
    drop_product_schemas(settings)
    initialize_core(settings.database_url)
    try:
        market = momentum_market(count)
        for quote in market["prices"][21 * count :]:
            for f in ("open", "high", "close", "low"):
                quote[f + "_raw"] = "10.0000"
                quote[f + "_adj"] = "10.00000000"
            quote["pre_close_raw"] = "10.0000"
            quote["change_raw"] = "0.0000"
            quote["pct_change_raw"] = "0.000000"
        sessions = publish_current_data(settings, market=market)
        with TestClient(create_initialized_test_app(settings)) as rest:
            info = rest.get("/api/catalog/entries", params={"ids": "close"}).json()
            draft = momentum(info["catalog_ref"], info["data_ref"], sessions)
            task = draft["plan"]["task"]
            for names in [["quintile_returns"], ["quintile_returns", "mean_daily_rank_ic"]]:
                task["metrics"] = names
                args = {
                    "plan": draft["plan"],
                    "run": {**draft["context"]["run"], "evidence_level": "standard"},
                }
                receipt = rest.post(
                    "/api/experiments", json={**args, "request_id": f"metrics-{len(names)}"}
                ).json()
                assert_worker_succeeded(run_research_worker_once(settings))
                ref = rest.get(f"/api/experiments/{receipt['experiment_id']}").json()["result_ref"]
                tables = f"/api/results/{ref}/tables"
                manifest = rest.get(f"/api/results/{ref}").json()
                assert {m["key"]["id"] for m in manifest["metrics"]} == set(names)
                daily = rest.get(tables + "/factor_daily_stats").json()["rows"][0]["values"]
                if len(names) == 1:
                    assert "rank_ic" not in daily
                    invalid = rest.get(tables + "/factor_daily_stats", params={"select": "rank_ic"})
                    assert invalid.status_code == 422
                    assert invalid.json()["error"]["path"] == "/select/0"

                    async def reject_unpublished_metric():
                        async with _mcp_client(settings, tmp_path / "metric-projection.log") as mcp:
                            result = await mcp.call_tool(
                                "read_result",
                                {
                                    "result_ref": ref,
                                    "table": "factor_daily_stats",
                                    "select": ["rank_ic"],
                                },
                            )
                            assert result.is_error
                            assert result.structured_content["error"]["path"] == "/select/0"

                    anyio.run(reject_unpublished_metric)
                else:
                    assert daily["rank_ic"] is None
                    assert daily["reason"] == (
                        "sample_insufficient" if count < 30 else "constant_array"
                    )
                groups = rest.get(tables + "/factor_quantile_returns").json()["rows"][:5]
                if count == 30:
                    assert all(
                        r["values"]["mean_return"] == 0 and r["values"]["paired"] == 6
                        for r in groups
                    )
                else:
                    assert all(r["values"]["reason"] == "sample_insufficient" for r in groups)
                summaries = rest.get(tables + "/factor_summary").json()["rows"]
                assert {
                    r["values"]["metric_id"]: r["values"]["valid_sessions"] for r in summaries
                } == {metric: int(metric == "quintile_returns" and count == 30) for metric in names}
    finally:
        drop_product_schemas(settings)


@pytest.mark.skipif(not core_environment_is_configured(), reason="requires isolated Core runtime")
def test_forecast_and_published_factor_losses_on_forty_assets(tmp_path):
    settings = isolated_core_settings(tmp_path / "data")
    settings.data_mount.mkdir(parents=True)
    drop_product_schemas(settings)
    initialize_core(settings.database_url)
    days = _weekday_sessions(date(2025, 8, 4), 27)
    market = canonical_market(days, 40)
    ids = [row["instrument_id"] for row in market["instruments"]]
    for record in market["instruments"][:6]:
        record["listed_from"] = days[1]
    for pool in [market["base_pool"], *market["liquidity_universes"].values()]:
        pool[0]["instrument_ids"] = ids[6:]
    market["trading_states"] = [
        state for state in market["trading_states"]
        if state["session"] != days[0] or state["instrument_id"] not in ids[:6]
    ]
    missing = {(days[0], asset) for asset in ids[:10]} | {(days[1], asset) for asset in ids[12:]}
    for table in ("prices", "price_limits"):
        market[table] = [
            r for r in market[table] if (r["session"], r["instrument_id"]) not in missing
        ]
    for state in market["trading_states"]:
        if (state["session"], state["instrument_id"]) in missing:
            state["state"] = "full_session_suspension"
    # Increasing momentum ranks at the first decision match the five-session forward returns.
    for quote in market["prices"]:
        rank = ids.index(quote["instrument_id"]) + 1
        day = days.index(quote["session"])
        price = Decimal(10) + (Decimal(rank) / 100 if day in (20, 26) else 0)
        for field in ("open", "high", "low", "close"):
            quote[field + "_raw"] = f"{price:.4f}"
            quote[field + "_adj"] = f"{price:.8f}"
    try:
        publish_current_data(settings, market=market)
        with TestClient(create_initialized_test_app(settings)) as rest:
            anyio.run(_check_forty_assets, rest, settings, days, tmp_path)
    finally:
        drop_product_schemas(settings)


async def _check_forty_assets(rest, settings, days, tmp_path):
    import json

    cat = rest.get("/api/catalog/entries", params={"ids": "mean_daily_rank_ic"}).json()
    validation = momentum(cat["catalog_ref"], cat["data_ref"], days)
    validation["plan"]["task"]["label"]["holding_sessions"] = [1, 5]
    run = validation["context"]["run"]
    run.update(
        period={"decision_from": days[20], "decision_to": days[26]}, evidence_level="standard"
    )
    async with _mcp_client(settings, tmp_path / "forty-assets.log") as mcp:

        async def call(name, args):
            response = await mcp.call_tool(name, args)
            assert not response.is_error, response.structured_content
            return response.structured_content

        preview = await call("validate_plan", validation)
        assert rest.post("/api/research-plans/validate", json=validation).json() == preview
        assert preview["valid"] and preview["estimate"]["max_assets"] == 40
        assert preview["warmup_sessions"] == 20 and preview["estimate"]["sessions"] == 27
        assert rest.get("/api/experiments").json()["items"] == []
        receipt = await call(
            "run_experiment",
            {
                "request_id": "forty",
                "plan": validation["plan"],
                "run": run,
                "expected_compile_hash": preview["compile_hash"],
            },
        )
        assert_worker_succeeded(run_research_worker_once(settings))
        detail = rest.get("/api/experiments/" + receipt["experiment_id"]).json()
        assert detail["state"] == "succeeded", detail
        ref = detail["result_ref"]

        async def table(name, where, selection):
            args = {"result_ref": ref, "table": name, "where": where, "select": selection}
            mcp_read = await call("read_result", args)
            rest_read = rest.get(
                f"/api/results/{ref}/tables/{name}",
                params={
                    "where": json.dumps(where),
                    "select": selection,
                },
            )
            assert rest_read.json() == mcp_read
            return [r["values"] for r in mcp_read["rows"]]

        first_two = await table(
            "factor_daily_stats",
            {"session": {"gte": days[20], "lte": days[21]}, "horizon_sessions": 5},
            ["eligible", "scored", "labeled", "paired", "rank_ic"],
        )
        assert first_two == [
            {"eligible": 40, "scored": 30, "labeled": 40, "paired": 30, "rank_ic": 1},
            {"eligible": 40, "scored": 12, "labeled": 0, "paired": 0, "rank_ic": None},
        ]
        for day, expected in [
            (20, [("insufficient_history", 6), ("missing_price", 4)]),
            (21, [("missing_price", 28)]),
        ]:
            losses = await table(
                "factor_missing_counts",
                {"session": days[day], "stage": "score"},
                ["reason", "count", "horizon_sessions"],
            )
            assert [(r["reason"], r["count"], r["horizon_sessions"]) for r in losses] == [
                (reason, count, None) for reason, count in expected
            ]
        labels = await table(
            "factor_missing_counts",
            {"session": days[21], "stage": "label", "horizon_sessions": 5},
            ["reason", "count"],
        )
        assert labels == [{"reason": "unmatured", "count": 40}]
        metric_key = {**cat["items"][0]["detail"]["metric_key"], "horizon_sessions": 5}
        rank = await call("list_experiments", {"metric": {"key": metric_key}})
        assert rank["items"][0]["metrics"][0]["value"] == 1
        assert rank["items"][0]["result_ref"] == ref
