from copy import deepcopy
from decimal import Decimal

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
from test_research_plans import momentum

from thesistrace.entrypoints.runtime import core_environment_is_configured
from thesistrace.entrypoints.schema import initialize_core


@pytest.mark.skipif(not core_environment_is_configured(), reason="requires isolated Core runtime")
def test_signal_drives_direct_and_derived_portfolios_across_dates_and_snapshots(tmp_path):
    settings = isolated_core_settings(tmp_path / "data")
    settings.data_mount.mkdir(parents=True)
    drop_product_schemas(settings)
    initialize_core(settings.database_url)
    try:
        sessions = publish_current_data(settings, market=momentum_market())
        with TestClient(create_initialized_test_app(settings)) as rest:
            anyio.run(_compare, rest, settings, sessions, tmp_path)
    finally:
        drop_product_schemas(settings)


async def _compare(rest, settings, days, tmp_path):
    catalog = rest.get("/api/catalog/entries", params={"ids": "close"}).json()
    draft = momentum(catalog["catalog_ref"], catalog["data_ref"], days)
    async with _mcp_client(settings, tmp_path / "derived.log") as mcp:

        async def tool(name, args):
            response = await mcp.call_tool(name, args)
            assert not response.is_error, response.structured_content
            return response.structured_content

        async def execute(args, *, agent=False):
            if agent:
                receipt = await tool("run_experiment", args)
            else:
                response = rest.post("/api/experiments", json=args)
                assert response.status_code == 202, response.text
                receipt = response.json()
            assert_worker_succeeded(run_research_worker_once(settings))
            detail = await tool(
                "get_experiment", {"id": receipt["experiment_id"], "include_plan": True}
            )
            assert detail["state"] == "succeeded", detail
            return detail

        source = await execute(
            {"request_id": "eval", "plan": draft["plan"], "run": draft["context"]["run"]}
        )
        signal = source["signals"]["subject"]
        src_ref = source["result_ref"]
        with rest.app.state.core_runtime.database.transaction() as tx:
            tx.execute(
                "UPDATE publication.payload_retention SET "
                "published_at=published_at-interval '8 days', "
                "expires_at=expires_at-interval '8 days' WHERE manifest_sha256=%s",
                (src_ref,),
            )
        manifest = await tool("read_result", {"result_ref": src_ref})
        assert (
            next(t for t in manifest["tables"] if t["name"] == "factor_samples")["availability"]
            == "expired"
        )
        strategy = {
            "language_version": 1,
            "catalog_ref": catalog["catalog_ref"],
            "task": {
                "kind": "strategy_backtest",
                "strategy": {
                    "schedule": {
                        "at": "after_close",
                        "every_sessions": 10,
                        "anchor": "first_decision",
                    },
                    "policy": {
                        "kind": "top_k_equal_weight",
                        "score": {"signal_ref": signal},
                        "k": 10,
                        "tie_break": "asset_id",
                        "fee_budget": "within_target",
                    },
                    "execution": {
                        "at": "next_open",
                        "market_rules_ref": "cn_a_daily_lots_v1",
                        "cost_model_ref": "cn_a_commission_3bp_v1",
                    },
                },
            },
        }
        origin = {"kind": "experiment", "experiment_id": source["experiment_id"]}
        args = {
            "plan": strategy,
            "run": {
                "data_ref": catalog["data_ref"],
                "period": deepcopy(draft["context"]["run"]["period"]),
                "initial_state": {"kind": "cash", "currency": "CNY", "amount": "1000000.00"},
            },
        }

        async def portfolio(detail, expected_nav, winner, *, agent):
            ref = detail["result_ref"]
            manifest = await tool("read_result", {"result_ref": ref})
            assert manifest["account_snapshot"]["cash"] == "108732.70"
            holdings = await tool(
                "read_result",
                {"result_ref": ref, "table": "terminal_holdings", "select": ["asset", "shares"]},
            )
            expected = sorted([f"{i:06}.SZ" for i in [winner, *range(4, 12)]])
            assert sorted(r["values"]["asset"] for r in holdings["rows"]) == expected
            assert all(r["values"]["shares"] == 9900 for r in holdings["rows"])
            days = rest.get(
                f"/api/results/{ref}/tables/portfolio_daily_account",
                params={"select": ["net_asset_value"]},
            ).json()["rows"]
            assert days[-1]["values"]["net_asset_value"] == expected_nav
            evidence = next(
                t["evidence_ref"] for t in manifest["tables"] if t["name"] == "execution_events"
            )
            events = (
                await tool("read_evidence", {"evidence_ref": evidence})
                if agent
                else rest.get("/api/evidence/" + evidence).json()
            )
            assert any(
                r["values"]["asset"] == "000012.SZ" and r["values"]["reason"] == "buy_blocked"
                for r in events["rows"]
            )

        derived = await execute(
            {**args, "request_id": "derived", "derived_from": origin}, agent=True
        )
        direct = await execute({**args, "request_id": "direct"})
        assert derived["derived_from"] == origin and direct["derived_from"] is None
        assert direct["experiment_id"] != derived["experiment_id"] != source["experiment_id"]
        assert direct["plan_ref"] == derived["plan_ref"] != source["plan_ref"]
        assert derived["signals"]["selection"] == direct["signals"]["selection"] == signal
        await portfolio(derived, "1000722.70", 3, agent=False)
        await portfolio(direct, "1000722.70", 3, agent=True)
        short = deepcopy(args)
        short["run"]["period"]["decision_to"] = days[21]
        short["request_id"] = "short"
        await portfolio(await execute(short), "999732.70", 3, agent=False)
        short["run"]["period"]["observe_through"] = days[26] + "T15:00:00+08:00"
        conflict = rest.post("/api/experiments", json=short)
        assert conflict.status_code == 409
        await portfolio(
            await execute({**short, "request_id": "extended"}), "1000722.70", 3, agent=True
        )

        revised = momentum_market()
        quote = revised["prices"][0]
        for col in ("open", "high", "low", "close"):
            quote[col + "_raw"] = "9.0000"
            quote[col + "_adj"] = "9.00000000"
        quote["pre_close_raw"] = "9.0000"
        next_quote = revised["prices"][30]
        next_quote["pre_close_raw"] = "9.0000"
        delta = Decimal(next_quote["close_raw"]) - 9
        next_quote.update(change_raw=f"{delta:.4f}", pct_change_raw=f"{(delta / 9) * 100:.6f}")
        publish_current_data(settings, previous=catalog["data_ref"], market=revised)
        current = rest.get("/api/catalog/entries", params={"ids": "close"}).json()["data_ref"]
        assert current != catalog["data_ref"]
        rerun = await execute(
            {**args, "request_id": "new-snapshot", "run": {**args["run"], "data_ref": current}}
        )
        assert rerun["plan_ref"] == derived["plan_ref"] and rerun["signals"]["selection"] == signal
        await portfolio(rerun, "998742.70", 1, agent=False)
        assert (await tool("read_result", {"result_ref": src_ref, "table": "factor_summary"}))[
            "rows"
        ]
        wrong = deepcopy(args)
        wrong["plan"]["task"]["strategy"]["policy"]["score"] = {"signal_ref": src_ref}
        bad = rest.post("/api/experiments", json={**wrong, "request_id": "wrong-kind"}).json()
        assert "REF_KIND_MISMATCH" in str(bad), bad
        changed = deepcopy(draft["plan"]["task"]["signal"])
        changed["expression"] = "rank(pct_change(close, 10))"
        wrong["plan"]["task"]["strategy"]["policy"]["score"] = changed
        revised_signal = await execute({**wrong, "request_id": "changed-formula"})
        assert revised_signal["signals"]["selection"] != signal


