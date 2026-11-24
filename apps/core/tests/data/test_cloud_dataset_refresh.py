import json
from datetime import UTC, date, datetime
from functools import partial
from hashlib import sha256
from pathlib import Path

import httpx
import pytest

from thesistrace.adapters.tushare_benchmark import TushareBenchmarkSource
from thesistrace.adapters.tushare_data import TushareDataSource
from thesistrace.adapters.tushare_disclosures import TushareDisclosureSource
from thesistrace.adapters.tushare_financial_indicator import TushareFinancialIndicatorProvider
from thesistrace.adapters.tushare_industry import TushareIndustrySource
from thesistrace.adapters.tushare_replay import ReplayTushareProvider, ReplayTushareRefreshBundle
from thesistrace.benchmark.snapshot import (
    BenchmarkLevel,
    decode_snapshot,
    encode_benchmark_snapshot,
)
from thesistrace.data.cloud_financial import prepare_financial
from thesistrace.data.cloud_publication import restore_dataset, stage_dataset
from thesistrace.data.cloud_refresh import prepare_benchmark, prepare_industry, prepare_market
from thesistrace.data.daily_basic_evidence import MARKET_SOURCE_RECEIPT_DIRECTORY
from thesistrace.data.financial_collection import (
    FinancialCapabilityReport,
    FinancialCollectionContract,
)
from thesistrace.data.financial_indicator_candidate import FinancialIndicatorCandidateStore
from thesistrace.data.generation_store import MountedGenerationStore
from thesistrace.data.head_store import MountedDatasetHeadStore
from thesistrace.data.io_metrics import measure_data_io
from thesistrace.entrypoints.cloud_dataset_worker import run_dataset_claim
from thesistrace.migrations.retained_dataset import convert_benchmark, prepare_retained

FIXTURES = Path(__file__).resolve().parents[4] / "tests/fixtures"
NOW = datetime(2026, 8, 12, tzinfo=UTC)


def test_recorded_sources_extend_one_complete_market_and_financial_generation(tmp_path):
    store = MountedGenerationStore(tmp_path)
    recorded = ReplayTushareProvider(FIXTURES / "tushare-financial-product-replay.json")
    contract = FinancialCollectionContract.from_capability(
        FinancialCapabilityReport.from_descriptor(
            json.loads((FIXTURES / "tushare-financial-capability.json").read_text())
        )
    )
    def clock():
        return NOW

    def guard():
        pass

    def source(provider):
        return TushareDataSource(
            provider=provider, checkpoint_root=store.root / MARKET_SOURCE_RECEIPT_DIRECTORY
        )

    def finance(provider, market, known_contract=None):
        return prepare_financial(
            store,
            market,
            key=market.manifest_sha256,
            clock=clock,
            source=provider,
            indicator_provider=TushareFinancialIndicatorProvider(provider),
            disclosure_source=TushareDisclosureSource(provider),
            check=guard,
            bootstrap_contract=known_contract,
        )

    initial = prepare_market(
        store,
        source(recorded),
        as_of=datetime(2026, 8, 5, 10, tzinfo=UTC),
        base=None,
        key="bootstrap",
        clock=clock,
        check=guard,
        start_date=date(2010, 1, 4),
    )
    assert initial.data_through_session == "2026-08-05"
    benchmark = prepare_benchmark(
        None, TushareBenchmarkSource(recorded), initial.research_sessions, clock
    )
    one, _ = finance(recorded, initial, contract)
    assert (
        store.open_admission(one.manifest_sha256).financial_observation_through_session
        == "2026-08-05"
    )

    objects = {}
    receipt = stage_dataset(
        store,
        one.manifest_sha256,
        encode_benchmark_snapshot(
            benchmark.levels, published_at=datetime.fromisoformat(benchmark.published_at)
        ),
        "seed",
        lambda key, body, _: objects.update({key: body}),
        guard,
    )
    claim = {
        "base_ref": receipt["data_ref"],
        "base_inventory": {"lease_id": "seed", "release_sha256": receipt["release_sha256"]},
    }
    store = MountedGenerationStore(tmp_path / "another-node")
    raw_key = next(
        key for key in objects if key.startswith("data/" + MARKET_SOURCE_RECEIPT_DIRECTORY)
    )
    with pytest.raises(ValueError, match="checksum"):
        restore_dataset(
            store, claim, lambda key: b"corrupt" if key == raw_key else objects[key], guard
        )
    previous, benchmark = restore_dataset(store, claim, objects.__getitem__, guard)
    assert previous == one.manifest_sha256
    corrupted = store.root / raw_key.removeprefix("data/")
    corrupted.write_bytes(b"damaged SSD copy")
    restore_dataset(store, claim, objects.__getitem__, guard)
    assert corrupted.read_bytes() == objects[raw_key]
    update = ReplayTushareRefreshBundle(
        [FIXTURES / "tushare-financial-dataset-refresh-replay.json"]
    )
    market = prepare_market(
        store,
        source(update),
        as_of=datetime(2026, 8, 11, 10, tzinfo=UTC),
        base=one.manifest_sha256,
        key="update",
        clock=clock,
        check=guard,
    )
    assert market.data_through_session == "2026-08-11"
    updated_benchmark = prepare_benchmark(
        benchmark, TushareBenchmarkSource(update), market.research_sessions, clock
    )
    assert updated_benchmark.coverage_end_session == market.data_through_session
    update.select_financial_window("2026-07-30", "2026-08-11")
    two, statistics = finance(update, market)
    update.select_industry_target("2026-08-11")
    final, count = prepare_industry(store, two, TushareIndustrySource(update), clock, guard)
    admitted = store.open_admission(final.manifest_sha256)
    assert (
        admitted.financial_observation_through_session
        == admitted.industry_observation_through_session
        == "2026-08-11"
    )
    assert statistics["pending_reports"] == 0 and count > 0
    assert (
        store.open_admission(one.manifest_sha256).financial_observation_through_session
        == "2026-08-05"
    )


