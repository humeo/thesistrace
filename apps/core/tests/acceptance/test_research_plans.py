from copy import deepcopy

import anyio
import pytest
from core_runtime import create_initialized_test_app, drop_product_schemas, isolated_core_settings
from fastapi.testclient import TestClient
from jsonschema import Draft202012Validator
from research_agent_mcp_runtime import publish_current_data
from test_core_research_agent_mcp_runs import _mcp_client

from thesistrace.entrypoints.runtime import core_environment_is_configured
from thesistrace.entrypoints.schema import initialize_core
from thesistrace.research_contract import tool_schema


@pytest.mark.skipif(not core_environment_is_configured(), reason="requires isolated Core runtime")
def test_historical_and_partial_previews_from_both_transports_are_read_only(tmp_path):
    settings = isolated_core_settings(tmp_path / "data")
    settings.data_mount.mkdir(parents=True)
    drop_product_schemas(settings)
    initialize_core(settings.database_url)
    try:
        sessions = publish_current_data(settings)
        with TestClient(create_initialized_test_app(settings)) as rest:
            anyio.run(_compare_previews, settings, rest, sessions, tmp_path)
            with rest.app.state.core_runtime.database.transaction() as tx:
                for table in ("runs", "admission_requests"):
                    assert not tx.execute(f"SELECT 1 FROM research_runs.{table} LIMIT 1").fetchone()
    finally:
        drop_product_schemas(settings)


def momentum(catalog_ref, data_ref, sessions):
    return {
        "plan": {
            "language_version": 1,
            "catalog_ref": catalog_ref,
            "task": {
                "kind": "factor_evaluation",
                "signal": {
                    "universe_ref": "top300",
                    "decision_at": "after_close",
                    "direction": "higher_is_better",
                    "expression": "rank(pct_change(close, 20))",
                    "neutralization": "none",
                    "missing": "exclude_and_count",
                },
                "label": {
                    "price": "adjusted_open",
                    "entry_offset_sessions": 1,
                    "holding_sessions": [5],
                },
                "metrics": ["mean_daily_rank_ic"],
            },
        },
        "context": {
            "mode": "historical",
            "run": {
                "data_ref": data_ref,
                "evidence_level": "detailed",
                "period": {"decision_from": sessions[20], "decision_to": sessions[26]},
            },
        },
    }


async def _compare_previews(settings, rest, sessions, tmp_path):
    validator = Draft202012Validator(tool_schema("validate_plan", "outputSchema"))
    catalog = rest.get("/api/catalog/entries", params={"ids": "close"}).json()
    request = momentum(catalog["catalog_ref"], catalog["data_ref"], sessions)
    async with _mcp_client(settings, tmp_path / "preview.stderr.log") as mcp:

        async def preview(arguments, status=200):
            http = rest.post("/api/research-plans/validate", json=arguments)
            assert http.status_code == status, http.text
            value = http.json()
            result = await mcp.call_tool("validate_plan", arguments)
            validator.validate(value)
            validator.validate(result.structured_content)
            if status == 200:
                assert result.structured_content == value
            else:
                assert result.structured_content["error"]["code"] == value["error"]["code"]
            return value

        first = await preview(request)
        assert first["valid"], first
        assert first["warmup_sessions"] == 20
        assert first["last_label_matures_at"] == sessions[32] + "T09:30:00+08:00"
        assert first["dependencies"] == [
            {"stage": "signal", "fields": ["close"], "rule_refs": ["top300"]},
            {"stage": "label", "fields": ["adjusted_open"], "rule_refs": []},
        ]
        assert first["estimate"] == {
            "sessions": 27,
            "max_assets": 51,
            "evidence_rows": 357,
            "evidence_bytes": None,
        }
        changed = deepcopy(request)
        period = changed["context"]["run"]["period"]
        period["observe_through"] = sessions[26] + "T07:00:00Z"
        assert await preview(changed) == first
        del period["observe_through"]
        period["decision_to"] = sessions[25]
        assert (await preview(changed))["compile_hash"] != first["compile_hash"]
        changed["context"]["run"]["data_ref"] = "absent"
        assert (await preview(changed, 409))["error"]["code"] == "DATA_REF_UNAVAILABLE"

        direct = deepcopy(request)
        direct["context"]["run"].pop("evidence_level")
        direct["plan"]["task"] = {
            "kind": "strategy_backtest",
            "strategy": {
                "schedule": {"at": "after_close", "rule": "every_session"},
                "policy": {"kind": "buy_notional", "asset": "000001.SZ", "amount": "1000.00",
                           "currency": "CNY", "fee_budget": "in_addition"},
                "execution": {"at": "next_open", "market_rules_ref": "cn_a_daily_lots_v1",
                              "cost_model_ref": "zero_costs_v1"},
            },
        }
        no_account = await preview(direct)
        assert no_account["issues"][0]["code"] == "INITIAL_STATE_REQUIRED"
        assert no_account["issues"][0]["path"] == "/context/run/initial_state"
        assert "compile_hash" not in no_account

        draft = {"context": {"mode": "draft"}, "plan": {"task": {"signal": {}}}}
        for expression, code in [
            ("unknown(close)", "UNKNOWN_OPERATOR"),
            ("future_return", "UNKNOWN_FIELD"),
            (False, "TYPE_MISMATCH"),
        ]:
            draft["plan"]["task"]["signal"]["expression"] = expression
            invalid = await preview(draft)
            assert not invalid["valid"]
            issue = invalid["issues"][0]
            assert issue["code"] == code and issue["path"] == "/plan/task/signal/expression"
            if code == "UNKNOWN_OPERATOR":
                assert issue["span"] == {"start": 0, "end": 7}
        draft["plan"]["task"]["signal"]["expression"] = "rank(pct_change(close, 20))"
        assert await preview(draft) == {"valid": True, "scope": "draft", "issues": []}

        publish_current_data(settings, previous=catalog["data_ref"], daily_fields=True)
        latest = rest.get("/api/catalog/entries", params={"ids": "close"}).json()["data_ref"]
        malformed = deepcopy(request)
        malformed["context"]["run"]["period"]["observe_through"] = "invalidZ"
        assert (await preview(malformed, 422))["error"]["code"] == "INVALID_INPUT"
        integral = deepcopy(request)
        integral["plan"]["task"]["label"]["holding_sessions"] = [5.0]
        assert await preview(integral) == first
        boundary = deepcopy(request)
        boundary["context"]["run"]["period"]["decision_to"] = sessions[-1]
        completed = await preview(boundary)
        assert completed["last_label_matures_at"] == "2026-11-23T09:30:00+08:00"
        partial = {"context": {"mode": "draft", "data_ref": catalog["data_ref"]},
                   "plan": {"task": {"signal": {"expression": "rank(pe)"}}}}
        assert (await preview(partial))["issues"][0]["code"] == "FIELD_UNAVAILABLE"
        partial["plan"]["task"] = {"metrics": ["not_registered"]}
        assert (await preview(partial))["issues"][0]["path"] == "/plan/task/metrics/0"
        partial["plan"]["task"] = {"metrcs": []}
        assert (await preview(partial))["issues"][0]["path"] == "/plan/task/metrcs"
        different_snapshot = deepcopy(request)
        different_snapshot["context"]["run"]["data_ref"] = latest
        assert latest != catalog["data_ref"]
        assert (await preview(different_snapshot))["compile_hash"] != first["compile_hash"]
        assert await preview(request) == first