@pytest.mark.skipif(not core_environment_is_configured(), reason="requires isolated Core runtime")
def test_ranked_targets_settle_only_observed_opens(tmp_path):
    settings = isolated_core_settings(tmp_path / "data")
    settings.data_mount.mkdir(parents=True)
    drop_product_schemas(settings)
    initialize_core(settings.database_url)
    try:
        market = momentum_market()
        days = publish_current_data(settings, market=market)
        with TestClient(create_initialized_test_app(settings)) as rest:
            first = rest.get("/api/catalog/entries", params={"ids": "close"}).json()
            signal = momentum(first["catalog_ref"], first["data_ref"], days)["plan"]["task"][
                "signal"
            ]
            plan = {
                "language_version": 1,
                "catalog_ref": first["catalog_ref"],
                "task": {
                    "kind": "strategy_backtest",
                    "strategy": {
                        "schedule": {
                            "at": "after_close",
                            "every_sessions": 10,
                            "anchor": "first_decision",
                        },
                        "policy": {
                            "kind": "top_k_equal_weight",
                            "k": 2,
                            "score": signal,
                            "tie_break": "asset_id",
                            "fee_budget": "within_target",
                        },
                        "execution": {
                            "at": "next_open",
                            "market_rules_ref": "cn_a_daily_lots_v1",
                            "cost_model_ref": "cn_a_commission_3bp_v1",
                        },
                    },
                },
            }
            known = first["data_ref"]
            for clock in ("unknown", "09:30", "10:30"):
                if clock == "09:30":
                    market["first_trades"] = [
                        {
                            "instrument_id": "equity:000011.SZ",
                            "session": days[21],
                            "first_trade_at": days[21] + "T10:30:00+08:00",
                        },
                        {
                            "instrument_id": "equity:000012.SZ",
                            "session": days[21],
                            "first_trade_at": days[21] + "T09:30:00+08:00",
                        },
                    ]
                    publish_current_data(settings, market=market, previous=known)
                    known = rest.get("/api/catalog/entries", params={"ids": "close"}).json()[
                        "data_ref"
                    ]
                at = "09:30" if clock == "unknown" else clock
                args = {
                    "request_id": "timing-" + clock.replace(":", ""),
                    "plan": plan,
                    "run": {
                        "data_ref": known,
                        "initial_state": {"kind": "cash", "amount": "10000.00", "currency": "CNY"},
                        "period": {
                            "decision_from": days[20],
                            "decision_to": days[20],
                            "observe_through": days[21] + "T" + at + ":00+08:00",
                        },
                    },
                }
                submitted = rest.post("/api/experiments", json=args)
                assert submitted.status_code == 202, submitted.text
                assert_worker_succeeded(run_research_worker_once(settings))
                detail = rest.get("/api/experiments/" + submitted.json()["experiment_id"]).json()
                if clock == "unknown":
                    assert detail["state"] == "failed" and detail["result_ref"] is None
                    assert detail["error"]["issues"][0]["code"] == "OPEN_TIME_UNVERIFIABLE", detail
                    continue
                assert detail["state"] == "succeeded", detail
                manifest = rest.get("/api/results/" + detail["result_ref"]).json()
                assert manifest["last_valued_at"][:10] == days[20]
                ref = next(
                    t["evidence_ref"] for t in manifest["tables"] if t["name"] == "execution_events"
                )
                events = [r["values"] for r in rest.get("/api/evidence/" + ref).json()["rows"]]
                assert any(r["reason"] == "buy_blocked" for r in events)
                assert any(
                    r["asset"] == "000011.SZ"
                    and r["event_kind"] == ("pending_at_cutoff" if clock == "09:30" else "filled")
                    for r in events
                )
                assert manifest["account_snapshot"]["cash"] == (
                    "10000.00" if clock == "09:30" else "5998.80"
                )
    finally:
        drop_product_schemas(settings)


