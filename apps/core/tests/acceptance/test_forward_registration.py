from datetime import datetime

import anyio
import pytest
from core_runtime import create_initialized_test_app, drop_product_schemas, isolated_core_settings
from fastapi.testclient import TestClient
from research_agent_mcp_runtime import publish_current_data
from test_core_research_agent_mcp_runs import _mcp_client
from test_momentum_research import momentum_market
from test_policy_backtest import monthly_cash

from thesistrace.entrypoints.runtime import core_environment_is_configured
from thesistrace.entrypoints.schema import initialize_core
from thesistrace.research_authoring.catalog import DATA_SOURCE
from thesistrace.research_authoring.forward import first_open_session
from thesistrace.research_authoring.plans import exchange_sessions


@pytest.mark.parametrize(
    ("instant", "expected"),
    [
        ("2025-03-07T14:59:59+08:00", "2025-03-07"),
        ("2025-03-07T15:00:00+08:00", "2025-03-10"),
        ("2025-03-08T09:00:00+08:00", "2025-03-10"),
    ],
)
def test_first_trading_day(instant, expected):
    assert (
        first_open_session(datetime.fromisoformat(instant), exchange_sessions()).isoformat()
        == expected
    )


@pytest.mark.skipif(not core_environment_is_configured(), reason="requires isolated Core runtime")
def test_register_without_running_or_copying_a_backtest(tmp_path):
    settings = isolated_core_settings(tmp_path / "data")
    settings.data_mount.mkdir(parents=True)
    drop_product_schemas(settings)
    initialize_core(settings.database_url)
    try:
        days = publish_current_data(settings, market=momentum_market())
        with TestClient(create_initialized_test_app(settings)) as rest:
            anyio.run(_registration, rest, settings, days, tmp_path)
    finally:
        drop_product_schemas(settings)


async def _registration(rest, settings, days, tmp_path):
    cat = rest.get("/api/catalog/entries", params={"ids": "close"}).json()
    backtest = monthly_cash(cat, days)
    start = {
        "request_id": "register",
        "plan": backtest["plan"],
        "data_source_ref": DATA_SOURCE,
        "initial_state": backtest["run"]["initial_state"],
    }
    coordinator = rest.app.state.core_runtime.forward_tests
    coordinator.clock = lambda: datetime.fromisoformat("2025-03-07T15:00:00+08:00")
    accepted = rest.post("/api/forward-tests", json=start)
    assert accepted.status_code == 201, accepted.text
    receipt = accepted.json()
    assert receipt["first_session"] == "2025-03-10"
    tid = receipt["forward_test_id"]
    async with _mcp_client(settings, tmp_path / "forward.log") as mcp:

        async def call(tool, args):
            response = await mcp.call_tool(tool, args)
            assert not response.is_error, response.structured_content
            return response.structured_content

        assert await call("start_forward_test", start) == {**receipt, "replayed": True}
        detail = await call("get_forward_test", {"id": tid, "include_plan": True})
        assert (
            detail == rest.get("/api/forward-tests/" + tid, params={"include_plan": "true"}).json()
        )
        assert (
            detail["plan"]["task"]["strategy"]["policy"]
            == backtest["plan"]["task"]["strategy"]["policy"]
        )
        assert detail["plan"]["task"]["strategy"]["execution"]["unfilled"] == "cancel_remainder"
        assert detail["initial_state"] == start["initial_state"]
        for field in ("result_ref", "decision_through", "last_advance"):
            assert detail[field] is None
        assert (await call("list_experiments", {}))["items"] == []
        assert (await call("get_forward_test", {"id": tid, "view": "publications"}))["items"] == []
        assert (await call("list_forward_tests", {}))["items"][0]["forward_test_id"] == tid
        frozen_only = {
            **start,
            "request_id": "register-frozen",
            "plan": {"plan_ref": receipt["plan_ref"]},
        }
        assert rest.post("/api/forward-tests", json=frozen_only).status_code == 429
        assert detail["data_through"] == days[-1]
        history = rest.post("/api/experiments", json=backtest)
        assert history.status_code == 202, history.text
        by_ref = {**start, "request_id": "frozen", "plan": {"plan_ref": history.json()["plan_ref"]}}
        assert rest.post("/api/forward-tests", json=by_ref).status_code == 429
        quota = coordinator.quota_policy
        coordinator.quota_policy = lambda owner: quota(owner).model_copy(
            update={"active_daily_track_limit": 2}
        )
        second = rest.post("/api/forward-tests", json=by_ref)
        assert second.status_code == 201, second.text
        from_reference = await call("start_forward_test", by_ref)
        assert from_reference == {**second.json(), "replayed": True}
        assert from_reference["plan_ref"] == receipt["plan_ref"]
        assert from_reference["forward_test_id"] != tid
        snapshot_start = {
            **start,
            "initial_state": {"kind": "snapshot", "account_ref": "account.1"},
        }
        assert rest.post("/api/forward-tests", json=snapshot_start).status_code == 422
        current = rest.get("/api/forward-tests/" + tid).json()
        assert current["result_ref"] is None and "plan" not in current


def test_only_formula_inputs_require_warmup_history():
    from datetime import date
    from types import SimpleNamespace

    from thesistrace.data.models import DatasetCoverage
    from thesistrace.research_authoring.forward_refresh import _ready_sessions

    days = tuple(date(2025, 9, day) for day in (16, 17, 18))
    snapshot = SimpleNamespace(
        data_through_session=days[-1],
        research_sessions=days,
        family_coverage={
            "equity.eod_price": DatasetCoverage(start=days[0], end=days[-1]),
            "equity.industry_membership": DatasetCoverage(start=days[-1], end=days[-1]),
        },
        available_field_ids={"price.close.adjusted"},
        family_gap_ranges={},
        family_published_through={},
        available_universe_sessions=lambda universe, sessions: sessions,
    )
    origin = {
        "warmup_sessions": 2,
        "field_lookbacks": {"close": 2},
        "dependencies": [
            {"stage": "signal", "fields": ["close", "industry_membership"], "rule_refs": ["top300"]}
        ],
    }
    track = {"origin": origin, "first_session": days[-1], "decision_through": None}
    now = datetime.fromisoformat("2025-09-18T16:00:00+08:00")
    assert _ready_sessions(track, snapshot, now) == ([days[-1]], None)
    origin["field_lookbacks"]["industry_membership"] = 2
    days_ready, gap = _ready_sessions(track, snapshot, now)
    assert not days_ready and gap["missing_input"] == {
        "session": "2025-09-16",
        "catalog_id": "industry_membership",
    }
    del origin["field_lookbacks"]["industry_membership"]
    snapshot.available_universe_sessions = lambda universe, sessions: sessions - {"2025-09-18"}
    assert _ready_sessions(track, snapshot, now)[1]["missing_input"]["catalog_id"] == "top300"
