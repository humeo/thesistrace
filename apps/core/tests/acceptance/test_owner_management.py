from copy import deepcopy
from uuid import uuid4

import anyio
import pytest
from core_runtime import (
    create_initialized_test_app,
    drop_product_schemas,
    isolated_core_settings,
)
from fastapi.testclient import TestClient
from research_agent_mcp_runtime import (
    assert_worker_succeeded,
    publish_current_data,
    run_research_worker_once,
)
from test_core_research_agent_mcp_http import _app, _DeterministicOAuthIssuer
from test_core_research_agent_mcp_runs import _mcp_client
from test_momentum_research import momentum_market
from test_policy_backtest import monthly_cash
from test_research_plans import momentum

from thesistrace.entrypoints.runtime import core_environment_is_configured
from thesistrace.entrypoints.schema import initialize_core


@pytest.mark.skipif(not core_environment_is_configured(), reason="requires isolated Core runtime")
def test_owner_management_preserves_frozen_research_and_receipts(tmp_path):
    settings = isolated_core_settings(tmp_path / "data")
    settings.data_mount.mkdir(parents=True)
    drop_product_schemas(settings)
    initialize_core(settings.database_url)
    try:
        days = publish_current_data(settings, market=momentum_market())
        issuer = _DeterministicOAuthIssuer()
        with TestClient(_app(settings, issuer)) as delegated:
            for token, expected in [(issuer.issue(), 403), ("invalid", 401)]:
                for method, path, fields in [
                    ("POST", "/api/research-folders", {"name": "private"}),
                    ("PATCH", "/api/research-folders/folder_default", {"name": "renamed"}),
                    ("DELETE", "/api/research-folders/folder_default", None),
                    ("PATCH", "/api/experiments/unknown", {"name": "renamed"}),
                    ("DELETE", "/api/experiments/unknown", None),
                    ("DELETE", "/api/forward-tests/unknown", None),
                ]:
                    headers = {"Authorization": "Bearer " + token}
                    if fields is None:
                        headers["Idempotency-Key"] = "denied"
                    body = {"json": {"request_id": "denied", **fields}} if fields else {}
                    res = delegated.request(method, path, headers=headers, **body)
                    assert res.status_code == expected, (method, path, res.text)
                    if expected == 403:
                        assert res.json()["error"]["code"] == "FORBIDDEN"
        with TestClient(create_initialized_test_app(settings)) as rest:
            anyio.run(_exercise, rest, settings, days, tmp_path)
    finally:
        drop_product_schemas(settings)


