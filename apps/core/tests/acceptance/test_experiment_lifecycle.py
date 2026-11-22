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
        ref = published["result_ref"]
        manifest = await call("read_result", {"result_ref": ref})
        http_manifest = rest.get(f"/api/results/{ref}")
        assert http_manifest.status_code == 200, http_manifest.text
        assert manifest == http_manifest.json()
        assert manifest["owner"] == {"kind": "experiment", "experiment_id": id}
        assert (
            manifest["plan_ref"] == first["plan_ref"] and manifest["data_ref"] == info["data_ref"]
        )
        assert {t["name"] for t in manifest["tables"]} == {
            "factor_summary",
            "factor_daily_stats",
            "factor_missing_counts",
            "factor_samples",
        }
        assert manifest["coverage"]["eligible"] == 357 and manifest["coverage"]["paired"] == 51
        assert [metric["key"] for metric in manifest["metrics"]] == [
            {"id": "mean_daily_rank_ic", "version": "1"}
        ]
        summary = await call("read_result", {"result_ref": ref, "table": "factor_summary"})
        assert summary["rows"][0]["values"]["valid_sessions"] == 0
        assert summary["rows"][0]["values"]["reason"] == "no_valid_sessions"
        projection = ["session", "eligible", "scored", "labeled", "paired"]
        daily_args = {
            "result_ref": ref,
            "table": "factor_daily_stats",
            "select": projection,
            "limit": 1,
        }
        page1 = await call("read_result", daily_args)
        assert page1["rows"] == [
            {
                "evidence_ref": next(t["evidence_ref"] for t in manifest["tables"]
                                     if t["name"] == "factor_samples"),
                "values": {
                    "session": sessions[20],
                    "eligible": 51,
                    "scored": 51,
                    "labeled": 51,
                    "paired": 51,
                }
            }
        ]
        page2 = rest.get(
            f"/api/results/{ref}/tables/factor_daily_stats",
            params={
                "select": projection,
                "cursor": page1["next_cursor"],
                "limit": 1,
            },
        )
        assert page2.status_code == 200, page2.text
        assert page2.json()["rows"][0]["values"]["session"] == sessions[21]
        assert page2.json()["rows"][0]["values"]["paired"] == 0
        reasons = await call(
            "read_result",
            {
                "result_ref": ref,
                "table": "factor_missing_counts",
                "where": {"session": sessions[21], "stage": "label"},
            },
        )
        assert reasons["rows"][0]["values"]["count"] == 51
        miss = rest.get(
            f"/api/results/{ref}/tables/factor_daily_stats", params={"select": "unknown"}
        )
        assert miss.status_code == 422 and miss.json()["error"]["code"] == "INVALID_INPUT"
        stale = {**arguments, "run": {**arguments["run"], "data_ref": "no-longer-present"}}
        assert submit(stale, 409)["error"]["code"] == "IDEMPOTENCY_CONFLICT"
        wrong_view = rest.get(f"/api/experiments/{id}", params={"include_plans": True})
        assert wrong_view.status_code == 422
        assert (await call("get_experiment", {"id": id, "include_plans": True}))["error"][
            "code"
        ] == "INVALID_INPUT"
        with pytest.MonkeyPatch.context() as patch:
            from thesistrace.data.admission import DatasetAdmissionService

            patch.setattr(DatasetAdmissionService, "resolve", lambda self, ref: None)
            assert submit(arguments) == {**first, "replayed": True}
        await _restricted_reads(rest, settings, id, ref)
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


def _wait_at_prepared_result(settings, pipe):
    """Expose the staged object reference, then let the parent kill this Worker."""
    from thesistrace.entrypoints.runtime import open_core_runtime

    with open_core_runtime(settings) as runtime:
        prepare = runtime.publication.prepare

        def prepare_and_wait(**arguments):
            result = prepare(**arguments)
            if result.kind == "research.result":
                pipe.send(result.manifest_sha256)
                pipe.recv()
            return result

        runtime.publication.prepare = prepare_and_wait
        runtime.research_runs.process_next()


