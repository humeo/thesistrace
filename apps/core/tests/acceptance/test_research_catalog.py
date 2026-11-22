from datetime import UTC, datetime
from pathlib import Path

import anyio
import pytest
from core_runtime import create_initialized_test_app, drop_product_schemas, isolated_core_settings
from fastapi.testclient import TestClient
from jsonschema import Draft202012Validator
from research_agent_mcp_runtime import publish_current_data
from test_core_current_head_research_run_execution import _publish_composite_head
from test_core_research_agent_mcp_runs import _mcp_client

from thesistrace.data import DatasetLifecycle, MountedGenerationStore
from thesistrace.entrypoints.runtime import core_environment_is_configured
from thesistrace.entrypoints.schema import initialize_core
from thesistrace.fixture import build_minimal_canonical_fixture
from thesistrace.research_contract import tool_schema


@pytest.mark.skipif(not core_environment_is_configured(), reason="requires isolated Core runtime")
def test_catalog_shares_snapshot_definitions_and_cursors_between_transports(tmp_path: Path):
    settings = isolated_core_settings(tmp_path / "data")
    settings.data_mount.mkdir(parents=True)
    drop_product_schemas(settings)
    initialize_core(settings.database_url)
    try:
        sessions = publish_current_data(settings)
        with TestClient(create_initialized_test_app(settings)) as rest:
            anyio.run(_query_catalog, settings, rest, sessions, tmp_path)
    finally:
        drop_product_schemas(settings)


async def _query_catalog(settings, rest, sessions, tmp_path):
    validator = Draft202012Validator(tool_schema("lookup_catalog", "outputSchema"))

    def get(**params):
        response = rest.get("/api/catalog/entries", params=params)
        result = response.json()
        validator.validate(result)
        return response.status_code, result

    async with _mcp_client(settings, tmp_path / "catalog.stderr.log") as mcp:
        async def lookup(**params):
            result = await mcp.call_tool("lookup_catalog", params)
            validator.validate(result.structured_content)
            return result.structured_content

        status, page = get(q="收盘", kinds=["field"])
        assert status == 200
        assert "close" in {entry["id"] for entry in page["items"]}
        assert all("detail" not in entry for entry in page["items"])
        assert page == await lookup(q="收盘", kinds=["field"])
        frozen = {"data_ref": page["data_ref"], "catalog_ref": page["catalog_ref"]}
        requested = {"ids": ["close", "mean_daily_rank_ic", "ts_mean"], **frozen}
        status, details = get(**requested)
        assert status == 200
        assert details == await lookup(**requested)
        definitions = {item["id"]: item["detail"] for item in details["items"]}
        assert definitions["close"]["coverage"] == {
            "available_from": sessions[0], "available_to": sessions[-1],
            "published_through": sessions[-1], "known_gaps": [],
        }
        assert definitions["close"]["known_at"] == "after_close"
        assert definitions["close"]["unit"] == "CNY/share"
        assert definitions["close"]["missing_rule"]
        assert definitions["mean_daily_rank_ic"]["metric_key"] == {
            "id": "mean_daily_rank_ic", "version": "1",
        }
        assert definitions["ts_mean"]["signature"] == "ts_mean(series, window)"
        unpinned_page = get(kinds=["operator"], limit=1)[1]
        first = get(**requested, limit=1)[1]
        second = await lookup(**requested, limit=1, cursor=first["next_cursor"])
        third = get(**requested, limit=1, cursor=second["next_cursor"])[1]
        assert first["items"] + second["items"] + third["items"] == details["items"]
        assert third["next_cursor"] is None
        assert get(q="rank", cursor=first["next_cursor"])[1]["error"]["code"] == "INVALID_INPUT"
        invalid = {"ids": ["close"], "q": "close"}
        assert get(**invalid)[1]["error"]["code"] == (await lookup(**invalid))["error"]["code"]

        generation = MountedGenerationStore(settings.data_mount).materialize(
            build_minimal_canonical_fixture(), prepared_at=datetime(2026, 8, 9, tzinfo=UTC),
            source_name="catalog-test", source_lineage={"fixture": "replacement"},
        )
        candidate = generation.manifest_sha256
        assert get(data_ref=candidate)[0] == 409
        assert (await lookup(data_ref=candidate))["error"]["code"] == "DATA_REF_UNAVAILABLE"
        lifecycle = DatasetLifecycle(rest.app.state.core_runtime.database, settings.data_mount)
        lifecycle.protect_candidate(
            operation_id="replace-head", generation_manifest_sha256=candidate, lease_seconds=60,
        )
        lifecycle.compare_and_swap_head(
            expected_generation_manifest_sha256=page["data_ref"],
            candidate_generation_manifest_sha256=candidate, operation_id="replace-head",
        )
        assert get(ids=["close"])[1]["data_ref"] == candidate
        assert (await lookup(ids=[candidate], data_ref=page["data_ref"]))["items"] == []
        versions = await lookup(kinds=["dataset"])
        assert {row["id"] for row in versions["items"]} == {page["data_ref"], candidate}
        historic = await lookup(ids=[page["data_ref"]], kinds=["dataset"])
        assert historic["items"][0]["detail"]["coverage"] == definitions["close"]["coverage"]
        continued = await lookup(kinds=["operator"], limit=1, cursor=unpinned_page["next_cursor"])
        assert continued["data_ref"] == page["data_ref"]
        assert continued["items"] != unpinned_page["items"]
        for term in (" ", "ß" * 256):
            assert (await lookup(q=term, ids=["close"]))["error"]["code"] == "INVALID_INPUT"
            assert (await lookup(q=term, kinds=["metric"])) == get(q=term, kinds=["metric"])[1]
        for malformed in ({"q": None}, {"limit": True}, {"limit": "1"}):
            assert (await lookup(**malformed))["error"]["code"] == "INVALID_INPUT"
        assert (await lookup(**requested)) == details
        assert get(**requested)[1] == details


