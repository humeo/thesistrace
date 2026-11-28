from decimal import Decimal
from itertools import product

import anyio
import pytest
from core_runtime import create_initialized_test_app, drop_product_schemas, isolated_core_settings
from fastapi.testclient import TestClient
from mcp_stdio_fixture import _mcp_client
from research_agent_mcp_runtime import (
    publish_current_data,
    publish_next_core_research_run,
)
from test_momentum_research import momentum_market
from test_policy_backtest import monthly_cash
from test_research_plans import momentum

from thesistrace.entrypoints.runtime import core_environment_is_configured
from thesistrace.entrypoints.schema import initialize_core


def rotation_market(case, reverse):
    market = momentum_market()
    score = {
        "weights": (19, 20),
        "stage": (20, 0),
        "blocked": (20, 0),
        "priority": (10, 20),
        "tie": (20, 20),
    }[case]
    previous = {}
    for i, row in enumerate(market["prices"]):
        day, stock = divmod(i, 30)
        opening = closing = Decimal(10)
        if day <= 1 and stock < 2:
            opening = closing = (10 / (1 + Decimal(score[stock]) / 100)).quantize(Decimal(".0001"))
        if day == 21 and stock == 0 and case == "weights":
            opening, closing = Decimal("10.5"), Decimal(11)
        if day == 21 and stock == 1 and case in {"stage", "blocked"}:
            closing = Decimal(11)
        for field, value in (
            ("open", opening),
            ("close", closing),
            ("high", max(opening, closing)),
            ("low", min(opening, closing)),
        ):
            row[field + "_raw"] = f"{value:.4f}"
            row[field + "_adj"] = f"{value:.8f}"
        prior = previous.get(stock, closing)
        row.update(
            pre_close_raw=f"{prior:.4f}",
            change_raw=f"{closing - prior:.4f}",
            pct_change_raw=f"{(closing / prior - 1) * 100:.6f}",
        )
        previous[stock] = closing
        limit = market["price_limits"][i]
        prohibited = (stock == 2 and case in {"priority", "tie"}) or (
            stock == 1 and case == "blocked"
        )
        limit.update(upper="30.0000", lower="4.0000")
        if day == 21 and prohibited:
            limit["lower"] = "10.0000"
    if reverse:
        market["prices"].reverse()
        market["price_limits"].reverse()
    return market


@pytest.mark.skipif(not core_environment_is_configured(), reason="requires isolated Core runtime")
@pytest.mark.parametrize(
    ("case", "reverse"),
    [
        ("weights", False),
        ("stage", False),
        ("blocked", False),
        ("priority", False),
        ("priority", True),
        ("tie", False),
        ("tie", True),
    ],
)
def test_sells_finance_frozen_ranked_targets_at_each_daily_phase(tmp_path, case, reverse):
    settings = isolated_core_settings(tmp_path / "data")
    settings.data_mount.mkdir(parents=True)
    drop_product_schemas(settings)
    initialize_core(settings.database_url)
    try:
        days = publish_current_data(settings, market=rotation_market(case, reverse))
        with TestClient(create_initialized_test_app(settings)) as rest:
            anyio.run(_verify_rotation, rest, settings, days, case, tmp_path)
    finally:
        drop_product_schemas(settings)


