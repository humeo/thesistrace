from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import date, timedelta
from pathlib import Path
from re import fullmatch

from thesistrace._postgres import PostgresDatabase
from thesistrace.data.benchmark_snapshot import PreparedBenchmarkSnapshots
from thesistrace.data.dependencies import generation_family_coverage
from thesistrace.data.financial_disclosures import DISCOVERY_COVERAGE_KINDS
from thesistrace.data.generation_store import (
    GenerationStoreError,
    MountedGenerationAdmission,
    MountedGenerationStore,
)
from thesistrace.data.lifecycle import DatasetLifecycle
from thesistrace.data.models import DatasetCoverage, FinancialResearchReadiness

type MaximumUniverseCardinality = Callable[[str, date, date], int]
type UniverseMemberUnionCardinalities = Callable[
    [str, tuple[tuple[date, ...], ...]],
    tuple[int, ...],
]


class DatasetWarmupUnavailable(ValueError):
    """The selected Research Period cannot provide its complete lookback window."""


@dataclass(frozen=True)
class DatasetAdmissionSnapshot:
    generation_manifest_sha256: str
    data_through_session: date
    coverage_start: date
    coverage_end: date
    research_sessions: tuple[date, ...]
    available_field_ids: frozenset[str]
    maximum_universe_cardinality: MaximumUniverseCardinality
    universe_member_union_cardinalities: UniverseMemberUnionCardinalities
    financial_research_readiness: FinancialResearchReadiness
    family_coverage: Mapping[str, DatasetCoverage]

    # Frozen family quality belongs to the selected generation, even after a refresh.
    family_gap_ranges: Mapping[str, tuple[date, date]] = field(default_factory=dict)
    family_published_through: Mapping[str, date | None] = field(default_factory=dict)
    family_observation_ranges: Mapping[str, DatasetCoverage] = field(default_factory=dict)

    publication_ref: str | None = None
    first_trade: Callable[[str, str], str | None] | None = None
    asset_in_universe: Callable[[str, str, set[str]], bool] | None = None
    available_universe_sessions: Callable[[str, set[str]], set[str]] | None = None
    position_scale_changes: Callable[[str, str, set[str]], dict] | None = None
    position_closes: Callable[[str, set[str]], dict] | None = None
    benchmark_closes: Callable[[str, str], dict[str, str]] | None = None

    def research_period(self, start: date, end: date) -> tuple[date, ...]:
        if start > end:
            raise ValueError("Research Period dates are reversed")
        return tuple(session for session in self.research_sessions if start <= session <= end)

    def calculation_shape(
        self,
        *,
        start: date,
        end: date,
        lookback: int,
        universe: str,
    ) -> tuple[int, int]:
        start_index = self.research_sessions.index(start)
        end_index = self.research_sessions.index(end)
        if start_index < lookback:
            raise DatasetWarmupUnavailable(
                f"Research Period requires {lookback} sessions before {start.isoformat()}"
            )
        calculation_sessions = self.research_sessions[start_index - lookback : end_index + 1]
        instrument_count = self.maximum_universe_cardinality(
            universe,
            calculation_sessions[0],
            calculation_sessions[-1],
        )
        return len(calculation_sessions), instrument_count


def family_quality(generation):
    """Frozen observation ranges, publication watermarks and known gaps by family."""
    gaps = {}
    published = {}
    observation_ranges = {}
    for family in generation.families:
        coverage = family.dataset_coverage
        if coverage["kind"] == "financial-indicator-observation-range":
            start = date.fromisoformat(str(coverage["start"]))
            end = date.fromisoformat(str(coverage["end"]))
            observation_ranges[family.family_id] = DatasetCoverage(start=start, end=end)
            watermark = coverage["complete_through_session"]
            complete = None if watermark is None else date.fromisoformat(str(watermark))
            published[family.family_id] = complete
            if coverage["pending_instrument_count"] and (complete is None or complete < end):
                first_pending = start if complete is None else complete + timedelta(days=1)
                gaps[family.family_id] = (first_pending, end)
        elif coverage["kind"] in DISCOVERY_COVERAGE_KINDS:
            complete = date.fromisoformat(str(coverage["discovery_complete_through_session"]))
            published[family.family_id] = complete
            if coverage["discovery_gap_count"]:
                end = date.fromisoformat(str(coverage["discovery_attempted_through_session"]))
                if end > complete:
                    gaps[family.family_id] = (complete + timedelta(days=1), end)
    return gaps, published, observation_ranges


