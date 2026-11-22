from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from threading import Event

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
from test_research_plans import momentum

from thesistrace.entrypoints.runtime import core_environment_is_configured
from thesistrace.entrypoints.schema import initialize_core


@pytest.fixture
def published_market(tmp_path):
    settings = isolated_core_settings(tmp_path / "data")
    settings.data_mount.mkdir(parents=True)
    drop_product_schemas(settings)
    initialize_core(settings.database_url)
    try:
        market = momentum_market()
        market["first_trades"] = [
            {
                "session": "2025-09-02",
                "instrument_id": row["instrument_id"],
                "first_trade_at": "2025-09-02T09:30:00+08:00",
            }
            for row in market["instruments"]
        ]
        for rows in market["liquidity_universes"].values():
            rows[21]["instrument_ids"] = rows[21]["instrument_ids"][1:]
        days = publish_current_data(settings, market=market)
        with TestClient(create_initialized_test_app(settings)) as rest:
            yield rest, settings, days, tmp_path
    finally:
        drop_product_schemas(settings)


async def _batch(rest, settings, days, tmp_path):
    cat = rest.get("/api/catalog/entries", params={"ids": "close"}).json()
    cash = monthly_cash(cat, days)
    base = {"data_ref": cat["data_ref"], "universe_ref": "top300", "period": cash["run"]["period"]}
    item = {"item_key": "one", "plan": cash["plan"], "initial_state": cash["run"]["initial_state"]}
    batch = {
        "batch_kind": "independent_strategies",
        "scope": base,
        "items": [item],
        "request_id": "independent",
    }
    async with _mcp_client(settings, tmp_path / "batch.log", enable_research_cancel=True) as mcp:

        async def call(tool, args):
            value = await mcp.call_tool(tool, args)
            assert not value.is_error, value.structured_content
            return value.structured_content

        def process():
            assert rest.app.state.core_runtime.research_batches.process_next()

        def report(id):
            detail = rest.get("/api/experiments/" + id).json()
            assert detail["state"] == "succeeded", detail
            return rest.get("/api/results/" + detail["result_ref"]).json()

        invalid = deepcopy(item)
        invalid["item_key"] = "outside"
        invalid["plan"]["task"]["strategy"]["policy"]["asset"] = "000031.SZ"
        bad = {**batch, "request_id": "invalid", "items": [item, invalid]}
        denied = rest.post("/api/research-batches", json=bad)
        assert denied.status_code == 422, denied.text
        issue = denied.json()["error"]["issues"][0]
        assert (issue["item_key"], issue["path"]) == (
            "outside",
            "/items/1/plan/task/strategy/policy/asset",
        )
        failed = await mcp.call_tool("submit_research_batch", bad)
        assert failed.is_error and failed.structured_content["error"]["issues"] == [issue]
        missing = deepcopy(bad)
        del missing["items"][1]["initial_state"]
        structural = rest.post("/api/research-batches", json=missing)
        assert structural.status_code == 422
        invalid_issue = structural.json()["error"]["issues"][0]
        assert (invalid_issue["item_key"], invalid_issue["path"]) == (
            "outside",
            "/items/1/initial_state",
        )
        opposite = await mcp.call_tool("submit_research_batch", missing)
        assert opposite.is_error and opposite.structured_content["error"]["issues"] == [
            invalid_issue
        ]
        with rest.app.state.core_runtime.database.transaction() as tx:
            assert (
                tx.execute("SELECT count(*) n FROM research_batches.batches").fetchone()["n"] == 0
            )
            assert tx.execute("SELECT count(*) n FROM research_runs.runs").fetchone()["n"] == 0
        solo = rest.post("/api/experiments", json=cash)
        assert solo.status_code == 202, solo.text
        assert_worker_succeeded(run_research_worker_once(settings))
        a = report(solo.json()["experiment_id"])
        assert a["account_snapshot"]["cash"] == "3999.70"
        first = await call("submit_research_batch", batch)
        replay = rest.post("/api/research-batches", json=batch)
        assert replay.status_code == 202 and replay.json() == {**first, "replayed": True}, (
            replay.text
        )
        process()
        detail = await call("get_research_batch", {"id": first["batch_id"]})
        assert detail == rest.get("/api/research-batches/" + first["batch_id"]).json()
        assert detail["state"] == "succeeded", detail
        child = detail["items"][0]
        assert child["experiment_id"] == first["items"][0]["experiment_id"]
        b = report(child["experiment_id"])
        assert b["account_snapshot"]["cash"] == "3999.70"
        holdings = await call(
            "read_result",
            {
                "result_ref": child["result_ref"],
                "table": "terminal_holdings",
                "select": ["asset", "shares"],
            },
        )
        assert [r["values"] for r in holdings["rows"]] == [{"asset": "000001.SZ", "shares": 100}]
        projection = await call("list_research_batches", {})
        assert projection["items"][0]["counts"] == detail["counts"]
        factor = momentum(cat["catalog_ref"], cat["data_ref"], days)
        scope = {**base, "period": factor["context"]["run"]["period"]}
        factors = {
            "request_id": "factor-group",
            "batch_kind": "factor_evaluation",
            "scope": scope,
            "items": [
                {"item_key": "h5", "plan": factor["plan"], "evidence_level": "detailed"},
                {"item_key": "h2", "plan": deepcopy(factor["plan"])},
            ],
        }
        factors["items"][1]["plan"]["task"]["label"]["holding_sessions"] = [2]
        warmup = deepcopy(factors)
        warmup["items"][1]["plan"]["task"]["signal"]["expression"] = "pct_change(close,60)"
        refusal = rest.post("/api/research-batches", json=warmup).json()["error"]["issues"][0]
        assert refusal["code"] == "WARMUP_UNAVAILABLE"
        assert refusal["item_key"] == "h2" and refusal["path"] == "/scope/period/decision_from"
        accepted = rest.post("/api/research-batches", json=factors)
        assert accepted.status_code == 202, accepted.text
        process()
        detail = await call("get_research_batch", {"id": accepted.json()["batch_id"]})
        assert detail["counts"]["succeeded"] == 2, detail
        for index, member in enumerate(detail["items"]):
            result = report(member["experiment_id"])
            data = await call(
                "read_result", {"result_ref": result["result_ref"], "table": "factor_summary"}
            )
            assert data["rows"][0]["values"]["horizon_sessions"] == (5, 2)[index]
            if index == 0:
                evidence = next(t for t in result["tables"] if t["name"] == "factor_samples")
                samples = await call(
                    "read_evidence", {"evidence_ref": evidence["evidence_ref"], "limit": 2}
                )
                assert samples["availability"] == "available" and len(samples["rows"]) == 2
        sweep = deepcopy(batch)
        sweep.update(batch_kind="strategy_sweep", request_id="signal-sweep")
        sweep["items"][0]["plan"]["task"]["strategy"]["policy"] = {
            "kind": "top_k_equal_weight",
            "score": factor["plan"]["task"]["signal"],
            "k": 1,
            "tie_break": "asset_id",
            "fee_budget": "within_target",
        }
        second = deepcopy(sweep["items"][0])
        second["item_key"] = "two"
        second["plan"]["task"]["strategy"]["policy"]["k"] = 2
        sweep["items"].append(second)
        sweep["scope"]["period"] = {"decision_from": days[20], "decision_to": days[20]}
        for index, member in enumerate(sweep["items"]):
            member["derived_from"] = {
                "kind": "experiment",
                "experiment_id": detail["items"][index]["experiment_id"],
            }
        accepted = await call("submit_research_batch", sweep)
        process()
        detail = await call("get_research_batch", {"id": accepted["batch_id"]})
        assert detail["state"] == "succeeded" and detail["counts"]["succeeded"] == 2, detail
        children = [report(i["experiment_id"]) for i in detail["items"]]
        assert children[0]["plan_ref"] != children[1]["plan_ref"]

        for index, member in enumerate(detail["items"]):
            child = await call("get_experiment", {"id": member["experiment_id"]})
            assert child["derived_from"] == sweep["items"][index]["derived_from"]
            assert child["run"]["period"]["observe_through"].startswith(days[20] + "T15:00")
        for initiator in ("mcp", "rest"):
            partial = {**sweep, "request_id": "partial-" + initiator}
            admitted = await call("submit_research_batch", partial)
            identifier = admitted["batch_id"]
            cancel = {"request_id": partial["request_id"]}
            route = "/api/research-batches/" + identifier + "/cancel"
            assert rest.post(route, json={"request_id": "x" * 129}).status_code == 422
            started, release = Event(), Event()

            def boundary(event, started=started, release=release):
                if (
                    event.get("event") == "research_batch_execution_item_started"
                    and event.get("item_ordinal") == 2
                ):
                    started.set()
                    assert release.wait(30)

            with ThreadPoolExecutor(max_workers=1) as pool:
                work = pool.submit(
                    rest.app.state.core_runtime.research_batches.process_next,
                    on_execution_event=boundary,
                )
                try:
                    assert await anyio.to_thread.run_sync(started.wait, 30)
                    receipt = (
                        await call("cancel_research_batch", {"id": identifier, **cancel})
                        if initiator == "mcp"
                        else rest.post(route, json=cancel).json()
                    )
                    assert receipt["state"] == "cancelling", receipt
                finally:
                    release.set()
                assert work.result(timeout=30)
            replay = (
                rest.post(route, json=cancel).json()
                if initiator == "mcp"
                else await call("cancel_research_batch", {"id": identifier, **cancel})
            )
            assert replay == {**receipt, "replayed": True}
            after = await call("get_research_batch", {"id": identifier})
            assert after["state"] == "cancelled"
            assert [i["state"] for i in after["items"]] == ["succeeded", "cancelled"]
            assert after["counts"]["succeeded"] == after["counts"]["cancelled"] == 1
            assert after["items"][1]["result_ref"] is None
            assert (
                report(after["items"][0]["experiment_id"])["result_ref"]
                == after["items"][0]["result_ref"]
            )
            rows = rest.get("/api/research-batches").json()["items"]
            assert next(r for r in rows if r["batch_id"] == identifier)["counts"] == after["counts"]