@pytest.mark.skipif(not core_environment_is_configured(), reason="requires isolated Core runtime")
def test_catalog_preserves_the_financial_discovery_gap_of_a_selected_publication(tmp_path):
    settings = isolated_core_settings(tmp_path / "data")
    settings.data_mount.mkdir(parents=True)
    drop_product_schemas(settings)
    initialize_core(settings.database_url)
    try:
        sessions = ("2010-01-04", "2010-04-20", "2010-04-21", "2026-08-03", "2026-08-04",
                    "2026-08-05", "2026-08-06")
        first = _publish_composite_head(settings, sessions=sessions,
                                        financial_through="2026-08-04")
        partial = _publish_composite_head(
            settings, sessions=sessions, expected_manifest=first, operation_id="partial",
            financial_through="2026-08-06", financial_readiness_status="ready_with_gaps",
        )
        _publish_composite_head(settings, sessions=sessions, expected_manifest=partial,
                                operation_id="completed", financial_through="2026-08-06")
        with TestClient(create_initialized_test_app(settings)) as rest:
            def coverage(**params):
                result = rest.get("/api/catalog/entries", params={"ids": "revenue", **params})
                assert result.status_code == 200, result.text
                return result.json()["items"][0]["detail"]["coverage"]

            assert coverage()["known_gaps"] == []
            frozen = coverage(data_ref=partial)
            assert frozen["published_through"] == "2026-08-04"
            assert frozen["available_to"] == "2026-08-06"
            assert frozen["known_gaps"] == [{"from": "2026-08-05", "to": "2026-08-06"}]
    finally:
        drop_product_schemas(settings)


@pytest.mark.skipif(not core_environment_is_configured(), reason="requires isolated Core runtime")
def test_pending_indicator_catalog_exposes_observations_without_a_completeness_date(tmp_path):
    settings = isolated_core_settings(tmp_path / "data")
    settings.data_mount.mkdir(parents=True)
    drop_product_schemas(settings)
    initialize_core(settings.database_url)
    try:
        sessions = publish_current_data(settings, indicator_fields=True, indicator_pending=True)
        with TestClient(create_initialized_test_app(settings)) as rest:
            result = rest.get("/api/catalog/entries", params={"ids": "roe"})
            assert result.status_code == 200
            assert result.json()["items"][0]["detail"]["coverage"] == {
                "available_from": sessions[0], "available_to": sessions[-1],
                "published_through": None,
                "known_gaps": [{"from": sessions[0], "to": sessions[-1]}],
            }
    finally:
        drop_product_schemas(settings)