def test_initial_import_preserves_the_pinned_families_without_filling_benchmark_closes(
    tmp_path, monkeypatch
):
    store = MountedGenerationStore(tmp_path)
    recorded = ReplayTushareProvider(FIXTURES / "tushare-financial-product-replay.json")
    contract = FinancialCollectionContract.from_capability(
        FinancialCapabilityReport.from_descriptor(
            json.loads((FIXTURES / "tushare-financial-capability.json").read_text())
        )
    )
    market = prepare_market(
        store, TushareDataSource(
            provider=recorded, checkpoint_root=store.root / MARKET_SOURCE_RECEIPT_DIRECTORY
        ), as_of=datetime(2026, 8, 5, 10, tzinfo=UTC), base=None, key="bootstrap",
        clock=lambda: NOW, check=lambda: None, start_date=date(2010, 1, 4),
    )
    financial, _ = prepare_financial(
        store, market, key=market.manifest_sha256, clock=lambda: NOW, source=recorded,
        indicator_provider=TushareFinancialIndicatorProvider(recorded),
        disclosure_source=TushareDisclosureSource(recorded), check=lambda: None,
        bootstrap_contract=contract,
    )
    recorded_industry = ReplayTushareProvider(
        FIXTURES / "tushare-financial-dataset-refresh-replay.json"
    )
    current, _ = prepare_industry(
        store, financial, TushareIndustrySource(recorded_industry), lambda: NOW, lambda: None
    )
    industry = next(
        item for item in current.families if item.family_id == "equity.industry_membership"
    )
    legacy = store.compose_industry_candidate(
        financial.manifest_sha256, industry.manifest_sha256, prepared_at=NOW,
        publication_coordinate="0" * 64,
    )
    old_benchmark = tmp_path / "old-index.json"
    legacy_index = json.loads(encode_benchmark_snapshot(
        [BenchmarkLevel(session, "3000") for session in legacy.research_sessions],
        published_at=NOW,
    ))
    legacy_index.update(version=1, contract_version="tushare-csi300-price-index-open-v1")
    legacy_index["source"].pop("fields")
    legacy_index["source"]["field"] = "open"
    for level in legacy_index["levels"]:
        level.pop("close_level")
    body = json.dumps(legacy_index).encode()
    old_benchmark.write_bytes(body)
    benchmark_sha256 = sha256(body).hexdigest()
    heads = MountedDatasetHeadStore(tmp_path)
    with heads.resolved_descriptor_candidate(legacy.manifest_sha256) as head:
        pinned = heads.compare_and_swap_pointer_resolved(
            expected_generation_manifest_sha256=None, candidate=head, prepared_at=NOW,
            benchmark_snapshot_sha256=benchmark_sha256,
        )
    stages = []
    claim = {"base_ref": None, "as_of": "2026-08-05T07:00:00Z"}

    def prepare(selected_head, request):
        return prepare_retained(
            selected_head, current.industry_publication_coordinate, old_benchmark,
            benchmark_sha256, store, request,
            lambda *event: stages.append(event), lambda: None,
        )

    with pytest.raises(ValueError, match="pinned source Head"):
        prepare(current.manifest_sha256, claim)
    with pytest.raises(ValueError, match="empty destination"):
        prepare(legacy.manifest_sha256, {**claim, "base_ref": "D1"})
    with pytest.raises(ValueError, match="closing session"):
        prepare(legacy.manifest_sha256, {**claim, "as_of": "2026-08-05T06:59:00Z"})
    old_benchmark.write_bytes(body + b" ")
    with pytest.raises(ValueError, match="pinned Head"):
        prepare(legacy.manifest_sha256, claim)
    assert stages == []
    old_benchmark.unlink()
    with pytest.raises(ValueError, match="Could not read the retained Head or benchmark snapshot"):
        prepare(legacy.manifest_sha256, claim)
    old_benchmark.write_bytes(body)
    imported, benchmark_body, predecessor = prepare(legacy.manifest_sha256, claim)
    assert predecessor == pinned.generation_manifest_sha256
    assert imported.data_identity == legacy.data_identity
    assert imported.industry_publication_coordinate == current.industry_publication_coordinate
    assert heads.current_pointer() == pinned
    benchmark = decode_snapshot(benchmark_body)
    assert tuple(benchmark.level_by_session) == legacy.research_sessions
    non_earliest_market = legacy.research_sessions[1:]
    assert non_earliest_market
    assert convert_benchmark(body, benchmark_sha256, non_earliest_market) == benchmark_body
    wrong_source = body.replace(b'"field": "open"', b'"field": "close"')
    with pytest.raises(ValueError, match="opening snapshot"):
        convert_benchmark(wrong_source, sha256(wrong_source).hexdigest(), legacy.research_sessions)
    assert all(level.close_level is None for level in benchmark.levels)
    assert stages == [
        (phase, "succeeded", legacy.data_through_session)
        for phase in ("market", "benchmark", "financial", "industry")
    ]

    publications = []

    def gateway_response(request):
        if request.url.path.endswith("/claim"):
            assert request.url.params["initial_import_key"] == "retained"
            return httpx.Response(200, json={
                **claim, "lease_id": "retained-lease", "idempotency_key": "retained",
            })
        if request.url.path.endswith("/publish"):
            publications.append(json.loads(request.content))
        return httpx.Response(200)

    preparer = partial(
        prepare_retained, legacy.manifest_sha256, current.industry_publication_coordinate,
        old_benchmark, benchmark_sha256,
    )
    with (
        httpx.Client(transport=httpx.MockTransport(gateway_response), base_url="http://gateway")
        as gateway,
        measure_data_io() as io,
    ):
        assert run_dataset_claim(gateway, tmp_path, preparer, initial_import_key="retained")
    release = tmp_path / "data-refresh" / "retained-lease" / "release.json"
    assert publications == [{"release_sha256": sha256(release.read_bytes()).hexdigest()}]
    # The fixture still checks the retained indicator batches, without auditing all PIT raw facts.
    assert io.raw_financial_batch_opens <= 2

    objects = {}

    def reject_reprojection(*_args):
        pytest.fail("Packing an immutable version reprojected financial observations")

    with monkeypatch.context() as patch:
        patch.setattr(FinancialIndicatorCandidateStore, "validate", reject_reprojection)
        receipt = stage_dataset(
            store, imported.manifest_sha256, benchmark_body, "retained-inputs",
            lambda key, content, _digest: objects.update({key: content}), lambda: None,
            industry_source_sha256=imported.industry_publication_coordinate,
        )
    cold = MountedGenerationStore(tmp_path / "cold")
    claim_for_cold_node = {
        "base_ref": receipt["data_ref"],
        "base_inventory": {
            "lease_id": "retained-inputs",
            "release_sha256": receipt["release_sha256"],
        },
    }
    restored, restored_benchmark = restore_dataset(
        cold, claim_for_cold_node, objects.__getitem__, lambda: None
    )
    assert cold.validate_generation(restored).data_identity == legacy.data_identity
    assert restored_benchmark == benchmark

    # The source operator can otherwise rebind another index under the same data generation.
    replacement = body.replace(b'"3000"', b'"3001"')
    old_benchmark.write_bytes(replacement)
    with heads.resolved_descriptor_candidate(legacy.manifest_sha256) as head:
        heads.compare_and_swap_pointer_resolved(
            expected_generation_manifest_sha256=legacy.manifest_sha256,
            candidate=head,
            prepared_at=NOW,
            benchmark_snapshot_sha256=sha256(replacement).hexdigest(),
        )
    with pytest.raises(ValueError, match="pinned source Head"):
        prepare(legacy.manifest_sha256, claim)

    pit_only = store.compose_financial_candidate(
        market.manifest_sha256, financial.financial_candidate_manifest_sha256, prepared_at=NOW
    )
    without_indicator = store.compose_industry_candidate(
        pit_only.manifest_sha256, industry.manifest_sha256, prepared_at=NOW,
        publication_coordinate="0" * 64,
    )
    with heads.resolved_descriptor_candidate(without_indicator.manifest_sha256) as head:
        heads.compare_and_swap_pointer_resolved(
            expected_generation_manifest_sha256=legacy.manifest_sha256,
            candidate=head,
            prepared_at=NOW,
            benchmark_snapshot_sha256=benchmark_sha256,
        )
    old_benchmark.write_bytes(body)
    with pytest.raises(ValueError, match="indicator family is missing"):
        prepare(without_indicator.manifest_sha256, claim)
