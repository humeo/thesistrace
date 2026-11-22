from copy import deepcopy

import anyio
import pytest
from core_runtime import create_initialized_test_app, drop_product_schemas, isolated_core_settings
from fastapi.testclient import TestClient
from jsonschema import Draft202012Validator
from research_agent_mcp_runtime import (
    assert_worker_succeeded,
    publish_current_data,
    run_research_worker_once,
)
from test_core_research_agent_mcp_runs import _mcp_client
from test_research_plans import momentum

from thesistrace.entrypoints.runtime import core_environment_is_configured
from thesistrace.entrypoints.schema import initialize_core
from thesistrace.research_contract import tool_schema


@pytest.mark.skipif(not core_environment_is_configured(), reason="requires isolated Core runtime")
def test_both_clients_can_submit_replay_and_follow_the_same_experiment(tmp_path):
    settings = isolated_core_settings(tmp_path / "data")
    settings.data_mount.mkdir(parents=True)
    drop_product_schemas(settings)
    initialize_core(settings.database_url)
    try:
        sessions = publish_current_data(settings)
        with TestClient(create_initialized_test_app(settings)) as rest:
            anyio.run(_exercise_experiments, rest, settings, sessions, tmp_path)
    finally:
        drop_product_schemas(settings)


async def _exercise_experiments(rest, settings, sessions, tmp_path):
    info = rest.get("/api/catalog/entries", params={"ids": "close"}).json()
    request = momentum(info["catalog_ref"], info["data_ref"], sessions)
    request["context"]["run"]["evidence_level"] = "standard"
    preview = rest.post("/api/research-plans/validate", json=request).json()
    arguments = {
        "request_id": "momentum-one",
        "name": "20 sessions",
        "hypothesis": "persistence",
        "plan": request["plan"],
        "run": request["context"]["run"],
        "expected_compile_hash": preview["compile_hash"],
    }

    def submit(value, status=202):
        r = rest.post("/api/experiments", json=value)
        assert r.status_code == status, r.text
        Draft202012Validator(tool_schema("run_experiment", "outputSchema")).validate(r.json())
        return r.json()

    def detail(id, include=False):
        r = rest.get(f"/api/experiments/{id}", params={"include_plan": include})
        assert r.status_code == 200, r.text
        Draft202012Validator(tool_schema("get_experiment", "outputSchema")).validate(r.json())
        return r.json()

    async with _mcp_client(settings, tmp_path / "experiment.stderr.log") as mcp:

        async def call(tool, arguments):
            result = await mcp.call_tool(tool, arguments)
            value = result.structured_content
            Draft202012Validator(tool_schema(tool, "outputSchema")).validate(value)
            return value

        wrong = {**arguments, "expected_compile_hash": "0" * 64}
        assert submit(wrong, 409)["error"]["code"] == "COMPILE_HASH_MISMATCH"
        assert (await call("run_experiment", wrong))["error"]["code"] == "COMPILE_HASH_MISMATCH"
        first = await call("run_experiment", arguments)
        assert first["state"] == "queued" and not first["replayed"]
        id = first["experiment_id"]
        assert list(first["signals"]) == ["subject"]
        initial = detail(id, True)
        assert initial == await call("get_experiment", {"id": id, "include_plan": True})
        assert initial["state"] == "queued" and initial["result_ref"] is None
        assert initial["plan_ref"] == first["plan_ref"]
        assert initial["plan"]["task"]["signal"] == {"signal_ref": first["signals"]["subject"]}
        assert (
            initial["resolved_signals"]["subject"]["definition"]
            == request["plan"]["task"]["signal"]
        )
        assert initial["hypothesis"] == arguments["hypothesis"]
        assert "plan" not in detail(id)
        repeated = deepcopy(arguments)
        repeated["run"]["period"]["observe_through"] = sessions[26] + "T15:00:00+08:00"
        assert submit(repeated) == {**first, "replayed": True}
        assert (
            submit({**arguments, "name": "changed"}, 409)["error"]["code"] == "IDEMPOTENCY_CONFLICT"
        )
        assert_worker_succeeded(run_research_worker_once(settings))
        published = await call("get_experiment", {"id": id})
        assert published["state"] == "succeeded" and published["result_ref"], published
        assert submit(arguments) == {**first, "replayed": True}
        second_args = {
            **arguments,
            "request_id": "momentum-two",
            "plan": {"plan_ref": first["plan_ref"]},
        }
        second = submit(second_args)
        assert second["experiment_id"] != id and second["signals"] == first["signals"]
        assert (await call("run_experiment", second_args)) == {**second, "replayed": True}
        assert (await call("get_experiment", {"id": second["experiment_id"]}))["state"] == "queued"
        with rest.app.state.core_runtime.database.transaction() as tx:
            assert tx.execute("SELECT count(*) AS n FROM research_runs.runs").fetchone()["n"] == 2