@pytest.mark.skipif(not core_environment_is_configured(), reason="requires isolated Core runtime")
def test_later_sale_yields_a_pending_rebalance_before_cash_is_known(tmp_path):
    settings = isolated_core_settings(tmp_path / "data")
    settings.data_mount.mkdir(parents=True)
    drop_product_schemas(settings)
    initialize_core(settings.database_url)
    try:
        market = momentum_market()
        days = market["research_calendar"]
        for index, value in [(21 * 30 + 1, "11"), (22 * 30, "10"), (22 * 30 + 1, "10")]:
            quote = market["prices"][index]
            for field in ("open", "high", "low", "close"):
                quote[field + "_raw"] = f"{Decimal(value):.4f}"
                quote[field + "_adj"] = f"{Decimal(value):.8f}"
        market["first_trades"] = [
            {
                "session": days[22],
                "instrument_id": "equity:000001.SZ",
                "first_trade_at": days[22] + "T10:30:00+08:00",
            },
            {
                "session": days[22],
                "instrument_id": "equity:000002.SZ",
                "first_trade_at": days[22] + "T09:30:00+08:00",
            },
        ]
        publish_current_data(settings, market=market)
        with TestClient(create_initialized_test_app(settings)) as rest:
            catalog = rest.get("/api/catalog/entries", params={"ids": "close"}).json()
            signal = momentum(catalog["catalog_ref"], catalog["data_ref"], days)["plan"]["task"][
                "signal"
            ]
            signal["expression"] = "rank(close)"
            args = {
                "plan": {
                    "language_version": 1,
                    "catalog_ref": catalog["catalog_ref"],
                    "task": {
                        "kind": "strategy_backtest",
                        "strategy": {
                            "schedule": {
                                "at": "after_close",
                                "every_sessions": 1,
                                "anchor": "first_decision",
                            },
                            "policy": {
                                "kind": "top_k_equal_weight",
                                "score": signal,
                                "k": 1,
                                "tie_break": "asset_id",
                                "fee_budget": "within_target",
                            },
                            "execution": {
                                "at": "next_open",
                                "market_rules_ref": "cn_a_daily_lots_v1",
                                "cost_model_ref": "cn_a_commission_3bp_v1",
                            },
                        },
                    },
                },
                "run": {
                    "initial_state": {"kind": "cash", "amount": "5000.00", "currency": "CNY"},
                    "data_ref": catalog["data_ref"],
                    "period": {"decision_from": days[20], "decision_to": days[21]},
                },
            }
            for clock in ("09:29", "09:30", "10:30"):
                args["run"]["period"]["observe_through"] = days[22] + "T" + clock + ":00+08:00"
                args["request_id"] = "stage-" + clock.replace(":", "")
                receipt = rest.post("/api/experiments", json=args)
                assert receipt.status_code == 202, receipt.text
                assert_worker_succeeded(run_research_worker_once(settings))
                detail = rest.get("/api/experiments/" + receipt.json()["experiment_id"]).json()
                assert detail["state"] == "succeeded", detail
                report = rest.get("/api/results/" + detail["result_ref"]).json()
                uri = "/api/results/" + detail["result_ref"] + "/tables/"
                held = rest.get(uri + "terminal_holdings").json()["rows"][0]["values"]
                totals = rest.get(
                    uri + "portfolio_summary", params={"select": ["metric_id", "value"]}
                ).json()["rows"]
                turnover = next(
                    row["values"]["value"]
                    for row in totals
                    if row["values"]["metric_id"] == "turnover"
                )
                events_ref = next(
                    t["evidence_ref"] for t in report["tables"] if t["name"] == "execution_events"
                )
                events = [
                    r["values"] for r in rest.get("/api/evidence/" + events_ref).json()["rows"]
                ]
                if clock == "10:30":
                    assert held["asset"] == "000002.SZ" and held["shares"] == 400
                    assert any(
                        r["session"] == days[22] and r["event_kind"] == "filled" for r in events
                    )
                else:
                    assert report["account_snapshot"]["as_of"][:10] == days[21]
                    assert held["asset"] == "000001.SZ" and held["sellable_shares"] == 0
                    assert {
                        r["asset"] for r in events if r["event_kind"] == "pending_at_cutoff"
                    } == {"000001.SZ", "000002.SZ"}
                    if clock == "09:29":
                        before = turnover
                    else:
                        assert turnover == before
    finally:
        drop_product_schemas(settings)
