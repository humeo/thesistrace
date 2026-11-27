from __future__ import annotations

import argparse
import json
from datetime import UTC, datetime
from pathlib import Path

from prepare_current_data import publish_indicator_fixture

from thesistrace._postgres import PostgresDatabase
from thesistrace.adapters.tushare_benchmark import TushareBenchmarkSource
from thesistrace.adapters.tushare_data import TushareDataSource
from thesistrace.adapters.tushare_replay import ReplayTushareProvider
from thesistrace.data import (
    DatasetLifecycle,
    FinancialCandidateStore,
    MountedGenerationStore,
)
from thesistrace.data.benchmark_snapshot import PreparedBenchmarkSnapshots
from thesistrace.data.cloud_refresh import prepare_benchmark, prepare_market
from thesistrace.data.daily_basic_evidence import MARKET_SOURCE_RECEIPT_DIRECTORY
from thesistrace.data.financial_candidate import FinancialDiscoveryPublication
from thesistrace.data.financial_collection import CompletedFinancialCollection
from thesistrace.entrypoints.runtime import CoreSettings


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("mode", choices=("lagged", "recovered"))
    mode = parser.parse_args().mode
    settings = CoreSettings.from_environment()
    if mode == "lagged":
        outcome = _publish_market_fixture(settings)
    else:
        database = PostgresDatabase(settings.database_url)
        database.open()
        try:
            pointer = DatasetLifecycle(database, settings.data_mount).current_pointer()
            if pointer is None:
                raise RuntimeError("financial release Head is unavailable")
            root = MountedGenerationStore(settings.data_mount).inspect_root(
                pointer.generation_manifest_sha256
            )
        finally:
            database.close()
        outcome = _publish_ready_financial_fixture(
            database_url=settings.database_url,
            mount_root=settings.data_mount,
            generation=root.manifest_sha256,
        )
        outcome["generation_manifest_sha256"] = publish_indicator_fixture(
            settings,
            str(outcome["generation_manifest_sha256"]),
            Path(__file__).resolve().parents[2]
            / "fixtures"
            / "tushare-financial-dataset-refresh-replay.json",
        )
    print(json.dumps({"mode": mode, "result": outcome}, sort_keys=True))


def _publish_ready_financial_fixture(
    *,
    database_url: str,
    mount_root: Path,
    generation: str,
) -> dict[str, object]:
    prepared_at = datetime.now(UTC)
    candidates = FinancialCandidateStore(mount_root)
    generations = MountedGenerationStore(mount_root)
    root = generations.inspect_root(generation)
    prior_manifest = root.financial_candidate_manifest_sha256
    if prior_manifest is None:
        raise RuntimeError("financial release candidate is unavailable")
    prior = candidates.reopen(prior_manifest)
    candidate = candidates.rebuild_daily(
        CompletedFinancialCollection(
            idempotency_key="financial-release-financial-fixture",
            generation_manifest_sha256=generation,
            contract=candidates.collection_contract(prior_manifest),
            finished_at=prepared_at.isoformat(),
            target_count=0,
            shards=(),
        ),
        prior_candidate_manifest_sha256=prior_manifest,
        discovery=FinancialDiscoveryPublication(
            baseline_session=(
                prior.discovery_baseline_session or prior.observation_through_session
            ),
            attempted_through_session="2026-08-11",
            complete_through_session="2026-08-11",
            source_lineage_sha256="d" * 64,
            readiness_status="ready",
            pending_instrument_count=0,
            discovery_gap_count=0,
            earliest_unresolved_date=None,
        ),
    )
    composed = generations.compose_financial_candidate(
        generation,
        candidate.manifest_sha256,
        prepared_at=prepared_at,
        publication_coordinate="e" * 64,
    )
    database = PostgresDatabase(database_url)
    database.open()
    try:
        lifecycle = DatasetLifecycle(database, mount_root)
        lifecycle.protect_candidate(
            operation_id="financial-release-financial-fixture",
            generation_manifest_sha256=composed.manifest_sha256,
            lease_seconds=60,
        )
        lifecycle.compare_and_swap_head(
            expected_generation_manifest_sha256=generation,
            candidate_generation_manifest_sha256=composed.manifest_sha256,
            operation_id="financial-release-financial-fixture",
        )
    finally:
        database.close()
    return {
        "status": "succeeded",
        "generation_manifest_sha256": composed.manifest_sha256,
    }


def _publish_market_fixture(settings: CoreSettings) -> dict:
    """Extend only the market and benchmark in the isolated tracking test fixture."""
    database = PostgresDatabase(settings.database_url)
    database.open()
    try:
        lifecycle = DatasetLifecycle(database, settings.data_mount)
        prior = lifecycle.current_pointer()
        if prior is None or not prior.benchmark_snapshot_sha256:
            raise RuntimeError(
                "Tracking fixture requires its initial market and benchmark"
            )
        if prior.data_through_session == "2026-08-11":
            return {"generation_manifest_sha256": prior.generation_manifest_sha256}
        provider = ReplayTushareProvider(
            Path(__file__).resolve().parents[2]
            / "fixtures"
            / "tushare-financial-dataset-refresh-replay.json"
        )

        def clock():
            return datetime.now(UTC)

        key = "tracking-market-fixture"
        market = prepare_market(
            MountedGenerationStore(settings.data_mount),
            TushareDataSource(
                provider=provider,
                checkpoint_root=settings.data_mount / MARKET_SOURCE_RECEIPT_DIRECTORY,
            ),
            as_of=datetime.fromisoformat("2026-08-11T18:00:00+08:00"),
            base=prior.generation_manifest_sha256,
            key=key,
            clock=clock,
        )
        benchmarks = PreparedBenchmarkSnapshots(settings.benchmark_mount)
        updated = prepare_benchmark(
            benchmarks.read(prior.benchmark_snapshot_sha256),
            TushareBenchmarkSource(provider),
            market.research_sessions,
            clock,
        )
        snapshot = benchmarks.prepare(
            updated.levels,
            published_at=datetime.fromisoformat(updated.published_at),
        )
        lifecycle.protect_candidate(
            operation_id=key,
            generation_manifest_sha256=market.manifest_sha256,
            lease_seconds=60,
        )
        head = lifecycle.compare_and_swap_head(
            expected_generation_manifest_sha256=prior.generation_manifest_sha256,
            candidate_generation_manifest_sha256=market.manifest_sha256,
            benchmark_snapshot_sha256=snapshot.sha256,
            operation_id=key,
        )
        return {"generation_manifest_sha256": head.generation_manifest_sha256}
    finally:
        database.close()


if __name__ == "__main__":
    main()