async def _exercise(rest, settings, days, tmp_path):
    folders = "/api/research-folders"
    create = {"request_id": "create", "name": "候选"}
    delete_key = {"Idempotency-Key": "delete"}
    async with _mcp_client(settings, tmp_path / "folders.log", enable_research_cancel=True) as mcp:

        async def read(name, args):
            value = await mcp.call_tool(name, args)
            assert not value.is_error, value.structured_content
            return value.structured_content

        assert rest.post(folders, json={**create, "name": " " + "a" * 200 + " "}).status_code == 422
        default = (await read("list_research_folders", {}))["items"]
        assert default == [{"folder_id": "folder_default", "name": "默认", "kind": "default"}]
        assert rest.delete(folders + "/folder_default", headers=delete_key).status_code == 409
        created = rest.post(folders, json=create)
        assert created.status_code == 201, created.text
        receipt = created.json()
        fid = receipt["folder_id"]
        assert rest.post(folders, json=create).json() == {**receipt, "replayed": True}
        assert rest.post(folders, json={**create, "name": "new"}).status_code == 409
        assert rest.post(folders, json={**create, "request_id": "duplicate"}).status_code == 409
        renamed = rest.patch(
            folders + "/" + fid, json={"request_id": "rename", "name": "复核"}
        ).json()
        assert renamed["folder_id"] == fid and renamed["name"] == "复核"
        page = rest.get(folders, params={"limit": 1}).json()
        second = await read("list_research_folders", {"limit": 1, "cursor": page["next_cursor"]})
        assert second["items"] == [{"folder_id": fid, "name": "复核", "kind": "regular"}]
        cat = rest.get("/api/catalog/entries", params={"ids": "close"}).json()
        factor = momentum(cat["catalog_ref"], cat["data_ref"], days)
        submit = {"request_id": "subject", "plan": factor["plan"], "run": factor["context"]["run"]}
        exp = rest.post("/api/experiments", json=submit).json()
        eid = exp["experiment_id"]
        path = "/api/experiments/" + eid
        assert rest.delete(path, headers=delete_key).status_code == 409
        assert_worker_succeeded(run_research_worker_once(settings))
        before = await read("get_experiment", {"id": eid})
        assert before["folder_id"] == "folder_default"
        moved = rest.patch(
            path, json={"request_id": "system", "folder_id": "folder_batch_research"}
        )
        assert moved.status_code == 200, moved.text
        visible = await read("list_research_folders", {})
        assert any(f["kind"] == "batch_system" for f in visible["items"])
        assert visible == rest.get(folders).json()
        edit = {
            "request_id": "organize",
            "name": "实验一",
            "folder_id": fid,
            "hypothesis": "当月假设",
        }
        assert rest.patch(path, json={"request_id": "empty"}).status_code == 422
        change = rest.patch(path, json=edit)
        assert change.status_code == 200, change.text
        assert rest.patch(path, json=edit).json() == {**change.json(), "replayed": True}
        assert rest.delete(folders + "/" + fid, headers=delete_key).status_code == 409
        after = await read("get_experiment", {"id": eid})
        assert after == rest.get(path).json()
        for key in ("plan_ref", "signals", "result_ref"):
            assert after[key] == before[key]
        found = await read(
            "list_experiments", {"filters": {"q": "当月假设"}, "select": ["hypothesis"]}
        )
        assert [r["experiment_id"] for r in found["items"]] == [eid]
        assert (
            rest.patch(path, json={"request_id": "clear", "hypothesis": None}).json()["hypothesis"]
            is None
        )
        assert not (await read("list_experiments", {"filters": {"q": "当月假设"}}))["items"]
        assert (
            rest.patch(path, json={"request_id": "missing", "folder_id": str(uuid4())}).status_code
            == 404
        )
        strategy = monthly_cash(cat, days)
        strategy["plan"]["task"]["strategy"]["policy"] = {
            "kind": "top_k_equal_weight",
            "score": {"signal_ref": before["signals"]["subject"]},
            "k": 1,
            "fee_budget": "within_target",
            "tie_break": "asset_id",
        }
        strategy["derived_from"] = {"kind": "experiment", "experiment_id": eid}
        origin = rest.post("/api/experiments", json=strategy).json()
        for _ in range(2):
            deleted = rest.delete(path, headers=delete_key)
            assert (deleted.status_code, deleted.content) == (204, b"")
        assert rest.get(path).status_code == 404
        assert await read("run_experiment", submit) == {**exp, "replayed": True}
        conflict = rest.post("/api/experiments", json={**submit, "name": "different"})
        assert conflict.status_code == 409
        assert rest.get(path).status_code == 404
        cancellable = {**submit, "request_id": "cancelled-subject"}
        cid = (await read("run_experiment", cancellable))["experiment_id"]
        cancel_request = {"id": cid, "request_id": "cancel-subject"}
        cancelled = await read("cancel_experiment", cancel_request)
        cancelled_path = "/api/experiments/" + cid
        assert (
            rest.delete(cancelled_path, headers={"Idempotency-Key": "delete-cancelled"}).status_code
            == 204
        )
        replay = rest.post(cancelled_path + "/cancel", json={"request_id": "cancel-subject"})
        assert replay.json() == {**cancelled, "replayed": True}
        derived = await read(
            "get_experiment", {"id": origin["experiment_id"], "include_plan": True}
        )
        assert derived["derived_from"] == strategy["derived_from"]
        assert (
            derived["resolved_signals"]["selection"]["signal_ref"] == before["signals"]["subject"]
        )
        for _ in range(2):
            assert rest.delete(folders + "/" + fid, headers=delete_key).status_code == 204
        assert rest.post(folders, json=create).json() == {**receipt, "replayed": True}

        batch = {
            "request_id": "one-member",
            "batch_kind": "factor_evaluation",
            "scope": {
                "data_ref": cat["data_ref"],
                "universe_ref": "top300",
                "period": factor["context"]["run"]["period"],
            },
            "items": [{"item_key": "one", "plan": deepcopy(factor["plan"])}],
        }
        accepted = await read("submit_research_batch", batch)
        assert rest.app.state.core_runtime.research_batches.process_next()
        done = await read("get_research_batch", {"id": accepted["batch_id"]})
        child = done["items"][0]
        assert child["state"] == "succeeded" and child["result_ref"]
        assert (
            rest.delete(
                "/api/experiments/" + child["experiment_id"],
                headers={"Idempotency-Key": "delete-child"},
            ).status_code
            == 204
        )
        still = await read("get_research_batch", {"id": accepted["batch_id"]})
        assert still["items"] == done["items"]
        assert rest.get("/api/results/" + child["result_ref"]).status_code == 404