@pytest.mark.skipif(not core_environment_is_configured(), reason="requires isolated Core runtime")
def test_atomic_batches_share_frozen_child_plans_and_publish_readable_results(published_market):
    anyio.run(_batch, *published_market)


@pytest.mark.skipif(not core_environment_is_configured(), reason="requires isolated Core runtime")
def test_independent_batch_preserves_success_when_other_strategy_fails(published_market):
    anyio.run(_partial_failure, *published_market)


async def _partial_failure(rest, settings, days, tmp_path):
    cat = rest.get("/api/catalog/entries", params={"ids": "close"}).json()
    cash = monthly_cash(cat, days)
    base = {"data_ref": cat["data_ref"], "universe_ref": "top300", "period": cash["run"]["period"]}
    item = {
        "item_key": "fixed",
        "plan": cash["plan"],
        "initial_state": cash["run"]["initial_state"],
    }
    batch = {
        "request_id": "mixed",
        "batch_kind": "independent_strategies",
        "scope": base,
        "items": [item],
    }
    async with _mcp_client(settings, tmp_path / "mixed.log") as mcp:

        async def call(tool, args):
            value = await mcp.call_tool(tool, args)
            assert not value.is_error, value.structured_content
            return value.structured_content

        mixed = deepcopy(batch)
        mixed["request_id"] = "one-member-fails"
        broken = deepcopy(item)
        broken["item_key"] = "fails"
        catalog = await call("lookup_catalog", {"ids": ["python.daily"]})
        runtime = catalog["items"][0]["detail"]["definition_ref"]
        broken["plan"]["task"]["strategy"]["policy"] = {
            "kind": "direct_python",
            "universe_ref": base["universe_ref"],
            "program": {
                "runtime_ref": runtime,
                "source": (
                    "def decide(data, account, state):\n    raise ValueError('member failed')\n"
                ),
            },
        }
        mixed["items"].append(broken)
        receipt = await call("submit_research_batch", mixed)
        assert rest.app.state.core_runtime.research_batches.process_next()
        final = await call("get_research_batch", {"id": receipt["batch_id"]})
        assert final["state"] == "completed_with_failures", final
        assert final["counts"]["succeeded"] == final["counts"]["failed"] == 1
        assert final["items"][1]["error"]["code"] == "EXECUTION_FAILED"