@pytest.mark.skipif(not core_environment_is_configured(), reason="requires isolated Core runtime")
def test_concurrent_submission_and_worker_loss_before_result_commit(tmp_path):
    from concurrent.futures import ThreadPoolExecutor
    from multiprocessing import get_context
    from threading import Barrier

    settings = isolated_core_settings(tmp_path / "data")
    settings.data_mount.mkdir(parents=True)
    drop_product_schemas(settings)
    initialize_core(settings.database_url)
    try:
        sessions = publish_current_data(settings)
        with TestClient(create_initialized_test_app(settings)) as rest:
            info = rest.get("/api/catalog/entries", params={"ids": "close"}).json()
            draft = momentum(info["catalog_ref"], info["data_ref"], sessions)
            args = {
                "request_id": "race",
                "plan": draft["plan"],
                "run": {**draft["context"]["run"], "evidence_level": "standard"},
            }
            barrier = Barrier(2)

            def submit():
                barrier.wait(timeout=10)
                response = rest.post("/api/experiments", json=args)
                assert response.status_code == 202, response.text
                return response.json()

            with ThreadPoolExecutor(max_workers=2) as pool:
                receipts = [f.result() for f in [pool.submit(submit), pool.submit(submit)]]
            experiment_id = receipts[0]["experiment_id"]
            assert {r["experiment_id"] for r in receipts} == {experiment_id}
            assert {r["replayed"] for r in receipts} == {True, False}
            ctx = get_context("spawn")
            reader, child = ctx.Pipe()
            worker = ctx.Process(target=_wait_at_prepared_result, args=(settings, child))
            worker.start()
            child.close()
            try:
                assert reader.poll(40), "Worker did not finish staging the result"
                staged = reader.recv()
                before = rest.get(f"/api/experiments/{experiment_id}").json()
                assert (before["state"], before["result_ref"]) == ("running", None)
                hidden = rest.get(f"/api/results/{staged}")
                assert hidden.status_code == 404 and hidden.json()["error"]["code"] == "NOT_FOUND"
            finally:
                worker.kill()
                worker.join(timeout=10)
                reader.close()
            assert worker.exitcode is not None and worker.exitcode != 0
            with rest.app.state.core_runtime.database.transaction() as tx:
                assert (
                    tx.execute(
                        "UPDATE research_runs.attempts "
                        "SET lease_expires_at=now()-interval '1 second' "
                        "WHERE run_id=%s AND status='running'",
                        (experiment_id,),
                    ).rowcount
                    == 1
                )
            assert_worker_succeeded(run_research_worker_once(settings))
            after = rest.get(f"/api/experiments/{experiment_id}").json()
            assert after["state"] == "succeeded"
            published = rest.get(f"/api/results/{after['result_ref']}")
            assert (
                published.status_code == 200
                and published.json()["result_ref"] == after["result_ref"]
            )
            with rest.app.state.core_runtime.database.transaction() as tx:
                assert (
                    tx.execute(
                        "SELECT count(*) AS n FROM research_runs.attempts "
                        "WHERE run_id=%s AND status='succeeded'",
                        (experiment_id,),
                    ).fetchone()["n"]
                    == 1
                )
    finally:
        drop_product_schemas(settings)


async def _restricted_reads(rest, settings, id, ref):
    from uuid import uuid4

    from core_runtime import TEST_RESEARCHER
    from test_core_research_agent_mcp_http import _app, _DeterministicOAuthIssuer
    from test_core_research_agent_mcp_http import _mcp_client as http_mcp

    from thesistrace.entrypoints.http import research_session_actor
    from thesistrace.research_access import ResearchActor, ResearchScope

    grant = frozenset({ResearchScope.TRACKING_READ})
    delegate = ResearchActor(
        subject="test", researcher_id=TEST_RESEARCHER.researcher_id, scopes=grant
    )
    issuer = _DeterministicOAuthIssuer()
    app = _app(settings, issuer)
    token = issuer.issue(scopes=(ResearchScope.TRACKING_READ.value,))
    rest.app.dependency_overrides[research_session_actor] = lambda: delegate
    try:
        async with app.router.lifespan_context(app), http_mcp(app, token) as client:
            for op, args, path in (
                ("get_experiment", {"id": id}, f"/api/experiments/{id}"),
                ("read_result", {"result_ref": ref}, f"/api/results/{ref}"),
            ):
                denied = rest.get(path)
                response = await client.call_tool(op, args)
                assert (denied.status_code, denied.json()["error"]["code"]) == (403, "FORBIDDEN")
                assert (
                    response.is_error
                    and response.structured_content["error"]["code"] == "FORBIDDEN"
                )
                absent = str(uuid4())
                hidden = rest.get(path.rsplit("/", 1)[0] + "/" + absent)
                response = await client.call_tool(op, dict.fromkeys(args, absent))
                assert (hidden.status_code, hidden.json()["error"]["code"]) == (404, "NOT_FOUND")
                assert (
                    response.is_error
                    and response.structured_content["error"]["code"] == "NOT_FOUND"
                )
        foreign = delegate.model_copy(update={"researcher_id": uuid4()})
        rest.app.dependency_overrides[research_session_actor] = lambda: foreign
        assert rest.get(f"/api/experiments/{id}").status_code == 404
        assert rest.get(f"/api/results/{ref}").status_code == 404
    finally:
        rest.app.dependency_overrides.pop(research_session_actor)
