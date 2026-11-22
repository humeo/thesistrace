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
