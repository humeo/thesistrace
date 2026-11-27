from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

from benchmark_support import benchmark_mount_for_data_mount

from thesistrace._postgres import PostgresDatabase
from thesistrace.data import (
    DatasetLifecycle,
    DatasetOverviewService,
    MountedGenerationStore,
)
from thesistrace.entrypoints.runtime import CoreSettings
from thesistrace.entrypoints.schema import initialize_core
from thesistrace.fixture import build_fixture

FIRST_BENCHMARK_PUBLISHED_AT = datetime(2026, 9, 7, 9, 45, tzinfo=UTC)


def _overview_service(
    database: PostgresDatabase,
    mount_root: Path,
) -> DatasetOverviewService:
    return DatasetOverviewService(
        database,
        mount_root,
        benchmark_mount_for_data_mount(mount_root),
    )


def _database(settings: CoreSettings) -> PostgresDatabase:
    initialize_core(settings.database_url)
    database = PostgresDatabase(settings.database_url)
    database.open()
    return database


def test_data_overview_marks_lagging_industry_coverage_stale(
    core_settings: CoreSettings,
    tmp_path: Path,
) -> None:
    database = _database(core_settings)
    try:
        _source, canonical = build_fixture(session_count=2)
        rows = canonical.pop("industry_membership")
        store = MountedGenerationStore(tmp_path)
        market = store.materialize(
            canonical,
            prepared_at=FIRST_BENCHMARK_PUBLISHED_AT,
            source_name="industry-overview-stale-test",
            source_lineage={"fixture": "market"},
        ).manifest_sha256
        first_session = str(canonical["research_calendar"][0])
        industry = store.materialize_industry_candidate(
            market, rows, observation_through_session=first_session,
        )
        composed = store.compose_industry_candidate(
            market, industry.manifest_sha256, prepared_at=FIRST_BENCHMARK_PUBLISHED_AT,
            publication_coordinate="a" * 64,
        )
        _establish_industry_head(database, tmp_path, composed.manifest_sha256)
        overview = _overview_service(database, tmp_path).overview()
        assert overview.industry_coverage is not None
        assert overview.industry_coverage.observation_through_session.isoformat() == first_session
        assert overview.industry_research_readiness is False
    finally:
        database.close()


def _establish_industry_head(database: PostgresDatabase, root: Path, generation: str) -> None:
    lifecycle = DatasetLifecycle(database, root)
    lifecycle.protect_candidate(
        operation_id="industry-test-head",
        generation_manifest_sha256=generation,
        lease_seconds=60,
    )
    lifecycle.compare_and_swap_head(
        expected_generation_manifest_sha256=None,
        candidate_generation_manifest_sha256=generation,
        operation_id="industry-test-head",
    )