async def _verify_rotation(rest, settings, days, case, tmp_path):
    cat = rest.get("/api/catalog/entries", params={"ids": "close"}).json()
    priority = case in {"priority", "tie"}
    stock, shares, reserve = (
        ("000001.SZ", 10000, 0)
        if case == "weights"
        else ("000003.SZ", 100, 1000)
        if priority
        else ("000002.SZ", 200, 0)
    )
    seed = monthly_cash(cat, days)
    seed["run"]["period"] = {"decision_from": days[17], "decision_to": days[19]}
    seed["run"]["initial_state"]["amount"] = f"{shares * 10 + reserve:.2f}"
    strategy = seed["plan"]["task"]["strategy"]
    strategy["schedule"] = {"at": "after_close", "every_sessions": 10, "anchor": "first_decision"}
    strategy["execution"]["cost_model_ref"] = "zero_costs_v1"
    strategy["policy"].update(asset=stock, amount=f"{shares * 10:.2f}")
    seed_receipt = rest.post("/api/experiments", json=seed)
    assert seed_receipt.status_code == 202, seed_receipt.text
    publish_next_core_research_run(settings)
    detail = rest.get("/api/experiments/" + seed_receipt.json()["experiment_id"]).json()
    assert detail["state"] == "succeeded", detail
    account = rest.get("/api/results/" + detail["result_ref"]).json()["account_snapshot"]
    assert account["cash"] == f"{reserve:.2f}"
    run = {
        "period": {
            "decision_from": days[20],
            "decision_to": days[20],
            "observe_through": days[21] + "T15:00:00+08:00",
        },
        "initial_state": {"kind": "snapshot", "account_ref": account["account_ref"]},
    }
    plan = monthly_cash(cat, days)["plan"]
    strategy = plan["task"]["strategy"]
    strategy["execution"]["cost_model_ref"] = (
        "cn_a_commission_3bp_v1" if case in {"stage", "blocked"} else "zero_costs_v1"
    )
    signal = momentum(cat["catalog_ref"], days)["plan"]["task"]["signal"]
    strategy["policy"] = {
        "kind": "top_k_equal_weight",
        "score": signal,
        "k": 2 if priority else 1,
        "tie_break": "asset_id",
        "fee_budget": "within_target",
    }
    async with _mcp_client(settings, tmp_path / "rotation.stderr.log") as mcp:

        async def call(tool, args):
            value = await mcp.call_tool(tool, args)
            assert not value.is_error, value.structured_content
            return value.structured_content

        for phase, transport in product(("next_open", "next_close"), ("mcp", "rest")):
            opening = phase == "next_open"
            strategy["execution"]["at"] = phase
            args = {"plan": plan, "run": run, "request_id": f"{phase}-{transport}"}
            receipt = (
                await call("run_experiment", args)
                if transport == "mcp"
                else rest.post("/api/experiments", json=args).json()
            )
            publish_next_core_research_run(settings)
            result = await call("get_experiment", {"id": receipt["experiment_id"]})
            assert result == rest.get("/api/experiments/" + receipt["experiment_id"]).json()
            assert result["state"] == "succeeded", result
            ref = result["result_ref"]
            if case == "weights":
                holdings = {"000002.SZ": 10500 if opening else 11000}
                cash, nav = "0.00", "105000.00" if opening else "110000.00"
            elif case == "stage":
                holdings = {"000001.SZ": 100 if opening else 200}
                cash, nav = ("999.10", "1999.10") if opening else ("198.74", "2198.74")
            elif case == "blocked":
                if opening:
                    holdings, cash, nav = {"000002.SZ": 200}, "0.00", "2200.00"
                else:
                    holdings, cash, nav = {"000001.SZ": 200}, "198.74", "2198.74"
            else:
                winner = "000001.SZ" if case == "tie" else "000002.SZ"
                holdings, cash, nav = {winner: 100, "000003.SZ": 100}, "0.00", "2000.00"
            for table, columns in [
                ("terminal_holdings", ["asset", "shares", "sellable_shares", "close_value"]),
                ("portfolio_return_curve", ["session", "strategy_return"]),
            ]:
                page = await call(
                    "read_result", {"result_ref": ref, "table": table, "select": columns}
                )
                assert (
                    page
                    == rest.get(
                        f"/api/results/{ref}/tables/{table}", params={"select": columns}
                    ).json()
                )
                values = [r["values"] for r in page["rows"]]
                if table == "terminal_holdings":
                    expected = []
                    for asset, quantity in sorted(holdings.items()):
                        price = 11 if case == "blocked" and opening and asset == stock else 10
                        expected.append(
                            {
                                "asset": asset,
                                "shares": quantity,
                                "sellable_shares": quantity if asset == stock else 0,
                                "close_value": f"{quantity * price:.2f}",
                            }
                        )
                    assert values == expected
                else:
                    fee = "0.00"
                    if case == "stage" or (case == "blocked" and not opening):
                        fee = "0.90" if opening else "1.26"
                    assert [row["session"] for row in values] == [days[20], days[21]]
                    base = Decimal(shares * 10 + reserve)
                    assert values[-1]["strategy_return"] == pytest.approx(
                        float(Decimal(nav) / base - 1), rel=0, abs=1e-12,
                    )
                    manifest = await call("read_result", {"result_ref": ref})
                    assert manifest["closing_valuation"] == {
                        "cash": cash, "net_asset_value": nav,
                        "positions_value": f"{Decimal(nav) - Decimal(cash):.2f}",
                    }
                    totals = await call(
                        "read_result",
                        {"result_ref": ref, "table": "portfolio_summary",
                         "select": ["metric_id", "value"]},
                    )
                    metrics = {
                        row["values"]["metric_id"]: row["values"]["value"] for row in totals["rows"]
                    }
                    assert metrics["total_fees"] == pytest.approx(float(fee))
