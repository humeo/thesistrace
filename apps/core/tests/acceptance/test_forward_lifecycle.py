from datetime import datetime
from threading import Event, Thread

import anyio
import pytest
from core_runtime import create_initialized_test_app, drop_product_schemas, isolated_core_settings
from fastapi.testclient import TestClient
from mcp_http_fixture import _app, _DeterministicOAuthIssuer, _mcp_client
from research_agent_mcp_runtime import publish_next_core_research_run
from test_forward_refresh import publish_tracking_data
from test_policy_backtest import monthly_cash

from thesistrace.entrypoints.runtime import core_environment_is_configured
from thesistrace.entrypoints.schema import initialize_core
from thesistrace.research_authoring.catalog import DATA_SOURCE


@pytest.mark.skipif(not core_environment_is_configured(), reason="requires isolated Core runtime")
def test_stop_delete_source_grants_and_immutable_publications(tmp_path):
    settings = isolated_core_settings(tmp_path / "data")
    settings.data_mount.mkdir(parents=True)
    drop_product_schemas(settings)
    initialize_core(settings.database_url)
    try:
        days = publish_tracking_data(settings)
        issuer = _DeterministicOAuthIssuer()
        with (
            TestClient(create_initialized_test_app(settings)) as owner,
            TestClient(_app(settings, issuer)) as agent,
        ):
            anyio.run(_exercise, owner, agent, issuer, days, settings)
    finally:
        drop_product_schemas(settings)


