import json
from datetime import UTC, date, datetime
from pathlib import Path

import pytest

from thesistrace.adapters.tushare_benchmark import TushareBenchmarkSource
from thesistrace.adapters.tushare_data import TushareDataSource
from thesistrace.adapters.tushare_disclosures import TushareDisclosureSource
from thesistrace.adapters.tushare_financial_indicator import TushareFinancialIndicatorProvider
from thesistrace.adapters.tushare_industry import TushareIndustrySource
from thesistrace.adapters.tushare_replay import ReplayTushareProvider, ReplayTushareRefreshBundle
from thesistrace.benchmark.snapshot import encode_benchmark_snapshot
from thesistrace.data.cloud_financial import prepare_financial
from thesistrace.data.cloud_publication import restore_dataset, stage_dataset
from thesistrace.data.cloud_refresh import prepare_benchmark, prepare_industry, prepare_market
from thesistrace.data.daily_basic_evidence import MARKET_SOURCE_RECEIPT_DIRECTORY
from thesistrace.data.financial_collection import (
    FinancialCapabilityReport,
    FinancialCollectionContract,
)
from thesistrace.data.generation_store import MountedGenerationStore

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
