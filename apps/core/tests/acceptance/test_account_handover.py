from copy import deepcopy
from decimal import Decimal

import anyio
import pytest
from core_runtime import create_initialized_test_app, drop_product_schemas, isolated_core_settings
from fastapi.testclient import TestClient
from research_agent_mcp_runtime import (
    assert_worker_succeeded,
    omit_market_session,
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
    if data.session == "2025-09-04":
        return target_weights({})
    return None
"""


def _execution_evidence(manifest):
    return next(t["evidence_ref"] for t in manifest["tables"] if t["name"] == "execution_events")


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
    source["run"]["period"]["decision_to"] = days[23]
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
    assert origin["account_snapshot"]["as_of"] == days[23] + "T15:00:00+08:00"
    assert origin["account_snapshot"]["cash"] == "0.00"
    events = rest.get("/api/evidence/" + _execution_evidence(origin)).json()["rows"]
    assert any(row["values"]["event_kind"] == "pending_at_cutoff" for row in events)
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

        async def run_and_read(command):
            context = {"mode": "historical", "run": command["run"]}
            validation = {"plan": command["plan"], "context": context}
            preview = await call("validate_plan", validation)
            assert preview["valid"], preview
            assert rest.post("/api/research-plans/validate", json=validation).json() == preview
            command["expected_compile_hash"] = preview["compile_hash"]
            receipt = await call("run_experiment", command)
            assert_worker_succeeded(run_research_worker_once(settings))
            detail = rest.get("/api/experiments/" + receipt["experiment_id"]).json()
            assert detail["state"] == "succeeded", detail
            ref = detail["result_ref"]
            manifest = await call("read_result", {"result_ref": ref})
            assert manifest == rest.get("/api/results/" + ref).json()
            return ref, manifest

        skipped = deepcopy(target)
        skipped["request_id"] = "cannot-skip-friday"
        skipped["run"]["period"] = {"decision_from": days[25], "decision_to": days[25]}
        await _assert_rejected_run(rest, mcp, skipped)
        await _check_hold_interval(run_and_read, rest, mcp, source, target, days)
        ref, manifest = await run_and_read(target)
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
        evidence = _execution_evidence(manifest)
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
        suspended = momentum_market()
        for day in (23, 24):
            _suspend_first_stock(suspended, days[day])
        publish_current_data(settings, market=suspended, previous=cat["data_ref"])
        suspension_data = rest.get("/api/catalog/entries", params={"ids": "close"}).json()[
            "data_ref"
        ]
        seed = deepcopy(source)
        seed["request_id"] = "settle-while-suspended"
        seed["run"]["data_ref"] = suspension_data
        seed["run"]["period"]["decision_to"] = days[24]
        _, settled = await run_and_read(seed)
        assert settled["account_snapshot"]["as_of"] == days[24] + "T15:00:00+08:00"
        corrected = suspended["prices"][22 * 30]
        for field in ("open", "high", "low", "close"):
            corrected[field + "_raw"] = "9.8500"
            corrected[field + "_adj"] = "9.85000000"
        publish_current_data(settings, market=suspended, previous=suspension_data)
        revised = rest.get("/api/catalog/entries", params={"ids": "close"}).json()["data_ref"]
        carried = deepcopy(target)
        carried.update(request_id="account-baseline-suspended")
        carried["run"].update(
            data_ref=revised, period={"decision_from": days[25], "decision_to": days[25]},
            initial_state={
                "kind": "snapshot", "account_ref": settled["account_snapshot"]["account_ref"],
            },
        )
        carried_ref, carried_report = await run_and_read(carried)
        # The target corrected the last close from 9.90 to 9.85, then recorded two suspensions.
        assert carried_report["return_baseline"] == {
            "as_of": days[24] + "T15:00:00+08:00", "net_asset_value": "985.00",
        }
        daily = await call("read_result", {
            "result_ref": carried_ref, "table": "portfolio_daily_account",
            "select": ["net_asset_value"],
        })
        assert rest.get(f"/api/results/{carried_ref}/tables/portfolio_daily_account",
                        params={"select": ["net_asset_value"]}).json() == daily
        assert [r["values"]["net_asset_value"] for r in daily["rows"]] == ["960.00"]

        # Day 24 is still a verified suspension; day 23 now has an unexplained gap.
        for row in suspended["trading_states"]:
            if (row["session"], row["instrument_id"]) == (days[23], "equity:000001.SZ"):
                row["state"] = "data_unavailable"
        publish_current_data(settings, market=suspended, previous=revised)
        newer = rest.get("/api/catalog/entries", params={"ids": "close"}).json()
        no_close = deepcopy(carried)
        no_close["run"]["data_ref"] = newer["data_ref"]
        no_close["request_id"] = "account-missing-close"
        await _assert_rejected_run(rest, mcp, no_close)
        with rest.app.state.core_runtime.database.transaction() as tx:
            tx.execute("UPDATE research_runs.runs SET result_provenance='{}'::jsonb WHERE id=%s",
                       (submitted.json()["experiment_id"],))
        damaged = {**target, "request_id":"damaged-account"}
        assert rest.post("/api/experiments", json=damaged).status_code == 503
        refused = await mcp.call_tool("validate_plan", {
            "plan": target["plan"], "context": {"mode": "historical", "run": target["run"]},
        })
        assert refused.is_error
        assert refused.structured_content["error"]["code"] == "TEMPORARILY_UNAVAILABLE"



async def _check_hold_interval(run_and_read, rest, mcp, source, target, days):
    hold = deepcopy(source)
    hold["request_id"] = "hold-friday-and-monday"
    hold["plan"]["task"]["strategy"]["policy"]["program"]["source"] = (
        "def decide(data, account, state):\n    return None\n"
    )
    hold["run"].update(
        period={"decision_from": days[24], "decision_to": days[25]},
        initial_state=target["run"]["initial_state"],
    )
    ref, report = await run_and_read(hold)
    assert report["return_baseline"]["net_asset_value"] == "1100.00"
    assert report["account_snapshot"]["as_of"] == days[25] + "T15:00:00+08:00"
    assert report["account_snapshot"]["cash"] == "0.00"
    fields = ["session", "cash", "net_asset_value", "fees"]
    daily = await mcp.call_tool(
        "read_result", {"result_ref": ref, "table": "portfolio_daily_account", "select": fields}
    )
    assert daily.structured_content == rest.get(
        f"/api/results/{ref}/tables/portfolio_daily_account", params={"select": fields}
    ).json()
    assert [r["values"] for r in daily.structured_content["rows"]] == [
        {"session": days[24], "cash": "0.00", "net_asset_value": "1200.00", "fees": "0.00"},
        {"session": days[25], "cash": "0.00", "net_asset_value": "960.00", "fees": "0.00"},
    ]
    events = rest.get("/api/evidence/" + _execution_evidence(report)).json()
    assert events["availability"] == "available" and events["rows"] == []
    shares = rest.get(
        f"/api/results/{ref}/tables/terminal_holdings", params={"select": ["shares"]}
    )
    assert [r["values"]["shares"] for r in shares.json()["rows"]] == [100]

    next_strategy = deepcopy(target)
    next_strategy["request_id"] = "take-over-after-hold"
    next_strategy["run"].update(
        period={"decision_from": days[26], "decision_to": days[26]},
        initial_state={"kind": "snapshot",
                       "account_ref": report["account_snapshot"]["account_ref"]},
    )
    ref, result = await run_and_read(next_strategy)
    assert result["return_baseline"] == {
        "as_of": days[25] + "T15:00:00+08:00", "net_asset_value": "960.00",
    }
    summary = rest.get(f"/api/results/{ref}/tables/portfolio_daily_account",
                       params={"select": ["session", "daily_return", "net_asset_value"]}).json()
    assert [r["values"] for r in summary["rows"]] == [
        {"session": days[26], "daily_return": pytest.approx(950 / 960 - 1),
         "net_asset_value": "950.00"},
    ]


def _suspend_first_stock(market, session):
    for table in ("prices", "price_limits"):
        market[table] = [
            row for row in market[table]
            if (row["session"], row["instrument_id"]) != (session, "equity:000001.SZ")
        ]
    for state in market["trading_states"]:
        if (state["session"], state["instrument_id"]) == (session, "equity:000001.SZ"):
            state["state"] = "full_session_suspension"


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
@pytest.mark.parametrize("suspended_at_settlement", [False, True])
def test_switching_adjustment_units_preserves_the_settled_account(
    tmp_path, suspended_at_settlement
):
    settings = isolated_core_settings(tmp_path / "data")
    settings.data_mount.mkdir(parents=True)
    drop_product_schemas(settings)
    initialize_core(settings.database_url)
    try:
        market = momentum_market()
        settlement_index = 23
        for day, price in [(22, 11), (23, 11), (24, 12)]:
            quote = market["prices"][day * 30]
            for field in ("open", "high", "low", "close"):
                quote[field + "_raw"] = f"{price:.4f}"
                quote[field + "_adj"] = f"{price:.8f}"
        if suspended_at_settlement:
            _suspend_first_stock(market, market["prices"][settlement_index * 30]["session"])
        days = publish_current_data(settings, market=market)
        with TestClient(create_initialized_test_app(settings)) as rest:
            cat = rest.get("/api/catalog/entries", params={"ids": "close"}).json()
            source = monthly_cash(cat, days)
            source["run"]["period"]["decision_to"] = days[settlement_index]
            source["run"]["initial_state"]["amount"] = "1000.00"
            source["plan"]["task"]["strategy"]["execution"]["cost_model_ref"] = "zero_costs_v1"
            submitted = rest.post("/api/experiments", json=source)
            assert submitted.status_code == 202, submitted.text
            assert_worker_succeeded(run_research_worker_once(settings))
            detail = rest.get("/api/experiments/" + submitted.json()["experiment_id"]).json()
            account = rest.get("/api/results/" + detail["result_ref"]).json()["account_snapshot"]
            assert account["cash"] == "0.00"

            for quote in market["prices"]:
                if quote["instrument_id"] == "equity:000001.SZ":
                    quote["adjustment_factor"] = "2.00000000"
                    for field in ("open", "high", "low", "close"):
                        quote[field + "_adj"] = f"{Decimal(quote[field + '_raw']) * 2:.8f}"
            publish_current_data(settings, market=market, previous=cat["data_ref"])
            revised = rest.get("/api/catalog/entries", params={"ids": "close"}).json()
            assert revised["data_ref"] != cat["data_ref"]
            target = monthly_cash(revised, days)
            target["request_id"] = "same-assets-different-price-units"
            target["run"].update(
                period={
                    "decision_from": days[settlement_index + 1],
                    "decision_to": days[settlement_index + 1],
                },
                initial_state={"kind": "snapshot", "account_ref": account["account_ref"]},
            )
            anyio.run(_check_rebased_account, rest, settings, target, tmp_path)

            # B still has the baseline close, but cannot identify the unit of A's final lot.
            last_quote = settlement_index - 1 if suspended_at_settlement else settlement_index
            _suspend_first_stock(market, days[last_quote])
            publish_current_data(settings, market=market, previous=revised["data_ref"])
            third = rest.get("/api/catalog/entries", params={"ids": "close"}).json()
            target["run"]["data_ref"] = third["data_ref"]
            target["request_id"] = "unverifiable-settlement-unit"
            anyio.run(_check_missing_settlement_basis, rest, settings, target, tmp_path)
    finally:
        drop_product_schemas(settings)


async def _check_rebased_account(rest, settings, target, tmp_path):
    async with _mcp_client(settings, tmp_path / "rebased-account.stderr.log") as mcp:
        submission = await mcp.call_tool("run_experiment", target)
        assert not submission.is_error, submission.structured_content
        assert_worker_succeeded(run_research_worker_once(settings))
        eid = submission.structured_content["experiment_id"]
        detail = rest.get("/api/experiments/" + eid).json()
        assert detail["state"] == "succeeded", detail
        ref = detail["result_ref"]
        report = rest.get("/api/results/" + ref).json()
        assert report["return_baseline"]["net_asset_value"] == "1100.00"
        assert report["account_snapshot"]["cash"] == "0.00"
        holdings = await mcp.call_tool(
            "read_result",
            {
                "result_ref": ref,
                "table": "terminal_holdings",
                "select": ["shares", "sellable_shares", "close_value"],
            },
        )
        assert not holdings.is_error, holdings.structured_content
        assert holdings.structured_content["rows"][0]["values"] == {
            "shares": 100,
            "sellable_shares": 100,
            "close_value": "1200.00",
        }


async def _check_missing_settlement_basis(rest, settings, target, tmp_path):
    async with _mcp_client(settings, tmp_path / "unverifiable-account.log") as mcp:
        await _assert_rejected_run(rest, mcp, target)


async def _assert_rejected_run(rest, mcp, target, field="initial_state/account_ref"):
    def experiment_count():
        with rest.app.state.core_runtime.database.transaction() as tx:
            return tx.execute("SELECT count(*) AS n FROM research_runs.runs").fetchone()["n"]

    count_before = experiment_count()
    validation = {"plan": target["plan"], "context": {"mode": "historical", "run": target["run"]}}
    preview = await mcp.call_tool("validate_plan", validation)
    assert not preview.is_error
    assert (
        rest.post("/api/research-plans/validate", json=validation).json()
        == preview.structured_content
    )
    assert preview.structured_content["valid"] is False, preview.structured_content
    issue = preview.structured_content["issues"][0]
    assert (issue["code"], issue["path"]) == (
        "INVALID_PLAN",
        f"/context/run/{field}",
    )
    submission = await mcp.call_tool("run_experiment", target)
    refusal = rest.post("/api/experiments", json=target)
    assert submission.is_error and refusal.status_code == 422
    for error in (submission.structured_content["error"], refusal.json()["error"]):
        assert (error["code"], error["path"]) == (
            "INVALID_PLAN",
            f"/run/{field}",
        )
    assert experiment_count() == count_before


@pytest.mark.skipif(not core_environment_is_configured(), reason="requires isolated Core runtime")
def test_handover_uses_the_settled_close_and_the_exchange_calendar(tmp_path):
    settings = isolated_core_settings(tmp_path / "data")
    settings.data_mount.mkdir(parents=True)
    drop_product_schemas(settings)
    initialize_core(settings.database_url)
    try:
        market = momentum_market()
        market["first_trades"] = [{
            "session": "2025-09-02", "instrument_id": "equity:000001.SZ",
            "first_trade_at": "2025-09-02T09:30:00+08:00",
        }]
        days = publish_current_data(settings, market=market)
        with TestClient(create_initialized_test_app(settings)) as rest:
            cat = rest.get("/api/catalog/entries", params={"ids": "close"}).json()

            def settle(key, catalog, cutoff):
                run = monthly_cash(catalog, days)
                run["request_id"] = key
                run["run"]["period"].update(decision_to=days[20], observe_through=cutoff)
                receipt = rest.post("/api/experiments", json=run)
                assert receipt.status_code == 202, receipt.text
                assert_worker_succeeded(run_research_worker_once(settings))
                detail = rest.get("/api/experiments/" + receipt.json()["experiment_id"]).json()
                report = rest.get("/api/results/" + detail["result_ref"]).json()
                assert report["account_snapshot"]["as_of"] == cutoff
                return report["account_snapshot"]["account_ref"]

            monday = settle("monday-close", cat, days[20] + "T15:00:00+08:00")
            at_open = settle("tuesday-open", cat, days[21] + "T09:30:00+08:00")
            tuesday = settle("tuesday-close", cat, days[21] + "T15:00:00+08:00")
            sparse = momentum_market()
            omit_market_session(sparse, days[22])
            _suspend_first_stock(sparse, days[23])
            publish_current_data(settings, market=sparse, previous=cat["data_ref"])
            revised = rest.get("/api/catalog/entries", params={"ids": "close"}).json()
            suspended_close = settle("thursday-suspension", revised, days[23] + "T15:00:00+08:00")

            async def check_calendar():
                async with _mcp_client(settings, tmp_path / "calendar.log") as mcp:
                    for catalog, account, start, end, field in [
                        (cat, at_open, 22, 22, "initial_state/account_ref"),
                        (revised, tuesday, 23, 23, "initial_state/account_ref"),
                        (revised, monday, 21, 23, "period"),
                        (revised, suspended_close, 24, 24, "initial_state/account_ref"),
                    ]:
                        command = monthly_cash(catalog, days)
                        command["request_id"] = "calendar-" + str(start)
                        command["run"].update(
                            initial_state={"kind": "snapshot", "account_ref": account},
                            period={"decision_from": days[start], "decision_to": days[end]},
                        )
                        await _assert_rejected_run(rest, mcp, command, field)

            anyio.run(check_calendar)
    finally:
        drop_product_schemas(settings)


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
            source["run"]["period"]["decision_to"] = days[22]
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
            polling = service.get_polling_detail(
                TEST_RESEARCHER.researcher_id, detail["experiment_id"]
            )
            assert polling.input.initial_cash_cny == "1000000100"

    finally:
        drop_product_schemas(settings)


@pytest.mark.skipif(not core_environment_is_configured(), reason="requires isolated Core runtime")
def test_handover_stop_loss_and_holding_age_share_the_settlement_clock(tmp_path):
    settings = isolated_core_settings(tmp_path / "data")
    settings.data_mount.mkdir(parents=True)
    drop_product_schemas(settings)
    initialize_core(settings.database_url)
    try:
        market = momentum_market()
        for index, price in ((23, 8), (24, 8), (25, 7.2), (26, 7.2)):
            quote = market["prices"][index * 30]
            for field in ("close", "high", "low", "open"):
                quote[field + "_raw"] = f"{price:.4f}"
                quote[field + "_adj"] = f"{price:.8f}"
        days = publish_current_data(settings, market=market)
        with TestClient(create_initialized_test_app(settings)) as rest:
            anyio.run(_risk_programs, rest, settings, days, tmp_path)
    finally:
        drop_product_schemas(settings)


async def _risk_programs(rest, settings, days, tmp_path):
    cat = rest.get("/api/catalog/entries", params={"ids": "close"}).json()
    source = monthly_cash(cat, days)
    source["run"]["period"]["decision_to"] = days[23]
    source["run"]["initial_state"]["amount"] = "1000.00"
    strategy = source["plan"]["task"]["strategy"]
    strategy["execution"]["cost_model_ref"] = "zero_costs_v1"
    strategy["schedule"] = {"at": "after_close", "rule": "every_session"}
    strategy["policy"] = {
        "kind": "direct_python",
        "universe_ref": "top300",
        "program": {"source": SOURCE, "runtime_ref": "python.daily.v5"},
    }
    seed = rest.post("/api/experiments", json=source)
    assert seed.status_code == 202, seed.text
    assert_worker_succeeded(run_research_worker_once(settings))
    ref = rest.get("/api/experiments/" + seed.json()["experiment_id"]).json()["result_ref"]
    account = rest.get("/api/results/" + ref).json()["account_snapshot"]["account_ref"]
    checks = [
        (
            "stop-loss",
            'Decimal(p["adjusted_units"]) * Decimal(p["last_close_adjusted_price"]) '
            '<= Decimal(p["remaining_acquisition_cost_cny"]) * Decimal("0.90")',
        ),
        ("holding-age", 'p["holding_age"] >= 2'),
    ]
    async with _mcp_client(settings, tmp_path / "risk-handover.log") as mcp:
        for name, trigger in checks:
            command = deepcopy(source)
            command["request_id"] = name
            command["run"].update(
                initial_state={"kind": "snapshot", "account_ref": account},
                period={
                    "decision_from": days[24],
                    "decision_to": days[25],
                    "observe_through": days[26] + "T15:00:00+08:00",
                },
            )
            command["plan"]["task"]["strategy"]["policy"]["program"]["source"] = (
                "from decimal import Decimal\nfrom quantgrove import target_weights\n"
                "def decide(data, account, state):\n"
                "    p = account.positions[0]\n"
                '    if Decimal(p["remaining_acquisition_cost_cny"]) != 800:\n'
                '        raise ValueError("Unexpected handover basis")\n'
                f"    return target_weights({{}}) if {trigger} else None\n"
            )
            receipt = await mcp.call_tool("run_experiment", command)
            assert not receipt.is_error, receipt.structured_content
            assert_worker_succeeded(run_research_worker_once(settings))
            detail = rest.get(
                "/api/experiments/" + receipt.structured_content["experiment_id"]
            ).json()
            assert detail["state"] == "succeeded", detail
            ref = detail["result_ref"]
            result = await mcp.call_tool("read_result", {"result_ref": ref})
            assert result.structured_content["return_baseline"]["net_asset_value"] == "800.00"
            assert result.structured_content["account_snapshot"]["cash"] == "720.00"
            page = rest.get(
                "/api/results/" + ref + "/tables/portfolio_daily_account",
                params={"select": ["session", "cash", "positions_value"]},
            ).json()
            assert [r["values"] for r in page["rows"]] == [
                {"session": days[24], "cash": "0.00", "positions_value": "800.00"},
                {"session": days[25], "cash": "0.00", "positions_value": "720.00"},
                {"session": days[26], "cash": "720.00", "positions_value": "0.00"},
            ]
            fills = await mcp.call_tool(
                "read_evidence",
                {
                    "evidence_ref": _execution_evidence(result.structured_content),
                    "where": {"event_kind": "filled"},
                    "select": ["session", "asset", "filled_shares"],
                },
            )
            assert not fills.is_error, fills.structured_content
            assert [r["values"] for r in fills.structured_content["rows"]] == [
                {"session": days[26], "asset": "000001.SZ", "filled_shares": 100},
            ]
