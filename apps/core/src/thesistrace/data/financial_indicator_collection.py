"""Collect one historical security's indicator range with durable progress."""

from __future__ import annotations

import hashlib
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime
from pathlib import Path

from thesistrace._postgres import PostgresDatabase
from thesistrace.data.financial_collection import RawFinancialBatchStore
from thesistrace.data.financial_indicator_evidence import (
    FinancialIndicatorCheckpoint,
    indicator_versions,
    received_indicator_reports,
    validate_indicator_collection_evidence,
)
from thesistrace.data.financial_indicator_progress import FinancialIndicatorProgressStore
from thesistrace.data.financial_indicator_source import (
    FinancialIndicatorProvider,
    FinancialIndicatorSource,
)
from thesistrace.data.generation_store import HistoricalInstrumentIdentity
from thesistrace.data.lifecycle import mounted_data_mutation_lock
from thesistrace.publication.serialization import canonical_json_bytes


def collect_indicator_evidence(root, provider, clock, *, collection_key, identity, start_date,
                               end_date, checked_through):
    raw = RawFinancialBatchStore(root)
    checkpoint = FinancialIndicatorCheckpoint(
        root,
        collection_key=collection_key,
        provider=provider,
        clock=clock,
    )
    source = FinancialIndicatorSource(checkpoint)
    for _shard in source.collect_report_range(
        ts_code=identity.ts_code, start_date=start_date, end_date=end_date
    ):
        pass
    observations = checkpoint.observations()
    references = tuple(
        sorted(
            {
                hashlib.sha256(canonical_json_bytes(observation)).hexdigest()
                for observation in observations
            }
        )
    )
    evidence = raw.store(
        canonical_json_bytes(
            {
                "source": "fina_indicator",
                "collection_key": collection_key,
                "instrument_id": identity.instrument_id,
                "ts_code": identity.ts_code,
                "start_date": start_date,
                "end_date": end_date,
                "checked_through": checked_through,
                "completed_requests": checkpoint.completed_requests(),
            }
        )
    )
    validate_indicator_collection_evidence(raw, evidence)
    # Receipt does not require a later research session. The same version rules
    # still reject conflicting observations, including those outside the calendar.
    reports = received_indicator_reports(
        indicator_versions(
            observations, instrument_ids={identity.ts_code: identity.instrument_id},
            sessions=(),
        ),
        through=checked_through,
    )
    return evidence, references, reports


@dataclass(frozen=True)
class CompletedIndicatorCollection:
    evidence_sha256: str
    observation_sha256s: tuple[str, ...]
    pending_reports: tuple[tuple[str, str], ...]


class FinancialIndicatorCollector:
    def __init__(
        self,
        database: PostgresDatabase,
        root: Path,
        provider: FinancialIndicatorProvider,
        *,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self._database, self._root, self._provider, self._clock = database, root, provider, clock
        self._progress = FinancialIndicatorProgressStore(database)

    def collect(
        self,
        *,
        collection_key: str,
        identity: HistoricalInstrumentIdentity,
        start_date: str,
        end_date: str,
        checked_through: str,
        required_reports: Sequence[tuple[str, str]],
    ) -> CompletedIndicatorCollection:
        start = datetime.strptime(start_date, "%Y%m%d").date()
        end = datetime.strptime(end_date, "%Y%m%d").date()
        checked = date.fromisoformat(checked_through)
        if start > end or end > checked:
            raise ValueError("Invalid indicator collection range")
        for period, announced in required_reports:
            if (not start <= date.fromisoformat(period) <= end) or date.fromisoformat(
                announced
            ) > checked:
                raise ValueError("Indicator target falls outside collection scope")
        with mounted_data_mutation_lock(
            self._database,
            exclusive_name="indicator-collection:" + identity.instrument_id,
        ):
            for period, announced in required_reports:
                self._progress.require_report(
                    identity.instrument_id, report_period=period, announced_on=announced
                )
            evidence, references, reports = collect_indicator_evidence(
                self._root, self._provider, self._clock, collection_key=collection_key,
                identity=identity, start_date=start_date, end_date=end_date,
                checked_through=checked_through,
            )
            self._progress.record_reconciliation(
                identity.instrument_id,
                checked_through=checked_through,
                observed_reports=tuple((period, published) for _id, period, published in reports),
                observation_sha256=evidence,
            )
            return CompletedIndicatorCollection(
                evidence, references, self._progress.pending(identity.instrument_id)
            )