@pytest.mark.parametrize(
    ("kind", "framework", "exhaust"),
    [
        ("strategy_sweep", False, False),
        ("strategy_sweep", True, False),
        ("strategy_sweep", False, True),
        ("independent_strategies", False, False),
    ],
)
@pytest.mark.skipif(not core_environment_is_configured(), reason="requires isolated Core runtime")
def test_same_cutoff_can_end_two_member_accounts_on_different_sessions(
    published_market, kind, framework, exhaust
):
    rest, _, days, _ = published_market
    cat = rest.get("/api/catalog/entries", params={"ids": "close"}).json()
    command = monthly_cash(cat, days)
    period = {
        "decision_from": days[20],
        "decision_to": days[20],
        "observe_through": days[21] + "T10:00:00+08:00",
    }
    if kind == "strategy_sweep":
        factor = momentum(cat["catalog_ref"], cat["data_ref"], days)
        command["plan"]["task"]["strategy"]["policy"] = {
            "kind": "top_k_equal_weight",
            "score": factor["plan"]["task"]["signal"],
            "k": 2,
            "tie_break": "asset_id",
            "fee_budget": "within_target",
        }
    if framework:
        module_ids = ["universe.all", "alpha.named", "portfolio.top_k", "risk.pass"]
        catalog = rest.get("/api/catalog/entries", params={"ids": module_ids}).json()
        definitions = {v["id"]: v["detail"]["definition_ref"] for v in catalog["items"]}
        modules = {
            slot: {"kind": "registered", "module_ref": definitions[ref], "params": params}
            for slot, ref, params in [
                ("universe_selection", "universe.all", {}),
                ("alpha", "alpha.named", {"signal": "momentum"}),
                ("portfolio_construction", "portfolio.top_k", {"k": 2}),
                ("risk_management", "risk.pass", {}),
            ]
        }
        command["plan"]["task"]["strategy"]["policy"] = {
            "kind": "framework",
            "universe_ref": "top300",
            "signals": {"momentum": factor["plan"]["task"]["signal"]},
            "modules": modules,
        }
    members = []
    for at in ("next_close", "next_open"):
        plan = deepcopy(command["plan"])
        plan["task"]["strategy"]["execution"]["at"] = at
        members.append(
            {"item_key": at, "plan": plan, "initial_state": command["run"]["initial_state"]}
        )
    payload = {
        "request_id": "mixed-phases",
        "batch_kind": kind,
        "items": members,
        "scope": {"data_ref": cat["data_ref"], "period": period, "universe_ref": "top300"},
    }
    response = rest.post("/api/research-batches", json=payload)
    assert response.status_code == 202, response.text
    if exhaust:
        from thesistrace.research_batch.execution import ResearchBatchChildLost

        def fail_first(event):
            if (
                event.get("event") == "research_batch_execution_item_started"
                and event.get("item_ordinal") == 1
            ):
                raise ResearchBatchChildLost("Injected worker loss throughout first member retries")

        for _ in range(6):
            assert rest.app.state.core_runtime.research_batches.process_next(
                on_execution_event=fail_first
            )
            state = rest.get("/api/research-batches/" + response.json()["batch_id"]).json()
            if state["state"] != "queued":
                break
        assert state["state"] == "completed_with_failures", state
        assert [i["state"] for i in state["items"]] == ["failed", "succeeded"]
        ref = state["items"][1]["result_ref"]
        assert rest.get("/api/results/" + ref).json()["account_snapshot"]["as_of"][:10] == days[21]
        return
    published = None
    if kind == "strategy_sweep":
        from thesistrace.research_batch.execution import ResearchBatchChildLost

        def lose_worker(event):
            if (
                event.get("event") == "research_batch_execution_item_started"
                and event.get("item_ordinal") == 2
            ):
                raise ResearchBatchChildLost(
                    "Injected worker loss after the first member published"
                )

        assert rest.app.state.core_runtime.research_batches.process_next(
            on_execution_event=lose_worker
        )
        mid = rest.get("/api/research-batches/" + response.json()["batch_id"]).json()
        assert mid["state"] == "queued"
        published = mid["items"][0]["result_ref"]
        assert published and mid["items"][1]["result_ref"] is None
    assert rest.app.state.core_runtime.research_batches.process_next()
    detail = rest.get("/api/research-batches/" + response.json()["batch_id"]).json()
    assert detail["state"] == "succeeded", detail
    if published:
        assert published == detail["items"][0]["result_ref"]
    accounts = [
        rest.get("/api/results/" + i["result_ref"]).json()["account_snapshot"]
        for i in detail["items"]
    ]
    assert accounts[0]["as_of"][:10] == days[20] and accounts[0]["cash"] == "5000.00"
    assert accounts[1]["as_of"][:10] == days[21] and accounts[1]["cash"] != "5000.00"
    if kind == "strategy_sweep" and not framework:
        broken = rest.post(
            "/api/research-batches", json={**payload, "request_id": "damaged-score-cache"}
        )
        assert broken.status_code == 202, broken.text
        corrupt_id = broken.json()["batch_id"]

        def interrupt(event):
            if event.get("event") == "research_batch_execution_item_started":
                raise ResearchBatchChildLost("Leave persisted scores for corruption check")

        runtime = rest.app.state.core_runtime
        assert runtime.research_batches.process_next(on_execution_event=interrupt)
        with runtime.database.transaction() as tx:
            assert (
                tx.execute(
                    "UPDATE research_batches.private_alpha_factor_artifacts SET "
                    "binding=jsonb_set(binding,'{research_period}','null'::jsonb) "
                    "WHERE batch_id=%s",
                    (corrupt_id,),
                ).rowcount
                == 1
            )
        assert runtime.research_batches.process_next()
        damaged = rest.get("/api/research-batches/" + corrupt_id).json()
        assert damaged["state"] == "failed" and damaged["counts"]["failed"] == 2
