from copy import deepcopy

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

DIRECT = """from decimal import Decimal
from quantgrove import target_weights

def decide(data, account, state):
    stock = data.candidates[0]
    history = data.history("price.close.adjusted", 1, instruments=[stock])
    if history.sessions[-1] != data.session:
        raise ValueError("history ends on the wrong date")
    if account.positions and data.session == "2025-09-02":
        position = account.positions[0]
        if Decimal(position["last_adjusted_price"]) != 10:
            raise ValueError("Position Open mark must equal 10")
        if Decimal(position["last_close_adjusted_price"]) != Decimal("10.50"):
            raise ValueError("Position Close mark must equal 10.50")
        opened = Decimal(account.post_open_net_nav_cny)
        closed = Decimal(account.close_risk_nav_cny)
        if opened != Decimal("4999.7") or closed != Decimal("5049.7"):
            raise ValueError("Opening and closing account observations differ")
    return target_weights({stock: 0.25}) if not account.positions else None
"""
RISK = """from quantgrove import replace, target_weights

def decide(data, account, state):
    scores = data.framework["signals"]
    if not scores:
        return None
    stock = max(scores, key=lambda item: item["value"])["instrument_id"]
    return replace(target_weights({stock: 0.25}))
"""


@pytest.mark.skipif(not core_environment_is_configured(), reason="requires isolated Core runtime")
def test_direct_and_four_step_programs_share_the_daily_account(tmp_path):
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
        market["first_trades"].append(
            {
                "session": "2025-09-02",
                "instrument_id": "equity:000013.SZ",
                "first_trade_at": "2025-09-02T10:30:00+08:00",
            }
        )
        quote = market["prices"][21 * 30]
        for field in ("close", "high"):
            quote[field + "_raw"] = "10.5000"
            quote[field + "_adj"] = "10.50000000"
        days = publish_current_data(settings, market=market)
        with TestClient(create_initialized_test_app(settings)) as rest:
            anyio.run(_programs, rest, settings, days, tmp_path)
    finally:
        drop_product_schemas(settings)