class DatasetAdmissionService:
    """Project current Data into the facts needed by Run admission."""

    def __init__(
        self,
        database: PostgresDatabase,
        mount_root: Path | str,
        benchmark_root: Path | str | None = None,
    ) -> None:
        self._benchmarks = PreparedBenchmarkSnapshots(benchmark_root) if benchmark_root else None
        self._lifecycle = DatasetLifecycle(database, mount_root)
        self._generations = MountedGenerationStore(mount_root)

    def current(self) -> DatasetAdmissionSnapshot | None:
        return self._published_snapshot(self._lifecycle.snapshot_publication())

    def current_in_transaction(self, tx):
        return self._published_snapshot(self._lifecycle.snapshot_publication_in_transaction(tx))

    def resolve(self, data_ref: str) -> DatasetAdmissionSnapshot | None:
        if not fullmatch(r"[0-9a-f]{64}", data_ref):
            return None
        return self._published_snapshot(self._lifecycle.snapshot_publication(data_ref))

    def _published_snapshot(self, publication):
        if publication is None:
            return None
        ref, market, benchmark = publication
        try:
            admission = self._generations.open_admission(market)
        except (FileNotFoundError, GenerationStoreError):
            return None
        return self._snapshot(admission, publication_ref=ref, benchmark=benchmark)

    def published_through(self, data_ref: str, ids: list[str] | None = None) -> list[str]:
        if ids == []:
            return []
        return self._lifecycle.published_through(data_ref, ids)

    def _snapshot(
        self, admission: MountedGenerationAdmission, *, publication_ref=None, benchmark=None
    ) -> DatasetAdmissionSnapshot:
        sessions = tuple(date.fromisoformat(value) for value in admission.research_calendar)
        gaps, published, observation_ranges = family_quality(admission.generation)
        generation = admission.generation.manifest_sha256

        def benchmark_closes(start, end):
            if benchmark is None or self._benchmarks is None:
                return {}
            return {
                level.session: level.close_level
                for level in self._benchmarks.read(benchmark).levels
                if start <= level.session <= end and level.close_level is not None
            }

        return DatasetAdmissionSnapshot(
            benchmark_closes=benchmark_closes,
            asset_in_universe=lambda universe, asset, sessions: self._generations.asset_in_universe(
                generation, universe, asset, sessions
            ),
            available_universe_sessions=lambda universe, sessions: (
                self._generations.available_universe_sessions(generation, universe, sessions)
            ),
            position_scale_changes=lambda previous, day, assets: (
                self._generations.position_scale_changes(previous, generation, day, assets)
            ),
            position_closes=lambda session, assets: self._generations.position_closes(
                generation, session, assets
            ),
            publication_ref=publication_ref,
            first_trade=lambda asset, session: self._generations.first_trade(
                generation, asset, session
            ),
            family_gap_ranges=gaps,
            family_observation_ranges=observation_ranges,
            family_published_through=published,
            generation_manifest_sha256=admission.generation.manifest_sha256,
            data_through_session=date.fromisoformat(admission.generation.data_through_session),
            coverage_start=sessions[0],
            coverage_end=sessions[-1],
            research_sessions=sessions,
            available_field_ids=frozenset(admission.generation.field_availability),
            maximum_universe_cardinality=lambda universe, start, end: (
                self._generations.maximum_universe_cardinality(
                    admission.generation.manifest_sha256,
                    universe=universe,
                    start_session=start.isoformat(),
                    end_session=end.isoformat(),
                )
            ),
            universe_member_union_cardinalities=lambda universe, windows: (
                self._generations.universe_member_union_cardinalities(
                    admission.generation.manifest_sha256,
                    universe=universe,
                    session_windows=tuple(
                        tuple(session.isoformat() for session in window) for window in windows
                    ),
                )
            ),
            financial_research_readiness=(
                "not_ready"
                if admission.financial_research_readiness is None
                else admission.financial_research_readiness
            ),
            family_coverage=generation_family_coverage(admission.generation),
        )
