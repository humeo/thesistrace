import json
from datetime import date

import anyio
import pytest
from core_runtime import (
    TEST_RESEARCHER,
    create_initialized_test_app,
    drop_product_schemas,
    isolated_core_settings,
)
from fastapi.testclient import TestClient
from psycopg.types.json import Jsonb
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


@pytest.fixture
def ranked_backend(tmp_path):
    if not core_environment_is_configured():
        pytest.skip("requires isolated Core runtime")
    settings = isolated_core_settings(tmp_path / "market")
    settings.data_mount.mkdir(parents=True)
    drop_product_schemas(settings)
    initialize_core(settings.database_url)
    try:
        days = publish_current_data(settings, market=momentum_market(session_count=90))
        with TestClient(create_initialized_test_app(settings)) as rest:
            yield rest, settings, days, tmp_path
    finally:
        drop_product_schemas(settings)


def test_all_published_horizons_can_rank_and_open_their_original_report(ranked_backend):
    rest, settings, days, _ = ranked_backend
    catalog = rest.get("/api/catalog/entries", params={"ids": "mean_daily_rank_ic"}).json()
    metric = catalog["items"][0]["detail"]["metric_key"]
    draft = momentum(catalog["catalog_ref"], catalog["data_ref"], days)
    draft["plan"]["task"]["label"]["holding_sessions"] = list(range(1, 66))
    run = {
        **draft["context"]["run"],
        "evidence_level": "standard",
        "period": {"decision_from": days[20], "decision_to": days[86]},
    }
    response = rest.post(
        "/api/experiments", json={"request_id": "all-horizons", "plan": draft["plan"], "run": run}
    )
    assert response.status_code == 202, response.text
    assert_worker_succeeded(run_research_worker_once(settings))
    detail = rest.get("/api/experiments/" + response.json()["experiment_id"]).json()
    assert detail["state"] == "succeeded", detail
    assert [v["key"]["horizon_sessions"] for v in detail["metrics"]] == list(range(1, 65))
    request = {"key": {**metric, "horizon_sessions": 65}}
    response = rest.get("/api/experiments", params={"metric": json.dumps(request)})
    assert response.status_code == 200, response.text
    (row,) = response.json()["items"]
    (value,) = row["metrics"]
    assert row["result_ref"] == detail["result_ref"]
    assert value["key"] == {**request["key"], "period": {"from": days[20], "to": days[86]}}
    assert value["value"] == pytest.approx(0.997330, abs=1e-6)
    ref = row["result_ref"]
    seen, cursor = [], None
    while True:
        query = {"limit": 25, **({"cursor": cursor} if cursor else {})}
        page = rest.get(f"/api/results/{ref}/tables/factor_summary", params=query).json()
        seen.extend(r["values"] for r in page["rows"])
        cursor = page["next_cursor"]
        if not cursor:
            break
    assert sorted(r["horizon_sessions"] for r in seen) == list(range(1, 66))
    assert next(r["value"] for r in seen if r["horizon_sessions"] == 65) == value["value"]


def test_paging_freezes_published_rows_and_metric_query_across_transports(ranked_backend):
    rest, settings, _, tmp_path = ranked_backend
    anyio.run(_ranking_pages, rest, settings, tmp_path)