async def _programs(rest, settings, days, tmp_path):
    async with _mcp_client(settings, tmp_path / "programs.log") as mcp:

        async def call(name, args):
            out = await mcp.call_tool(name, args)
            assert not out.is_error, out.structured_content
            return out.structured_content

        ids = [
            "python.daily",
            "sdk.python.daily",
            "universe.all",
            "alpha.named",
            "portfolio.top_k",
            "risk.pass",
        ]
        catalog = await call("lookup_catalog", {"ids": ids})
        assert catalog == rest.get("/api/catalog/entries", params={"ids": ids}).json()
        definitions = {r["id"]: r["detail"] for r in catalog["items"]}
        runtime = definitions["python.daily"]["definition_ref"]
        assert definitions["python.daily"]["authoring_reference_id"] == "sdk.python.daily"
        assert definitions["sdk.python.daily"]["examples"]
        policy = {
            "kind": "direct_python",
            "universe_ref": "top300",
            "program": {"runtime_ref": runtime, "source": DIRECT},
        }
        incomplete = {"task": {"strategy": {"policy": {"program": {"runtime_ref": "absent"}}}}}
        draft = await call("validate_plan", {"plan": incomplete, "context": {"mode": "draft"}})
        assert draft["issues"][0]["path"] == "/plan/task/strategy/policy/program/runtime_ref"
        args = monthly_cash(catalog, days)
        args["plan"]["task"]["strategy"]["policy"] = policy
        args["plan"]["task"]["strategy"]["schedule"] = {
            "at": "after_close",
            "rule": "every_session",
        }
        args["run"]["initial_state"]["amount"] = "5000.00"

        async def execute(plan, key):
            payload = {**args, "plan": plan, "request_id": key}
            accepted = rest.post("/api/experiments", json=payload)
            assert accepted.status_code == 202, accepted.text
            publish_next_core_research_run(settings)
            detail = await call("get_experiment", {"id": accepted.json()["experiment_id"]})
            assert detail["state"] == "succeeded", detail
            manifest = await call("read_result", {"result_ref": detail["result_ref"]})
            holdings = rest.get(
                "/api/results/" + detail["result_ref"] + "/tables/terminal_holdings"
            ).json()
            return detail, manifest, [r["values"] for r in holdings["rows"]]

        detail, manifest, rows = await execute(args["plan"], "direct-python")
        assert manifest["account_snapshot"]["cash"] == "3999.70"
        assert len(rows) == 1 and rows[0]["shares"] == 100
        assert not detail["signals"]

        at_close = deepcopy(args["plan"])
        at_close["task"]["strategy"]["execution"]["at"] = "next_close"
        # The close-time purchase has no opening holding. Fees affect the closing account.
        source = at_close["task"]["strategy"]["policy"]["program"]
        source["source"] = (
            source["source"].replace('"4999.7"', '"5000"').replace('"5049.7"', '"4999.68"')
        )
        _, close_report, close_positions = await execute(at_close, "close-python")
        assert close_positions[0]["shares"] == 100
        assert close_report["account_snapshot"]["cash"] == "3949.68"

        original_period = args["run"]["period"]
        for clock, expected_cash in [("09:30", "5000.00"), ("10:30", "3999.70")]:
            args["run"]["period"] = {
                "decision_from": days[20],
                "decision_to": days[20],
                "observe_through": days[21] + "T" + clock + ":00+08:00",
            }
            _, timed, _ = await execute(args["plan"], "program-" + clock.replace(":", ""))
            assert timed["account_snapshot"]["cash"] == expected_cash
            assert timed["last_valued_at"][:10] == days[20]
        unknown = deepcopy(args)
        unknown["plan"]["task"]["strategy"]["policy"]["program"]["source"] = DIRECT.replace(
            "data.candidates[0]", "data.candidates[1]"
        )
        accepted = rest.post("/api/experiments", json={**unknown, "request_id": "unknown-dynamic"})
        assert accepted.status_code == 202, accepted.text
        publish_next_core_research_run(settings)
        failed = await call("get_experiment", {"id": accepted.json()["experiment_id"]})
        assert failed["state"] == "failed" and failed["result_ref"] is None
        assert failed["error"]["issues"][0]["code"] == "OPEN_TIME_UNVERIFIABLE"
        args["run"]["period"] = original_period

        def registered(key, params):
            return {
                "kind": "registered",
                "module_ref": definitions[key]["definition_ref"],
                "params": params,
            }

        framework = deepcopy(args["plan"])
        signal = momentum(catalog["catalog_ref"], days)["plan"]["task"][
            "signal"
        ]
        # The strongest momentum security is blocked on day two. Reverse the formula to
        # give the risk module a tradable stock; this also exercises a named module input.
        signal["expression"] = "-rank(pct_change(close, 20))"
        modules = {
            "universe_selection": registered("universe.all", {}),
            "alpha": registered("alpha.named", {"signal": "mom"}),
            "portfolio_construction": registered("portfolio.top_k", {"k": 10}),
            "risk_management": {
                "kind": "python",
                "program": {"runtime_ref": runtime, "source": RISK},
            },
        }
        framework["task"]["strategy"]["policy"] = {
            "kind": "framework",
            "universe_ref": "top300",
            "signals": {"mom": signal},
            "modules": modules,
        }
        d, manifest, rows = await execute(framework, "framework")
        assert d["signals"]["mom"] and manifest["account_snapshot"]["cash"] == "3999.70"
        assert len(rows) == 1 and rows[0]["shares"] == 100
        detail_ref = d["result_ref"]
        daily = {
            "result_ref": detail_ref,
            "table": "portfolio_return_curve",
            "select": ["session", "strategy_return"],
        }
        days_table = await call("read_result", daily)
        assert (
            days_table
            == rest.get(
                f"/api/results/{detail_ref}/tables/portfolio_return_curve",
                params={"select": daily["select"]},
            ).json()
        )
        assert manifest["closing_valuation"]["net_asset_value"] == "4999.70"
        assert days_table["rows"][-1]["values"]["strategy_return"] == pytest.approx(
            4999.7 / 5000 - 1
        )
        events_ref = next(
            item["evidence_ref"]
            for item in manifest["tables"]
            if item["name"] == "execution_events"
        )
        event_args = {
            "evidence_ref": events_ref,
            "select": ["asset", "filled_shares"],
            "where": {"event_kind": "filled"},
        }
        events = await call("read_evidence", event_args)
        assert [row["values"] for row in events["rows"]] == [
            {"asset": "000013.SZ", "filled_shares": 100}
        ]
        close_framework = deepcopy(framework)
        close_strategy = close_framework["task"]["strategy"]
        close_strategy["execution"]["at"] = "next_close"
        guard = (
            '    if data.framework["proposal"]["execution"] != "next_research_session_close":\n'
            '        raise ValueError("wrong phase")\n'
        )
        close_strategy["policy"]["modules"]["risk_management"]["program"]["source"] = RISK.replace(
            "    scores =", guard + "    scores ="
        )
        _, m_close, _ = await execute(close_framework, "close-framework")
        assert m_close["account_snapshot"]["cash"] == "3999.70"
        args["run"]["period"] = {
            "decision_from": days[20],
            "decision_to": days[20],
            "observe_through": days[21] + "T10:30:00+08:00",
        }
        _, intraday, _ = await execute(framework, "framework-partial")
        assert intraday["account_snapshot"]["cash"] == "3999.70"
        args["run"]["period"] = original_period
        d2, m2, rows2 = await execute({"plan_ref": d["plan_ref"]}, "replay")
        assert d2["plan_ref"] == d["plan_ref"] and rows2 == rows
        assert m2["account_snapshot"]["cash"] == manifest["account_snapshot"]["cash"]
        for slot, replacement in [
            ("universe_selection", registered("portfolio.top_k", {"k": 10})),
            ("portfolio_construction", registered("portfolio.top_k", {"k": "10"})),
            ("alpha", registered("alpha.named", {"signal": "missing"})),
            (
                "risk_management",
                {"kind": "python", "program": {"runtime_ref": "none", "source": RISK}},
            ),
            (
                "risk_management",
                {"kind": "python", "program": {"runtime_ref": runtime, "source": "def f(:"}},
            ),
        ]:
            invalid = deepcopy(framework)
            invalid["task"]["strategy"]["policy"]["modules"][slot] = replacement
            preview = await call(
                "validate_plan",
                {"plan": invalid, "context": {"mode": "historical", "run": args["run"]}},
            )
            assert not preview["valid"] and slot in preview["issues"][0]["path"]
            draft = await call("validate_plan", {"plan": invalid, "context": {"mode": "draft"}})
            assert not draft["valid"] and draft["issues"][0]["path"] == preview["issues"][0]["path"]
            refused = rest.post(
                "/api/experiments", json={**args, "request_id": "bad-program", "plan": invalid}
            )
            assert (
                refused.status_code == 422
                and refused.json()["error"]["issues"][0]["path"] == preview["issues"][0]["path"]
            )