async def _exercise(rest, delegate, issuer, days, settings):
    runtime = rest.app.state.core_runtime
    runtime.forward_tests.clock = lambda: datetime.fromisoformat("2025-09-01T14:35:00+08:00")
    token = issuer.issue(
        scopes=("tracking:read", "tracking:execute", "tracking:stop", "research:execute")
    )
    catalog = rest.get("/api/catalog/entries", params={"ids": "close"}).json()
    strategy = monthly_cash(catalog, days)
    start = {
        "request_id": "start-track",
        "plan": strategy["plan"],
        "initial_state": strategy["run"]["initial_state"],
        "data_source_ref": DATA_SOURCE,
    }
    stored = rest.post("/api/forward-tests", json=start).json()
    tid = stored["forward_test_id"]
    path = "/api/forward-tests/" + tid
    key = {"Idempotency-Key": "remove"}
    assert rest.delete(path, headers=key).status_code == 409
    async with _mcp_client(delegate.app, token) as mcp:

        async def call(name, args):
            out = await mcp.call_tool(name, args)
            assert not out.is_error, out.structured_content
            return out.structured_content

        refs = []
        for day in ("2025-09-01", "2025-09-02", "2025-09-03"):
            runtime.forward_tests.clock = lambda d=day: datetime.fromisoformat(
                d + "T15:01:00+08:00"
            )
            assert (
                rest.post(path + "/refresh", json={"request_id": day}).json()["outcome"] == "queued"
            )
            assert runtime.forward_worker.process_next(
                capacity=settings.tracking_execution_memory_bytes
            )
            refs.append((await call("get_forward_test", {"id": tid}))["result_ref"])
            if len(refs) == 2:
                page = await call(
                    "get_forward_test", {"id": tid, "view": "publications", "limit": 1}
                )
                assert page["items"][0]["result_ref"] == refs[1]
        query = {"view": "publications", "limit": 1, "cursor": page["next_cursor"]}
        continued = rest.get(path, params=query).json()
        assert [r["result_ref"] for r in continued["items"]] == [refs[0]]
        assert [
            r["result_ref"] for r in rest.get(path, params={"view": "publications"}).json()["items"]
        ] == refs[::-1]
        first = await call("read_result", {"result_ref": refs[0]})
        assert first["account_snapshot"]["cash"] == "5000.00"
        assert (await call("read_result", {"result_ref": refs[1]}))["account_snapshot"][
            "cash"
        ] == "3999.70"
        run = {
            **strategy["run"],
            "period": {"decision_from": "2025-09-02", "decision_to": "2025-09-02"},
            "initial_state": {
                "kind": "snapshot",
                "account_ref": first["account_snapshot"]["account_ref"],
            },
        }
        command = {
            "request_id": "from-tracked-account",
            "plan": {"plan_ref": stored["plan_ref"]},
            "run": run,
            "derived_from": {"kind": "forward_result", "result_ref": refs[0]},
        }
        missing_folder = {
            **command, "request_id": "tracked-account-missing-folder", "folder_id": "missing",
        }
        for _ in range(2):
            refusal = await mcp.call_tool("run_experiment", missing_folder)
            error = refusal.structured_content["error"]
            assert (error["code"], error["path"]) == ("NOT_FOUND", "/folder_id")
        child = await call("run_experiment", command)
        assert (await call("run_experiment", command)) == {**child, "replayed": True}
        publish_next_core_research_run(settings)
        detail = rest.get("/api/experiments/" + child["experiment_id"]).json()
        assert detail["state"] == "succeeded", detail
        result = "/api/results/" + detail["result_ref"]
        account = rest.get(result).json()
        assert account["account_snapshot"]["cash"] == "5000.00"
        assert account["return_baseline"] == {
            "as_of": "2025-09-01T15:00:00+08:00",
            "net_asset_value": "5000.00",
        }
        assert account["benchmark_baseline"]["level"] == 100
        assert rest.get(result + "/tables/terminal_holdings").json()["rows"] == []
        denied_history = await mcp.call_tool("read_result", {"result_ref": detail["result_ref"]})
        assert denied_history.structured_content["error"]["code"] == "FORBIDDEN"

        assert detail["derived_from"] == command["derived_from"]
        data = await call(
            "read_result", {"result_ref": refs[-1], "table": "portfolio_daily_account", "limit": 1}
        )
        auth = {"Authorization": "Bearer " + token}
        assert delegate.get("/api/results/" + refs[-1], headers=auth).status_code == 200
        assert delegate.get(result, headers=auth).status_code == 403
        assert (
            delegate.get("/api/evidence/factor_samples." + refs[0], headers=auth).status_code == 404
        )
        assert delegate.post("/api/experiments", headers=auth, json=command).json() == {
            **child,
            "replayed": True,
        }
        evidence_id = "execution_events." + refs[1]

        def retention():
            with runtime.database.transaction() as tx:
                return tx.execute(
                    "SELECT expires_at FROM publication.payload_retention WHERE manifest_sha256=%s",
                    (refs[1],),
                ).fetchone()["expires_at"]

        expiry = retention()
        issuer.replace_grant(token, ("research:read", "research:execute"))
        refusal = await mcp.call_tool("run_experiment", missing_folder)
        assert refusal.structured_content["error"]["code"] == "FORBIDDEN"
        revoked = await mcp.call_tool(
            "read_result",
            {
                "result_ref": refs[-1],
                "table": "portfolio_daily_account",
                "limit": 1,
                "cursor": data["next_cursor"],
            },
        )
        rest_revoked = delegate.get(
            "/api/results/" + refs[-1] + "/tables/portfolio_daily_account",
            headers=auth,
            params={"limit": 1, "cursor": data["next_cursor"]},
        )
        assert rest_revoked.status_code == 403
        assert (
            delegate.get("/api/evidence/factor_samples." + refs[0], headers=auth).status_code == 404
        )
        historical = {
            **strategy,
            "request_id": "typed-history-replay",
            "derived_from": {"kind": "experiment", "experiment_id": child["experiment_id"]},
        }
        historical_receipt = rest.post("/api/experiments", json=historical).json()
        with runtime.database.transaction() as tx:
            tx.execute(
                "UPDATE research_runs.runs SET immutable_input=jsonb_set(immutable_input,"
                "'{research_plan,source_grants}', %s::jsonb) WHERE id=%s",
                ('[["research:read"],["tracking:read"]]', historical_receipt["experiment_id"]),
            )
        assert delegate.post("/api/experiments", headers=auth, json=historical).json() == {
            **historical_receipt,
            "replayed": True,
        }
        assert (await call("run_experiment", historical))["replayed"]
        cancel_url = "/api/experiments/" + child["experiment_id"] + "/cancel"
        assert (
            delegate.post(cancel_url, headers=auth, json={"request_id": "cancel-child"}).status_code
            == 403
        )
        canceller = issuer.issue(scopes=("research:cancel",))
        assert (
            delegate.post(
                cancel_url,
                headers={"Authorization": "Bearer " + canceller},
                json={"request_id": "cancel-child"},
            ).status_code
            == 200
        )
        assert revoked.structured_content["error"]["code"] == "FORBIDDEN"
        issuer.replace_grant(
            token, ("tracking:read", "tracking:execute", "tracking:stop", "research:execute")
        )
        restricted = issuer.issue(scopes=("research:read", "research:execute"))
        async with _mcp_client(delegate.app, restricted) as limited:
            for name, args in [
                (
                    "read_result",
                    {
                        "result_ref": refs[-1],
                        "table": "portfolio_daily_account",
                        "limit": 1,
                        "cursor": data["next_cursor"],
                    },
                ),
                ("read_evidence", {"evidence_ref": evidence_id}),
                ("run_experiment", command),
            ]:
                denied = await limited.call_tool(name, args)
                assert denied.structured_content["error"]["code"] == "FORBIDDEN"
        assert retention() == expiry
        runtime.forward_tests.clock = lambda: datetime.fromisoformat("2025-09-04T16:00:00+08:00")
        assert (
            rest.post(path + "/refresh", json={"request_id": "race"}).json()["outcome"] == "queued"
        )
        claimed, release = Event(), Event()

        def on_claim(*args):
            claimed.set()
            assert release.wait(20)

        def work():
            runtime.forward_worker.process_next(
                capacity=settings.tracking_execution_memory_bytes, on_claim=on_claim
            )

        worker = Thread(target=work)
        worker.start()
        try:
            assert claimed.wait(15)
            stop = await call("stop_forward_test", {"id": tid, "request_id": "stop"})
            assert stop["state"] == "stopping" and stop["result_ref"] == refs[-1]
        finally:
            release.set()
            worker.join(30)
        assert not worker.is_alive()
        stopped = rest.get(path).json()
        assert stopped["state"] == "stopped" and stopped["last_advance"]["state"] == "cancelled"
        assert rest.post(path + "/stop", json={"request_id": "stop"}).json() == {
            **stop,
            "replayed": True,
        }
        assert (await call("read_result", {"result_ref": refs[0]}))["account_snapshot"] == first[
            "account_snapshot"
        ]
        assert (
            delegate.delete(path, headers={**key, "Authorization": "Bearer " + token}).status_code
            == 403
        )
        assert rest.delete(path, headers=key).status_code == 204
        assert rest.delete(path, headers=key).status_code == 204
        assert (await call("start_forward_test", start)) == {**stored, "replayed": True}
        changed = {**start, "initial_state": {**start["initial_state"], "amount": "4000.00"}}
        assert rest.post("/api/forward-tests", json=changed).status_code == 409
        assert rest.get(path).status_code == 404
        assert rest.get("/api/results/" + refs[0]).status_code == 404
        assert rest.get("/api/evidence/execution_events." + refs[1]).status_code == 404
        assert (await call("run_experiment", command))["replayed"]