async def _ranking_pages(rest, settings, tmp_path):
    db = rest.app.state.core_runtime.database
    catalog = rest.get("/api/catalog/entries", params={"ids": "mean_daily_rank_ic"}).json()
    key = {**catalog["items"][0]["detail"]["metric_key"], "horizon_sessions": 5}
    year = {"from": "2025-01-02", "to": "2025-12-31"}
    half = {**year, "to": "2025-06-30"}

    def fixture(record, metric, period, day, state="succeeded"):
        # Fixed report projections isolate query ordering from numerical factor estimation.
        frozen = {
            "run": {
                "period": {"decision_from": period["from"], "decision_to": period["to"]},
                "data_ref": catalog["data_ref"],
            },
            "plan_ref": "same-factor",
        }
        immutable = {
            "research_kind": "factor_evaluation",
            "research_plan": frozen,
            "hypothesis": "动量-%",
            "universe": "top300",
        }
        values = [
            {
                "key": {**key, "period": period},
                "value": metric,
                "unit": "ratio",
                "reason": None if metric is not None else "no_valid_sessions",
            }
        ]
        owner = TEST_RESEARCHER.researcher_id
        with db.transaction() as tx:
            tx.execute(
                "INSERT INTO research_runs.run_ownership(researcher_id,run_id) VALUES(%s,%s)",
                (owner, record),
            )
            tx.execute(
                "INSERT INTO research_runs.runs(researcher_id,id,folder_id,name,"
                "requested_start_date,requested_end_date,status,immutable_input,"
                "report_metrics,created_at,hypothesis) "
                "VALUES(%s,%s,'folder_default',%s,%s,%s,%s,%s,%s,%s,%s)",
                (
                    owner,
                    record,
                    record,
                    period["from"],
                    period["to"],
                    state,
                    Jsonb(immutable),
                    Jsonb(values),
                    date(2026, 1, day),
                    immutable["hypothesis"],
                ),
            )

    for args in [
        ("half", 0.08, half, 1),
        ("year", 0.06, year, 2),
        ("tie", 0.06, year, 3),
        ("zero", 0, year, 4),
        ("missing", None, year, 5),
        ("waiting", 0.99, year, 6, "queued"),
    ]:
        fixture(*args)

    def read(query):
        return rest.get(
            "/api/experiments",
            params={k: json.dumps(v) if isinstance(v, dict) else v for k, v in query.items()},
        )

    async with _mcp_client(settings, tmp_path / "rank.stderr.log") as mcp:

        async def call(query):
            result = await mcp.call_tool("list_experiments", query)
            assert not result.is_error, result.structured_content
            return result.structured_content

        normal = read({}).json()
        assert [row["experiment_id"] for row in normal["items"]] == [
            "waiting",
            "missing",
            "zero",
            "tie",
            "year",
            "half",
        ]
        metric = {"key": key, "min": 0}
        base = {"metric": metric, "filters": {"q": "动量-%", "kinds": ["factor_evaluation"]}}
        full = read(base).json()
        assert full == await call(base)
        assert [(r["experiment_id"], r["metrics"][0]["value"]) for r in full["items"]] == [
            ("half", 0.08),
            ("tie", 0.06),
            ("year", 0.06),
            ("zero", 0),
        ]
        exact = read({"metric": {"key": {**key, "period": year}}}).json()["items"]
        assert [r["experiment_id"] for r in exact] == ["tie", "year", "zero"]
        assert (
            read({"metric": {"key": {**key, "period": {**year, "to": "2025-03-21"}}}}).json()[
                "items"
            ]
            == []
        )
        ascending = await call(
            {**base, "select": ["name"], "order_by": {"field": "metric", "direction": "asc"}}
        )
        assert ascending["items"][0] == {
            "experiment_id": "zero",
            "state": "succeeded",
            "name": "zero",
        }
        from concurrent.futures import ThreadPoolExecutor

        with ThreadPoolExecutor(max_workers=2) as pool:
            requests = [pool.submit(read, {**base, "limit": 1}) for _ in range(2)]
            responses = [job.result() for job in requests]
            assert all(response.status_code == 200 for response in responses)
            page = responses[0].json()
            assert page["items"] == full["items"][:1]
        with db.transaction() as tx:
            assert (
                tx.execute("SELECT count(*) n FROM research_runs.list_snapshot_rows").fetchone()[
                    "n"
                ]
                == 4
            )
        fixture("better", 0.9, year, 7)
        with db.transaction() as tx:
            tx.execute("DELETE FROM research_runs.runs WHERE id='year'")
        more = await call(
            {
                **base,
                "limit": 20,
                "cursor": page["next_cursor"],
                "metric": {**metric, "min": 0.0},
                "order_by": {"field": "metric", "direction": "desc"},
            }
        )
        assert more["items"] == full["items"][1:]
        assert read({**base, "cursor": page["next_cursor"], "select": ["name"]}).status_code == 422
        assert read(base).json()["items"][0]["experiment_id"] == "better"
        with db.transaction() as tx:
            tx.execute("UPDATE research_runs.list_snapshots SET expires_at=now()")
        expired = read({**base, "cursor": page["next_cursor"]})
        assert expired.status_code == 410 and expired.json()["error"]["code"] == "CURSOR_EXPIRED"
        assert read({"limit": 101}).status_code == 422
        for filters, path in (
            ({"q": "a\x00b"}, "/filters/q"),
            (
                {"decision_period": {"from": year["to"], "to": year["from"]}},
                "/filters/decision_period",
            ),
        ):
            http = read({"filters": filters})
            assert http.status_code == 422 and http.json()["error"]["path"] == path
            refused = await mcp.call_tool("list_experiments", {"filters": filters})
            assert refused.is_error and refused.structured_content["error"]["path"] == path
        index = rest.get("/api/catalog/entries", params={"ids": "benchmark_return"}).json()
        assert index["items"][0]["detail"]["metric_key"] == {
            "id": "benchmark_return",
            "version": "close-1",
        }
        from thesistrace.publication import PublicationMaintenance
        from thesistrace.research_run.lists import expire_one_list_snapshot

        with db.transaction() as tx:
            tx.execute(
                "UPDATE publication.maintenance_state SET next_due_at=now()+interval '1 day'"
            )
            tx.execute(
                "UPDATE publication.maintenance_state SET next_due_at=now() "
                "WHERE job='holding_expiry'"
            )
        # This job only expires database references; object reads belong to other maintenance jobs.
        maintenance = PublicationMaintenance(
            db, None, bucket=settings.s3_bucket, expire_related=expire_one_list_snapshot,
        )
        assert maintenance.run_once()["processed"] >= 1
        with db.transaction() as tx:
            assert not tx.execute(
                "SELECT 1 FROM research_runs.list_snapshot_rows LIMIT 1"
            ).fetchone()
