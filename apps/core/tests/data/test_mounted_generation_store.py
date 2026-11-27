from __future__ import annotations

import copy
import hashlib
import json
import os
import threading
from collections.abc import Iterator, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import pyarrow as pa
import pyarrow.parquet as pq
import pytest

import thesistrace.data.generation_store as generation_store_module
import thesistrace.publication.serialization as serialization_module
from thesistrace.data.canonical_mapping import field_catalog
from thesistrace.data.generation_files import AddressedFileError, AddressedFileStore
from thesistrace.data.generation_schema import MARKET_CANDIDATE_TABLE_SPECS
from thesistrace.data.generation_store import (
    GENERATION_MANIFEST_MAX_BYTES,
    GENERATION_SESSION_PARTITION_COUNT,
    GenerationFileRef,
    GenerationStoreError,
    MountedFamilyGenerationDescriptor,
    MountedGenerationStore,
    SettlementBasisUnavailable,
)
from thesistrace.data.source import (
    CanonicalBootstrapStream,
    CanonicalColumnarSessionPartition,
    CanonicalSessionPartition,
)
from thesistrace.publication.serialization import ParquetWriterContract, canonical_json_bytes


def test_refresh_preserves_first_trade_before_window_and_replaces_within_it(tmp_path):
    store = MountedGenerationStore(tmp_path)
    market = _canonical(5)
    days = market["research_calendar"]

    def first(day, clock):
        return {"session": day, "instrument_id": "equity:A.SH",
                "first_trade_at": f"{day}T{clock}:00+08:00"}

    market["first_trades"] = [first(days[0], "10:30"), first(days[2], "10:00")]
    args = dict(prepared_at=datetime(2026, 8, 9, tzinfo=UTC), source_name="test", source_lineage={})
    original = store.materialize(market, **args)
    market["first_trades"] = [first(days[0], "14:00"), first(days[4], "11:00")]
    changed = store.materialize_refresh(predecessor_manifest_sha256=original.manifest_sha256,
        replacement_canonical=market, replace_from_session=days[2], **args)
    assert store.validate_generation(changed.manifest_sha256) == changed
    assert [store.first_trade(changed.manifest_sha256, "equity:A.SH", d)
            for d in (days[0], days[2], days[4])] == [
        first(days[0], "10:30")["first_trade_at"], None, first(days[4], "11:00")["first_trade_at"]
    ]

    for market_slice in (
        store.read_market_slice(changed.manifest_sha256, sessions=days, universe_name="top300",
            neutralization="none", field_bindings={}).research_data,
        store.read_columnar_slice(changed.manifest_sha256, sessions=days, universe_name="top300",
            neutralization="none", field_bindings={}, fact_instrument_ids=frozenset()),
    ):
        assert market_slice.first_trade_times(days[0], {"equity:A.SH"}) == {
            "equity:A.SH": first(days[0], "10:30")["first_trade_at"]
        }
    market["first_trades"] = []
    cleared = store.materialize_refresh(predecessor_manifest_sha256=changed.manifest_sha256,
        replacement_canonical=market, replace_from_session=days[0], **args)
    assert store.validate_generation(cleared.manifest_sha256) == cleared
    assert store.validate_refresh_candidate(cleared.manifest_sha256,
        predecessor_manifest_sha256=changed.manifest_sha256) == cleared
    assert store.first_trade(cleared.manifest_sha256, "equity:A.SH", days[0]) is None
    assert store.first_trade(original.manifest_sha256, "equity:A.SH", days[0]) == (
        first(days[0], "10:30")["first_trade_at"]
    )


def test_streaming_first_trade_rejects_cross_date_timestamp(tmp_path):
    store = MountedGenerationStore(tmp_path)
    market = _canonical(3)
    days = market["research_calendar"]
    static = {k: market[k] for k in ("schema_version", "research_calendar", "instruments",
                                     "field_catalog")}
    static["first_trades"] = [{"session": days[2], "instrument_id": "equity:A.SH",
                             "first_trade_at": f"{days[0]}T02:30:00+08:00"}]
    stream = CanonicalBootstrapStream(source_name="test", source_lineage={}, static=static,
        covered_session_range=(days[0], days[-1]), partitions=lambda: iter([
            CanonicalSessionPartition(sessions=tuple(days), canonical={
                k: market[k] for k in ("prices", "trading_states", "price_limits", "base_pool",
                                       "liquidity_universes")})]))
    with pytest.raises(GenerationStoreError, match="First trade"):
        store.materialize_bootstrap_stream(stream, prepared_at=datetime(2026, 8, 9, tzinfo=UTC))


@pytest.mark.parametrize("include_industry", (True, False))
def test_streaming_bootstrap_materializes_the_same_generation(
    tmp_path: Path,
    include_industry: bool,
) -> None:
    canonical = _canonical()
    if not include_industry:
        del canonical["industry_membership"]
    prepared_at = datetime(2026, 8, 9, 0, 0, tzinfo=UTC)
    lineage = {"snapshot": "fixed"}
    in_memory = MountedGenerationStore(tmp_path / "in-memory").materialize(
        canonical,
        prepared_at=prepared_at,
        source_name="deterministic-test",
        source_lineage=lineage,
    )
    static_keys = [
        "schema_version",
        "research_calendar",
        "instruments",
        "field_catalog",
    ]
    if include_industry:
        static_keys.append("industry_membership")
    static = {key: canonical[key] for key in static_keys}
    calendar = [str(value) for value in canonical["research_calendar"]]

    def partitions() -> Iterator[CanonicalSessionPartition]:
        for start in range(0, len(calendar), GENERATION_SESSION_PARTITION_COUNT):
            sessions = tuple(calendar[start : start + GENERATION_SESSION_PARTITION_COUNT])
            selected = set(sessions)
            rows = {
                key: [row for row in canonical[key] if str(row["session"]) in selected]
                for key in ("prices", "trading_states", "price_limits", "base_pool")
            }
            rows["liquidity_universes"] = {
                name: [row for row in values if str(row["session"]) in selected]
                for name, values in canonical["liquidity_universes"].items()
            }
            yield CanonicalSessionPartition(sessions=sessions, canonical=rows)

    stream = CanonicalBootstrapStream(
        source_name="deterministic-test",
        source_lineage=lineage,
        static=static,
        covered_session_range=(
            str(canonical["research_calendar"][0]),
            str(canonical["research_calendar"][-1]),
        ),
        partitions=partitions,
    )

    streamed = MountedGenerationStore(tmp_path / "streamed").materialize_bootstrap_stream(
        stream,
        prepared_at=prepared_at,
    )

    assert streamed == in_memory


@pytest.mark.parametrize("include_industry", (True, False))
def test_columnar_streaming_bootstrap_materializes_the_same_generation(
    tmp_path: Path,
    include_industry: bool,
) -> None:
    canonical = _canonical()
    if not include_industry:
        del canonical["industry_membership"]
    prepared_at = datetime(2026, 8, 9, 0, 0, tzinfo=UTC)
    lineage = {"snapshot": "fixed"}
    static_keys = [
        "schema_version",
        "research_calendar",
        "instruments",
        "field_catalog",
    ]
    if include_industry:
        static_keys.append("industry_membership")
    static = {key: canonical[key] for key in static_keys}
    calendar = [str(value) for value in canonical["research_calendar"]]
    expected = MountedGenerationStore(tmp_path / "rows").materialize(
        canonical,
        prepared_at=prepared_at,
        source_name="deterministic-test",
        source_lineage=lineage,
    )

    def partitions() -> Iterator[CanonicalColumnarSessionPartition]:
        for start in range(0, len(calendar), GENERATION_SESSION_PARTITION_COUNT):
            sessions = tuple(calendar[start : start + GENERATION_SESSION_PARTITION_COUNT])
            selected = set(sessions)
            yield CanonicalColumnarSessionPartition(
                sessions=sessions,
                tables={
                    spec.name: pa.Table.from_pylist(
                        _columnar_candidate_rows(canonical, spec.name, selected),
                        schema=spec.contract.schema,
                    )
                    for spec in MARKET_CANDIDATE_TABLE_SPECS
                    if spec.session_field is not None and spec.name != "research_calendar"
                    and spec.name not in {"daily_basic", "daily_basic_sessions"}
                },
            )

    actual = MountedGenerationStore(tmp_path / "columnar").materialize_bootstrap_stream(
        CanonicalBootstrapStream(
            source_name="deterministic-test",
            source_lineage=lineage,
            static=static,
            covered_session_range=(calendar[0], calendar[-1]),
            partitions=partitions,
        ),
        prepared_at=prepared_at,
    )

    assert actual == expected


def _columnar_candidate_rows(
    canonical: dict[str, object],
    table: str,
    selected: set[str],
) -> list[dict[str, object]]:
    if table == "eod_prices":
        return [
            {
                "session_date": date.fromisoformat(str(row["session"])),
                "instrument_id": str(row["instrument_id"]),
                "open_raw": Decimal(str(row["open_raw"])),
                "high_raw": Decimal(str(row["high_raw"])),
                "low_raw": Decimal(str(row["low_raw"])),
                "close_raw": Decimal(str(row["close_raw"])),
                "pre_close_reference_raw": Decimal(str(row["pre_close_raw"])),
                "price_change_raw": Decimal(str(row["change_raw"])),
                "pct_change_ratio": Decimal(str(row["pct_change_raw"])) / Decimal(100),
                "volume_shares": int(str(row["volume_shares"])),
                "turnover_amount_cny": Decimal(str(row["turnover_cny"])),
                "adjustment_scale": Decimal(str(row["adjustment_factor"])),
                "open_adj": Decimal(str(row["open_adj"])),
                "high_adj": Decimal(str(row["high_adj"])),
                "low_adj": Decimal(str(row["low_adj"])),
                "close_adj": Decimal(str(row["close_adj"])),
            }
            for row in canonical["prices"]
            if str(row["session"]) in selected
        ]
    if table == "adjustment_factors":
        return [
            {
                "session_date": date.fromisoformat(str(row["session"])),
                "instrument_id": str(row["instrument_id"]),
                "source_adjustment_factor": Decimal(str(row["adjustment_factor"])),
            }
            for row in canonical["prices"]
            if str(row["session"]) in selected
        ]
    if table == "liquidity_universes":
        rows = [
            {"universe": name, **row}
            for name, values in canonical[table].items()
            for row in values
            if str(row["session"]) in selected
        ]
        return sorted(rows, key=lambda row: (str(row["session"]), str(row["universe"])))
    return [row for row in canonical[table] if str(row["session"]) in selected]


def test_generation_validation_does_not_accumulate_session_tables(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = MountedGenerationStore(tmp_path)
    generation = store.materialize(
        _canonical(),
        prepared_at=datetime(2026, 8, 9, 0, 0, tzinfo=UTC),
        source_name="deterministic-test",
        source_lineage={"snapshot": "fixed"},
    )
    original_open_table = store._open_table

    def reject_full_session_table(
        spec: object,
        reference: object,
        calendar: object,
    ) -> list[dict[str, object]]:
        if (
            getattr(spec, "session_field", None) is not None
            and getattr(spec, "name", None) != "research_calendar"
        ):
            raise AssertionError("validation accumulated a session table")
        return original_open_table(spec, reference, calendar)

    monkeypatch.setattr(store, "_open_table", reject_full_session_table)

    assert store.validate_generation(generation.manifest_sha256) == generation


def test_generation_validation_releases_arrow_memory_after_each_partition(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = MountedGenerationStore(tmp_path)
    generation = store.materialize(
        _canonical(),
        prepared_at=datetime(2026, 8, 9, 0, 0, tzinfo=UTC),
        source_name="deterministic-test",
        source_lineage={"snapshot": "fixed"},
    )
    released_partitions = 0

    def record_release() -> None:
        nonlocal released_partitions
        released_partitions += 1

    monkeypatch.setattr(
        generation_store_module,
        "_release_arrow_partition_memory",
        record_release,
    )

    assert store.validate_generation(generation.manifest_sha256) == generation
    assert released_partitions == 2


def test_generation_preserves_data_unavailable_without_price_or_limit(
    tmp_path: Path,
) -> None:
    canonical = _canonical()
    missing_session = str(canonical["research_calendar"][0])
    missing_instrument = "equity:A.SH"
    missing_position = (missing_session, missing_instrument)
    for row in canonical["trading_states"]:
        if (str(row["session"]), str(row["instrument_id"])) == missing_position:
            row["state"] = "data_unavailable"
    for table in ("prices", "price_limits"):
        canonical[table] = [
            row
            for row in canonical[table]
            if (str(row["session"]), str(row["instrument_id"])) != missing_position
        ]
    for rows in canonical["liquidity_universes"].values():
        rows[0]["instrument_ids"] = [
            instrument_id
            for instrument_id in rows[0]["instrument_ids"]
            if instrument_id != missing_instrument
        ]

    store = MountedGenerationStore(tmp_path)
    generation = store.materialize(
        canonical,
        prepared_at=datetime(2026, 8, 9, 0, 0, tzinfo=UTC),
        source_name="deterministic-test",
        source_lineage={"snapshot": "data-unavailable"},
    )
    reopened = _open_all(store, generation.manifest_sha256)

    assert missing_position in {
        (row["session"], row["instrument_id"])
        for row in reopened["trading_states"]
        if row["state"] == "data_unavailable"
    }
    assert missing_position not in {
        (row["session"], row["instrument_id"]) for row in reopened["prices"]
    }
    assert missing_position not in {
        (row["session"], row["instrument_id"]) for row in reopened["price_limits"]
    }
    assert missing_instrument in reopened["base_pool"][0]["instrument_ids"]
    assert all(
        missing_instrument not in rows[0]["instrument_ids"]
        for rows in reopened["liquidity_universes"].values()
    )


def test_baseline_closes_cross_a_partition_only_for_suspended_holdings(tmp_path):
    market = _canonical(GENERATION_SESSION_PARTITION_COUNT + 2)
    sessions = market["research_calendar"]
    suspended_asset, quoted_asset = "equity:A.SH", "equity:B.SZ"
    for table in ("prices", "price_limits"):
        market[table] = [
            row for row in market[table]
            if row["instrument_id"] != suspended_asset or row["session"] < sessions[-2]
        ]
    for row in market["trading_states"]:
        if row["instrument_id"] == suspended_asset and row["session"] >= sessions[-2]:
            row["state"] = "full_session_suspension"

    store = MountedGenerationStore(tmp_path)
    generation = store.materialize(
        market, prepared_at=datetime(2026, 8, 9, tzinfo=UTC),
        source_name="deterministic-test", source_lineage={"snapshot": "two-holdings"},
    )
    closes = store.position_closes(generation.manifest_sha256, sessions[-1],
                                  {suspended_asset, quoted_asset})
    # A last traded on the final day of the previous partition; B traded on the baseline.
    assert closes == {
        suspended_asset: Decimal("10.5") + len(sessions) - 3,
        quoted_asset: Decimal("11.5") + len(sessions) - 1,
    }


def test_suspension_cannot_bridge_an_unpublished_exchange_session(tmp_path):
    tuesday, thursday = "2025-09-02", "2025-09-04"
    market = _canonical(sessions=[tuesday, thursday])
    suspended, quoted = "equity:A.SH", "equity:B.SZ"
    for table in ("prices", "price_limits"):
        market[table] = [
            row for row in market[table]
            if (row["session"], row["instrument_id"]) != (thursday, suspended)
        ]
    for row in market["trading_states"]:
        if (row["session"], row["instrument_id"]) == (thursday, suspended):
            row["state"] = "full_session_suspension"
    store = MountedGenerationStore(tmp_path)

    def freeze(label):
        return store.materialize(
            market, prepared_at=datetime(2026, 8, 9, tzinfo=UTC),
            source_name="deterministic-test", source_lineage={"snapshot": label},
        ).manifest_sha256

    old = freeze("missing-wednesday")
    published_basis = store.position_basis(old, tuesday, {suspended})
    assert store.position_closes(old, thursday, {suspended, quoted}) == {quoted: Decimal("12.5")}
    for row in market["prices"]:
        if row["instrument_id"] == suspended:
            row["adjustment_factor"] = "2.000000"
            for field in ("open", "high", "low", "close"):
                row[field + "_adj"] = f"{2 * Decimal(row[field + '_raw']):.8f}"
    revised = freeze("changed-quote-basis")
    with pytest.raises(SettlementBasisUnavailable):
        store.position_scale_changes(old, revised, thursday, {suspended})
    (tmp_path / "manifests" / "sha256" / old[:2] / f"{old}.json").unlink()
    changes = store.position_scale_changes_from_basis(
        published_basis, revised, tuesday, {suspended}
    )
    assert changes == {suspended: (Decimal("1"), Decimal("2"))}


def test_generation_preserves_price_with_unavailable_execution_state(
    tmp_path: Path,
) -> None:
    canonical = _canonical()
    session = str(canonical["research_calendar"][0])
    instrument_id = "equity:A.SH"
    for row in canonical["trading_states"]:
        if row["session"] == session and row["instrument_id"] == instrument_id:
            row["state"] = "data_unavailable"
    for row in canonical["prices"]:
        if row["session"] == session and row["instrument_id"] == instrument_id:
            row["trading_state"] = "data_unavailable"
    canonical["price_limits"] = [
        row
        for row in canonical["price_limits"]
        if row["session"] != session or row["instrument_id"] != instrument_id
    ]

    store = MountedGenerationStore(tmp_path)
    generation = store.materialize(
        canonical,
        prepared_at=datetime(2026, 8, 9, 0, 0, tzinfo=UTC),
        source_name="deterministic-test",
        source_lineage={"snapshot": "unavailable-execution-state"},
    )
    reopened = _open_all(store, generation.manifest_sha256)

    assert any(
        row["session"] == session
        and row["instrument_id"] == instrument_id
        and row["trading_state"] == "data_unavailable"
        for row in reopened["prices"]
    )
    assert not any(
        row["session"] == session and row["instrument_id"] == instrument_id
        for row in reopened["price_limits"]
    )


def test_family_generation_reopens_from_descriptors_without_publishing_head(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    canonical = _canonical()
    store = MountedGenerationStore(tmp_path)

    candidate = store.materialize(
        canonical,
        prepared_at=datetime(2026, 8, 9, 0, 0, tzinfo=UTC),
        source_name="deterministic-test",
        source_lineage={"snapshot": "fixed"},
    )

    def reject_parquet_read(*args: object, **kwargs: object) -> None:
        raise AssertionError("candidate descriptor inspection opened Parquet")

    reopened_store = MountedGenerationStore(tmp_path)
    with monkeypatch.context() as descriptor_only:
        descriptor_only.setattr(
            "thesistrace.data.generation_store.pq.read_table",
            reject_parquet_read,
        )
        reopened = reopened_store.inspect_root(candidate.manifest_sha256)
    validated = reopened_store.validate_generation(candidate.manifest_sha256)

    assert isinstance(reopened, MountedFamilyGenerationDescriptor)
    assert reopened == candidate
    assert validated == candidate
    assert reopened.schema_contract == "canonical-research"
    assert reopened.data_through_session == canonical["research_calendar"][-1]
    assert reopened.field_availability == (
        "market.turnover.cny",
        "price.close.adjusted",
    )
    assert [family.family_id for family in reopened.families] == [
        "market.research_calendar",
        "market.instrument_identity",
        "equity.eod_price",
        "equity.adjustment_factor",
        "equity.trading_state",
        "equity.price_limit",
        "equity.base_pool",
        "equity.liquidity_universe",
        "equity.industry_membership",
        "data.field_catalog",
    ]
    assert reopened.families[0].dataset_coverage == {
        "kind": "research-session-range",
        "start": canonical["research_calendar"][0],
        "end": canonical["research_calendar"][-1],
        "session_count": len(canonical["research_calendar"]),
    }
    assert reopened.families[1].dataset_coverage == {
        "kind": "instrument-set",
        "instrument_count": len(canonical["instruments"]),
    }
    assert reopened.families[-1].dataset_coverage == {
        "kind": "field-set",
        "field_count": len(canonical["field_catalog"]),
    }
    assert not (tmp_path / "HEAD.json").exists()

    root = _manifest(tmp_path, candidate.manifest_sha256)
    assert root["format"] == "thesistrace-family-generation"
    assert "dataset_coverage" not in root
    for family_reference in root["families"]:
        assert family_reference["dataset_coverage"]
        assert family_reference["validation_summary"]["status"] == "validated"
        family_manifest = _manifest(tmp_path, family_reference["manifest_sha256"])
        assert family_manifest["family_id"] == family_reference["family_id"]
        assert family_manifest["dataset_coverage"] == family_reference["dataset_coverage"]
        assert family_manifest["validation_summary"] == family_reference["validation_summary"]

    price_family = next(
        family for family in root["families"] if family["family_id"] == "equity.eod_price"
    )
    adjustment_family = next(
        family for family in root["families"] if family["family_id"] == "equity.adjustment_factor"
    )
    price_manifest = _manifest(tmp_path, price_family["manifest_sha256"])
    adjustment_manifest = _manifest(tmp_path, adjustment_family["manifest_sha256"])
    price_table = _manifest(
        tmp_path,
        price_manifest["tables"][0]["manifest_sha256"],
    )
    adjustment_table = _manifest(
        tmp_path,
        adjustment_manifest["tables"][0]["manifest_sha256"],
    )
    price_fields = {field["name"] for field in price_table["writer_contract"]["schema"]}
    adjustment_fields = {field["name"] for field in adjustment_table["writer_contract"]["schema"]}
    assert "adjustment_factor" not in price_fields
    assert "trading_state" not in price_fields
    assert {
        "session_date",
        "pre_close_reference_raw",
        "price_change_raw",
        "pct_change_ratio",
        "turnover_amount_cny",
        "adjustment_scale",
    } <= price_fields
    assert "source_adjustment_factor" in adjustment_fields
    assert (
        next(
            field
            for field in price_table["writer_contract"]["schema"]
            if field["name"] == "volume_shares"
        )["logical_type"]
        == "int64"
    )
    assert next(
        field for field in price_table["writer_contract"]["schema"] if field["name"] == "open_raw"
    )["logical_type"].startswith("decimal128")


def test_market_generation_can_omit_industry_family(tmp_path: Path) -> None:
    canonical = _canonical()
    del canonical["industry_membership"]
    store = MountedGenerationStore(tmp_path)

    candidate = store.materialize(
        canonical,
        prepared_at=datetime(2026, 8, 9, 0, 0, tzinfo=UTC),
        source_name="deterministic-test",
        source_lineage={"snapshot": "market-without-industry"},
    )

    assert store.validate_generation(candidate.manifest_sha256) == candidate
    assert "equity.industry_membership" not in {family.family_id for family in candidate.families}
    refresh_base = store.open_refresh_base(candidate.manifest_sha256)
    assert "industry_membership" not in refresh_base.canonical


def test_industry_family_coverage_can_lag_market_coverage(tmp_path: Path) -> None:
    canonical = _canonical()
    store = MountedGenerationStore(tmp_path)
    candidate = store.materialize(
        canonical,
        prepared_at=datetime(2026, 8, 9, 0, 0, tzinfo=UTC),
        source_name="deterministic-test",
        source_lineage={"snapshot": "industry-lags-market"},
    )
    root = _manifest(tmp_path, candidate.manifest_sha256)
    industry_index = next(
        index
        for index, family in enumerate(root["families"])
        if family["family_id"] == "equity.industry_membership"
    )
    industry_reference = root["families"][industry_index]
    industry_manifest = _manifest(
        tmp_path,
        industry_reference["manifest_sha256"],
    )
    lagging_coverage = dict(industry_reference["dataset_coverage"])
    lagging_coverage["end"] = canonical["research_calendar"][-2]
    industry_reference["dataset_coverage"] = lagging_coverage
    industry_manifest["dataset_coverage"] = lagging_coverage
    _replace_family_manifest(tmp_path, root, industry_index, industry_manifest)
    lagging_generation = _write_candidate_root(tmp_path, root)

    validated = store.validate_generation(lagging_generation)

    industry = next(
        family for family in validated.families if family.family_id == "equity.industry_membership"
    )
    assert industry.dataset_coverage["end"] == canonical["research_calendar"][-2]


@pytest.mark.parametrize(
    ("boundary", "value"),
    (
        ("start", "2024-01-01"),
        ("end", "2027-01-04"),
    ),
)
def test_industry_family_coverage_cannot_exceed_market_coverage(
    tmp_path: Path,
    boundary: str,
    value: str,
) -> None:
    store = MountedGenerationStore(tmp_path)
    candidate = store.materialize(
        _canonical(),
        prepared_at=datetime(2026, 8, 9, 0, 0, tzinfo=UTC),
        source_name="deterministic-test",
        source_lineage={"snapshot": "industry-exceeds-market"},
    )
    root = _manifest(tmp_path, candidate.manifest_sha256)
    industry_index = next(
        index
        for index, family in enumerate(root["families"])
        if family["family_id"] == "equity.industry_membership"
    )
    industry_reference = root["families"][industry_index]
    industry_manifest = _manifest(
        tmp_path,
        industry_reference["manifest_sha256"],
    )
    outside_coverage = dict(industry_reference["dataset_coverage"])
    outside_coverage[boundary] = value
    industry_reference["dataset_coverage"] = outside_coverage
    industry_manifest["dataset_coverage"] = outside_coverage
    _replace_family_manifest(tmp_path, root, industry_index, industry_manifest)
    outside_generation = _write_candidate_root(tmp_path, root)

    with pytest.raises(GenerationStoreError, match="exceeds Market Coverage"):
        store.inspect_root(outside_generation)


def test_industry_publication_reuses_prevalidated_unchanged_families(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    canonical = _canonical()
    del canonical["industry_membership"]
    store = MountedGenerationStore(tmp_path)
    market = store.materialize(
        canonical,
        prepared_at=datetime(2026, 8, 13, tzinfo=UTC),
        source_name="market-without-industry",
        source_lineage={"snapshot": "market"},
    )
    candidate = store.materialize_industry_candidate(
        market.manifest_sha256,
        [
            {
                "instrument_id": "equity:A.SH",
                "active_from": canonical["research_calendar"][0],
                "active_to": "",
                "sw2021_l1": "801780",
                "sw2021_l2": "801783",
                "sw2021_l3": "851911",
            }
        ],
        observation_through_session=canonical["research_calendar"][-1],
    )

    def reject_full_generation_scan(_manifest_sha256: str) -> None:
        pytest.fail("Industry publication reopened unchanged Dataset Families")

    with monkeypatch.context() as patcher:
        patcher.setattr(store, "validate_generation", reject_full_generation_scan)
        patcher.setattr(store, "validate_market_generation", reject_full_generation_scan)
        composed = store.compose_industry_candidate(
            market.manifest_sha256,
            candidate.manifest_sha256,
            prepared_at=datetime(2026, 8, 14, tzinfo=UTC),
            publication_coordinate="a" * 64,
        )

    assert store.validate_generation(composed.manifest_sha256) == composed


@pytest.mark.parametrize("include_industry", (True, False))
def test_registered_optional_family_does_not_invalidate_existing_generation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, include_industry: bool,
) -> None:
    canonical = _canonical()
    if not include_industry:
        del canonical["industry_membership"]
    store = MountedGenerationStore(tmp_path)
    generation = store.materialize(
        canonical,
        prepared_at=datetime(2026, 8, 13, tzinfo=UTC),
        source_name="existing-families",
        source_lineage={"snapshot": "fixed"},
    )
    supported = generation_store_module.NON_FINANCIAL_FAMILY_SPECS
    optional = replace(supported[-1], family_id="equity.optional_test")
    monkeypatch.setattr(
        generation_store_module, "NON_FINANCIAL_FAMILY_SPECS", (*supported, optional),
    )

    assert store.validate_generation(generation.manifest_sha256) == generation
    assert store.open_admission(generation.manifest_sha256).generation == generation


def test_industry_candidate_replaces_only_industry_family(tmp_path: Path) -> None:
    canonical = _canonical()
    del canonical["industry_membership"]
    store = MountedGenerationStore(tmp_path)
    market = store.materialize(
        canonical,
        prepared_at=datetime(2026, 8, 13, tzinfo=UTC),
        source_name="market-without-industry",
        source_lineage={"snapshot": "market"},
    )
    rows = [
        {
            "instrument_id": "equity:A.SH",
            "active_from": canonical["research_calendar"][0],
            "active_to": "",
            "sw2021_l1": "801780",
            "sw2021_l2": "801783",
            "sw2021_l3": "851911",
        }
    ]

    candidate = store.materialize_industry_candidate(
        market.manifest_sha256,
        rows,
        observation_through_session=canonical["research_calendar"][-2],
    )
    composed = store.compose_industry_candidate(
        market.manifest_sha256,
        candidate.manifest_sha256,
        prepared_at=datetime(2026, 8, 14, tzinfo=UTC),
        publication_coordinate="a" * 64,
    )

    industry = next(
        family for family in composed.families if family.family_id == "equity.industry_membership"
    )
    assert industry == candidate
    assert industry.dataset_coverage == {
        "kind": "membership-range",
        "start": canonical["research_calendar"][0],
        "end": canonical["research_calendar"][-2],
        "membership_count": 1,
    }
    assert {
        family.family_id: family.manifest_sha256
        for family in composed.families
        if family.family_id != "equity.industry_membership"
    } == {family.family_id: family.manifest_sha256 for family in market.families}


@pytest.mark.parametrize("field,value", [
    ("sw2021_l1", "801780.SI"),
    ("sw2021_l1", "999999"),
    ("sw2021_l2", "801783.SI"),
    ("sw2021_l3", "invalid"),
])
@pytest.mark.parametrize("publication", ["bootstrap", "industry_candidate"])
def test_industry_publication_rejects_codes_outside_canonical_contract(
    tmp_path: Path, field: str, value: str, publication: str,
) -> None:
    canonical = _canonical()
    rows = canonical["industry_membership"]
    rows[0][field] = value
    store = MountedGenerationStore(tmp_path)

    if publication == "bootstrap":
        with pytest.raises(GenerationStoreError, match="Industry Membership codes are invalid"):
            store.materialize(
                canonical, prepared_at=datetime(2026, 8, 13, tzinfo=UTC),
                source_name="invalid-industry", source_lineage={"snapshot": "fixed"},
            )
    else:
        del canonical["industry_membership"]
        market = store.materialize(
            canonical, prepared_at=datetime(2026, 8, 13, tzinfo=UTC),
            source_name="market", source_lineage={"snapshot": "fixed"},
        )
        with pytest.raises(GenerationStoreError, match="Industry Membership codes are invalid"):
            store.materialize_industry_candidate(
                market.manifest_sha256, rows,
                observation_through_session=canonical["research_calendar"][-1],
            )


def test_industry_candidate_coverage_cannot_exceed_market(tmp_path: Path) -> None:
    canonical = _canonical()
    del canonical["industry_membership"]
    store = MountedGenerationStore(tmp_path)
    market = store.materialize(
        canonical,
        prepared_at=datetime(2026, 8, 13, tzinfo=UTC),
        source_name="market-without-industry",
        source_lineage={"snapshot": "market"},
    )

    with pytest.raises(GenerationStoreError, match="Industry Coverage exceeds Market Coverage"):
        store.materialize_industry_candidate(
            market.manifest_sha256,
            [],
            observation_through_session="2026-08-14",
        )


def test_market_refresh_inherits_industry_publication_coordinate(tmp_path: Path) -> None:
    predecessor = _canonical()
    replacement = _canonical(GENERATION_SESSION_PARTITION_COUNT + 2)
    del predecessor["industry_membership"]
    del replacement["industry_membership"]
    store = MountedGenerationStore(tmp_path)
    market = store.materialize(
        predecessor,
        prepared_at=datetime(2026, 8, 13, tzinfo=UTC),
        source_name="market",
        source_lineage={"snapshot": "market"},
    )
    candidate = store.materialize_industry_candidate(
        market.manifest_sha256,
        [
            {
                "instrument_id": "equity:A.SH",
                "active_from": predecessor["research_calendar"][0],
                "active_to": "",
                "sw2021_l1": "801780",
                "sw2021_l2": "801783",
                "sw2021_l3": "851911",
            }
        ],
        observation_through_session=predecessor["research_calendar"][-1],
    )
    industry = store.compose_industry_candidate(
        market.manifest_sha256,
        candidate.manifest_sha256,
        prepared_at=datetime(2026, 8, 14, tzinfo=UTC),
        publication_coordinate="b" * 64,
    )

    refreshed = store.materialize_refresh(
        predecessor_manifest_sha256=industry.manifest_sha256,
        replacement_canonical=replacement,
        replace_from_session=predecessor["research_calendar"][-20],
        prepared_at=datetime(2026, 8, 15, tzinfo=UTC),
        source_name="market-refresh",
        source_lineage={"snapshot": "next-market"},
    )

    assert refreshed.industry_publication_coordinate == "b" * 64
    assert (
        next(
            family.manifest_sha256
            for family in refreshed.families
            if family.family_id == "equity.industry_membership"
        )
        == candidate.manifest_sha256
    )


def test_market_refresh_reuses_industry_family_manifest_and_coverage(
    tmp_path: Path,
) -> None:
    predecessor_canonical = _canonical()
    replacement_canonical = _canonical(GENERATION_SESSION_PARTITION_COUNT + 2)
    store = MountedGenerationStore(tmp_path)
    predecessor = store.materialize(
        predecessor_canonical,
        prepared_at=datetime(2026, 8, 9, 0, 0, tzinfo=UTC),
        source_name="deterministic-test",
        source_lineage={"snapshot": "predecessor"},
    )
    predecessor_root = _manifest(tmp_path, predecessor.manifest_sha256)
    predecessor_industry = next(
        family
        for family in predecessor_root["families"]
        if family["family_id"] == "equity.industry_membership"
    )

    successor = store.materialize_refresh(
        predecessor_manifest_sha256=predecessor.manifest_sha256,
        replacement_canonical=replacement_canonical,
        replace_from_session=predecessor_canonical["research_calendar"][-20],
        prepared_at=datetime(2026, 8, 10, 0, 0, tzinfo=UTC),
        source_name="deterministic-test",
        source_lineage={"snapshot": "market-only-refresh"},
    )

    successor_root = _manifest(tmp_path, successor.manifest_sha256)
    successor_industry = next(
        family
        for family in successor_root["families"]
        if family["family_id"] == "equity.industry_membership"
    )
    assert successor.data_through_session == replacement_canonical["research_calendar"][-1]
    assert successor_industry == predecessor_industry
    assert (
        successor_industry["dataset_coverage"]["end"]
        == (predecessor_canonical["research_calendar"][-1])
    )
    assert store.validate_generation(successor.manifest_sha256) == successor


def test_family_generation_reuses_manifests_and_objects_for_reordered_content(
    tmp_path: Path,
) -> None:
    canonical = _canonical()
    reordered = copy.deepcopy(canonical)
    for table in (
        "instruments",
        "prices",
        "trading_states",
        "price_limits",
        "base_pool",
        "industry_membership",
        "field_catalog",
    ):
        reordered[table] = list(reversed(reordered[table]))
    reordered["liquidity_universes"] = {
        name: list(reversed(rows))
        for name, rows in reversed(tuple(reordered["liquidity_universes"].items()))
    }
    store = MountedGenerationStore(tmp_path)
    preparation = {
        "prepared_at": datetime(2026, 8, 9, 0, 0, tzinfo=UTC),
        "source_name": "deterministic-test",
        "source_lineage": {"snapshot": "fixed"},
    }

    first = store.materialize(canonical, **preparation)
    first_inventory = store.inventory()
    second = store.materialize(reordered, **preparation)

    assert second == first
    assert store.inventory() == first_inventory


def test_market_slice_skips_unrequested_families_and_session_partitions(
    tmp_path: Path,
) -> None:
    canonical = _canonical(GENERATION_SESSION_PARTITION_COUNT * 3)
    for rows in canonical["liquidity_universes"].values():
        for row in rows:
            row["instrument_ids"] = ["equity:A.SH"]
    store = MountedGenerationStore(tmp_path)
    generation = store.materialize(
        canonical,
        prepared_at=datetime(2026, 8, 9, 0, 0, tzinfo=UTC),
        source_name="deterministic-test",
        source_lineage={"snapshot": "fixed"},
    )
    root = _manifest(tmp_path, generation.manifest_sha256)
    eod_family = next(
        family for family in root["families"] if family["family_id"] == "equity.eod_price"
    )
    eod_manifest = _manifest(tmp_path, eod_family["manifest_sha256"])
    eod_table = _manifest(tmp_path, eod_manifest["tables"][0]["manifest_sha256"])
    _object_path(tmp_path, eod_table["objects"][0]["sha256"]).write_bytes(b"unrequested")
    factor_family = next(
        family for family in root["families"] if family["family_id"] == "equity.adjustment_factor"
    )
    factor_manifest = _manifest(tmp_path, factor_family["manifest_sha256"])
    factor_table = _manifest(tmp_path, factor_manifest["tables"][0]["manifest_sha256"])
    for object_reference in factor_table["objects"]:
        _object_path(tmp_path, object_reference["sha256"]).write_bytes(b"unrequested")
    sessions = canonical["research_calendar"][-2:]
    market = store.read_market_slice(
        generation.manifest_sha256,
        sessions=sessions,
        universe_name="top300",
        neutralization="none",
        field_bindings={"price.close.adjusted": "close"},
    )

    assert list(market.research_data.sessions) == sessions
    assert list(market.research_data.instruments) == ["equity:A.SH"]
    assert set(market.research_data.fields) == {"price.close.adjusted"}
    assert set(market.research_data.fields["price.close.adjusted"]) == {
        (session, "equity:A.SH") for session in sessions
    }


@pytest.mark.parametrize(
    "reader", ("read_market_slice", "read_composite_slice", "read_columnar_slice")
)
def test_slice_rejects_fields_absent_from_frozen_generation(tmp_path: Path, reader: str) -> None:
    store = MountedGenerationStore(tmp_path)
    generation = store.materialize(
        _canonical(),
        prepared_at=datetime(2026, 8, 9, 0, 0, tzinfo=UTC),
        source_name="deterministic-test",
        source_lineage={"snapshot": "fixed"},
    )
    extra = {"fact_instrument_ids": frozenset()} if reader == "read_columnar_slice" else {}
    with pytest.raises(GenerationStoreError, match="unavailable in Generation"):
        getattr(store, reader)(
            generation.manifest_sha256,
            sessions=[generation.research_sessions[-1]],
            universe_name="top300",
            neutralization="none",
            field_bindings={"price.high.adjusted": "high"},
            **extra,
        )


def test_columnar_slice_resolves_alpha_names_to_physical_columns(tmp_path: Path) -> None:
    canonical = _canonical()
    canonical["field_catalog"] = [
        field for field in field_catalog(str(canonical["research_calendar"][-1]))
        if field["alpha_authorable"]
    ]
    store = MountedGenerationStore(tmp_path)
    generation = store.materialize(
        canonical,
        prepared_at=datetime(2026, 8, 9, 0, 0, tzinfo=UTC),
        source_name="deterministic-test",
        source_lineage={"snapshot": "fixed"},
    )
    session = str(canonical["research_calendar"][-1])
    field_bindings = {
        "price.open.adjusted": "open",
        "price.high.adjusted": "high",
        "price.low.adjusted": "low",
        "price.close.adjusted": "close",
        "market.volume.shares": "volume",
        "market.turnover.cny": "amount",
    }

    research_data = store.read_columnar_slice(
        generation.manifest_sha256,
        sessions=[session],
        universe_name="top300",
        neutralization="none",
        field_bindings=field_bindings,
        fact_instrument_ids=frozenset(),
    )
    instrument = "equity:A.SH"
    matrices = research_data.numeric_field_matrices(
        tuple(field_bindings),
        (instrument,),
    )

    assert {field_id: matrix[0, 0] for field_id, matrix in matrices.items()} == {
        "price.open.adjusted": pytest.approx(float(canonical["prices"][-2]["open_adj"])),
        "price.high.adjusted": pytest.approx(float(canonical["prices"][-2]["high_adj"])),
        "price.low.adjusted": pytest.approx(float(canonical["prices"][-2]["low_adj"])),
        "price.close.adjusted": pytest.approx(float(canonical["prices"][-2]["close_adj"])),
        "market.volume.shares": pytest.approx(float(canonical["prices"][-2]["volume_shares"])),
        "market.turnover.cny": pytest.approx(float(canonical["prices"][-2]["turnover_cny"])),
    }


def test_strategy_history_reads_unloaded_fields_before_slice_start_from_pinned_generation(tmp_path):
    from thesistrace.research_kernel.direct_strategy import program_context, program_history

    canonical = _canonical()
    canonical["field_catalog"] = [
        field for field in field_catalog(str(canonical["research_calendar"][-1]))
        if field["alpha_authorable"]
    ]
    store = MountedGenerationStore(tmp_path)
    generation = store.materialize(
        canonical, prepared_at=datetime(2026, 8, 9, tzinfo=UTC),
        source_name="deterministic-test", source_lineage={"snapshot": "fixed"},
    )
    calendar = canonical["research_calendar"]
    day = str(calendar[-2])
    data = store.read_columnar_slice(
        generation.manifest_sha256, sessions=[day], universe_name="top300",
        neutralization=None, field_bindings={"price.close.adjusted": "close"},
        fact_instrument_ids=frozenset(),
    )
    assert "price.open.adjusted" not in data.fields
    context = program_context(data, session=day, completed_sessions=1,
                              account={"positions": []}, fills=[], rejections=[])
    read = program_history(data.snapshot().slice_sessions((day,)), context)
    history = read({"field_id": "price.open.adjusted", "days": 10,
                    "instruments": ["equity:A.SH"]})
    expected_sessions = list(calendar[max(0, len(calendar) - 11):-1])
    assert history.sessions == tuple(expected_sessions)
    assert history.instruments == ("equity:A.SH",)
    assert history.array.tolist() == [[
        float(row["open_adj"]) for row in canonical["prices"]
        if row["instrument_id"] == "equity:A.SH" and row["session"] in expected_sessions
    ]]
    assert str(calendar[-1]) not in history.sessions
    with pytest.raises(ValueError, match="unavailable"):
        read({"field_id": "unknown", "days": 1, "instruments": None})


def test_strategy_history_reuses_a_projection_without_leaking_dates_or_instruments(tmp_path):
    from thesistrace.data.io_metrics import measure_data_io

    canonical = _canonical()
    store = MountedGenerationStore(tmp_path)
    generation = store.materialize(
        canonical, prepared_at=datetime(2026, 8, 9, tzinfo=UTC),
        source_name="deterministic-test", source_lineage={"snapshot": "fixed"},
    )
    calendar = canonical["research_calendar"]
    with measure_data_io() as first_io:
        store.read_strategy_history(
            generation.manifest_sha256, session=calendar[-2],
            field_id="price.close.adjusted", days=3, instruments=["equity:A.SH"],
        )
    assert first_io.parquet_object_opens > 0
    with measure_data_io() as second_io:
        history = store.read_strategy_history(
            generation.manifest_sha256, session=calendar[-3],
            field_id="price.close.adjusted", days=2, instruments=["equity:B.SZ"],
        )
    assert second_io.parquet_object_opens == 0
    assert history.sessions == tuple(calendar[-4:-2])
    assert history.instruments == ("equity:B.SZ",)
    assert history.array.tolist() == [[
        float(row["close_adj"]) for row in canonical["prices"]
        if row["instrument_id"] == "equity:B.SZ" and row["session"] in calendar[-4:-2]
    ]]
    # A host caller may mutate the selection without poisoning immutable cached data.
    history.array[0, 0] = -1
    repeated = store.read_strategy_history(
        generation.manifest_sha256, session=calendar[-3],
        field_id="price.close.adjusted", days=2, instruments=["equity:B.SZ"],
    )
    assert repeated.array[0, 0] != -1


def test_strategy_history_preserves_decimal_rounding_and_requested_axis_order(tmp_path):
    canonical = _canonical(3)
    for row in canonical["prices"]:
        row["close_raw"] = row["close_raw"].replace(".5000", ".2900")
        row["close_adj"] = row["close_adj"].replace(".50000000", ".29000000")
    store = MountedGenerationStore(tmp_path)
    generation = store.materialize(
        canonical, prepared_at=datetime(2026, 8, 9, tzinfo=UTC),
        source_name="deterministic-test", source_lineage={"snapshot": "fixed"},
    )
    calendar = canonical["research_calendar"]
    instruments = ("equity:B.SZ", "equity:A.SH")
    history = store.read_strategy_history(
        generation.manifest_sha256, session=calendar[1],
        field_id="price.close.adjusted", days=2, instruments=instruments,
    )
    assert history.sessions == tuple(calendar[:2])
    assert history.array.tolist() == [[11.29, 12.29], [10.29, 11.29]]
    assert history.instruments == instruments
    empty = store.read_strategy_history(
        generation.manifest_sha256, session=calendar[1],
        field_id="price.close.adjusted", days=2, instruments=(),
    )
    assert empty.sessions == tuple(calendar[:2])
    assert empty.instruments == ()
    assert empty.array.shape == (0, 2)


def test_market_slice_rejects_a_corrupt_selected_session_partition(
    tmp_path: Path,
) -> None:
    canonical = _canonical(GENERATION_SESSION_PARTITION_COUNT * 3)
    for rows in canonical["liquidity_universes"].values():
        for row in rows:
            row["instrument_ids"] = ["equity:A.SH"]
    store = MountedGenerationStore(tmp_path)
    generation = store.materialize(
        canonical,
        prepared_at=datetime(2026, 8, 9, 0, 0, tzinfo=UTC),
        source_name="deterministic-test",
        source_lineage={"snapshot": "fixed"},
    )
    root = _manifest(tmp_path, generation.manifest_sha256)
    eod_family = next(
        family for family in root["families"] if family["family_id"] == "equity.eod_price"
    )
    eod_manifest = _manifest(tmp_path, eod_family["manifest_sha256"])
    eod_table = _manifest(tmp_path, eod_manifest["tables"][0]["manifest_sha256"])
    selected_object = eod_table["objects"][-1]
    _object_path(tmp_path, selected_object["sha256"]).write_bytes(b"corrupt-selected")

    with pytest.raises(GenerationStoreError, match="byte count|checksum"):
        store.read_market_slice(
            generation.manifest_sha256,
            sessions=canonical["research_calendar"][-2:],
            universe_name="top300",
            neutralization="none",
            field_bindings={"price.close.adjusted": "close"},
        )


def test_market_slice_projects_only_required_auxiliary_and_field_columns(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = MountedGenerationStore(tmp_path)
    generation = store.materialize(
        _canonical(),
        prepared_at=datetime(2026, 8, 9, 0, 0, tzinfo=UTC),
        source_name="deterministic-test",
        source_lineage={"snapshot": "fixed"},
    )
    projected_columns: list[tuple[str, ...] | None] = []
    original_iter_batches = pq.ParquetFile.iter_batches

    def recording_iter_batches(
        parquet: pq.ParquetFile,
        *args: object,
        **kwargs: object,
    ) -> Iterator[pa.RecordBatch]:
        columns = kwargs.get("columns")
        projected_columns.append(None if columns is None else tuple(columns))
        return original_iter_batches(parquet, *args, **kwargs)

    monkeypatch.setattr(pq.ParquetFile, "iter_batches", recording_iter_batches)

    store.read_market_slice(
        generation.manifest_sha256,
        sessions=_canonical()["research_calendar"][-2:],
        universe_name="top300",
        neutralization="industry",
        field_bindings={"price.close.adjusted": "close"},
    )

    assert (
        tuple(sorted(("instrument_id", "board", "listed_from", "listed_to"))) in projected_columns
    )
    assert (
        tuple(sorted(("instrument_id", "active_from", "active_to", "sw2021_l1")))
        in projected_columns
    )
    assert (
        tuple(
            sorted(
                (
                    "session_date",
                    "instrument_id",
                    "open_raw",
                    "open_adj",
                    "turnover_amount_cny",
                    "close_raw",
                    "close_adj",
                )
            )
        )
        in projected_columns
    )


def test_admission_reads_only_root_and_family_descriptors(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    generation = MountedGenerationStore(tmp_path).materialize(
        _canonical(),
        prepared_at=datetime(2026, 8, 9, tzinfo=UTC),
        source_name="test",
        source_lineage={"fixture": "admission"},
    )

    def reject_parquet(*args: object, **kwargs: object) -> None:
        del args, kwargs
        raise AssertionError("admission opened Parquet")

    monkeypatch.setattr("thesistrace.data.generation_store.pq.read_table", reject_parquet)

    admission = MountedGenerationStore(tmp_path).open_admission(generation.manifest_sha256)

    assert admission.research_calendar == tuple(_canonical()["research_calendar"])


@pytest.mark.parametrize(
    ("sessions", "universe", "neutralization", "field_bindings", "message"),
    [
        ([], "top300", "none", {"price.close.adjusted": "close"}, "sessions"),
        (
            ["2026-08-05", "2026-08-04"],
            "top300",
            "none",
            {"price.close.adjusted": "close"},
            "sessions",
        ),
        (
            ["2026-08-04"],
            "unknown",
            "none",
            {"price.close.adjusted": "close"},
            "Universe",
        ),
        (
            ["2026-08-04"],
            "top300",
            "market",
            {"price.close.adjusted": "close"},
            "Neutralization",
        ),
        (
            ["2026-08-04"],
            "top300",
            "none",
            {"price.close.adjusted": "unknown"},
            "binding",
        ),
    ],
)
def test_market_slice_rejects_invalid_explicit_selection(
    tmp_path: Path,
    sessions: list[str],
    universe: str,
    neutralization: str,
    field_bindings: dict[str, str],
    message: str,
) -> None:
    generation = MountedGenerationStore(tmp_path).materialize(
        _canonical(),
        prepared_at=datetime(2026, 8, 9, tzinfo=UTC),
        source_name="test",
        source_lineage={"fixture": "selection"},
    )

    with pytest.raises(GenerationStoreError, match=message):
        MountedGenerationStore(tmp_path).read_market_slice(
            generation.manifest_sha256,
            sessions=sessions,
            universe_name=universe,
            neutralization=neutralization,
            field_bindings=field_bindings,
        )


@pytest.mark.parametrize("damage", ["missing", "corrupt", "mismatched"])
def test_family_generation_rejects_invalid_family_descriptors(
    tmp_path: Path,
    damage: str,
) -> None:
    store = MountedGenerationStore(tmp_path)
    candidate = store.materialize(
        _canonical(),
        prepared_at=datetime(2026, 8, 9, 0, 0, tzinfo=UTC),
        source_name="deterministic-test",
        source_lineage={"snapshot": "fixed"},
    )
    root = _manifest(tmp_path, candidate.manifest_sha256)
    family_reference = root["families"][0]
    family_path = _manifest_path(tmp_path, family_reference["manifest_sha256"])
    if damage == "missing":
        family_path.unlink()
    elif damage == "corrupt":
        family_path.write_bytes(b"corrupt")
    else:
        family_manifest = _manifest(tmp_path, family_reference["manifest_sha256"])
        family_manifest["family_id"] = "equity.wrong"
        mismatched_bytes = canonical_json_bytes(family_manifest)
        mismatched_sha256 = hashlib.sha256(mismatched_bytes).hexdigest()
        mismatched_path = _manifest_path(tmp_path, mismatched_sha256)
        mismatched_path.parent.mkdir(parents=True, exist_ok=True)
        mismatched_path.write_bytes(mismatched_bytes)
        root["families"][0]["manifest_sha256"] = mismatched_sha256
        root["families"][0]["manifest_byte_count"] = len(mismatched_bytes)
        identity = {
            "schema_contract": root["schema_contract"],
            "data_through_session": root["data_through_session"],
            "research_sessions": root["research_sessions"],
            "field_availability": root["field_availability"],
            "families": root["families"],
            "financial_research_readiness": root["financial_research_readiness"],
        }
        root["data_identity"] = hashlib.sha256(canonical_json_bytes(identity)).hexdigest()
        replacement_bytes = canonical_json_bytes(root)
        replacement_sha256 = hashlib.sha256(replacement_bytes).hexdigest()
        replacement_path = _manifest_path(tmp_path, replacement_sha256)
        replacement_path.parent.mkdir(parents=True, exist_ok=True)
        replacement_path.write_bytes(replacement_bytes)
        candidate = MountedFamilyGenerationDescriptor(
            manifest_sha256=replacement_sha256,
            data_identity=root["data_identity"],
            schema_contract=root["schema_contract"],
            data_through_session=root["data_through_session"],
            research_sessions=tuple(root["research_sessions"]),
            field_availability=tuple(root["field_availability"]),
            preparation=root["preparation"],
            families=candidate.families,
        )

    with pytest.raises(
        GenerationStoreError,
        match="missing|checksum|byte count|incompatible",
    ):
        store.validate_generation(candidate.manifest_sha256)


def test_family_generation_rejects_missing_physical_object(tmp_path: Path) -> None:
    store = MountedGenerationStore(tmp_path)
    candidate = store.materialize(
        _canonical(),
        prepared_at=datetime(2026, 8, 9, 0, 0, tzinfo=UTC),
        source_name="deterministic-test",
        source_lineage={"snapshot": "fixed"},
    )
    root = _manifest(tmp_path, candidate.manifest_sha256)
    family_reference = root["families"][0]
    family_manifest = _manifest(tmp_path, family_reference["manifest_sha256"])
    table_reference = family_manifest["tables"][0]
    table_manifest = _manifest(tmp_path, table_reference["manifest_sha256"])
    table_manifest["objects"][0]["sha256"] = "a" * 64
    table_sha256, table_bytes = _write_manifest(tmp_path, table_manifest)
    table_reference["manifest_sha256"] = table_sha256
    table_reference["manifest_byte_count"] = len(table_bytes)
    _replace_family_manifest(tmp_path, root, 0, family_manifest)
    replacement_sha256 = _write_candidate_root(tmp_path, root)

    with pytest.raises(GenerationStoreError, match="missing"):
        store.validate_generation(replacement_sha256)


def test_family_generation_rejects_wrong_physical_schema(tmp_path: Path) -> None:
    store = MountedGenerationStore(tmp_path)
    candidate = store.materialize(
        _canonical(),
        prepared_at=datetime(2026, 8, 9, 0, 0, tzinfo=UTC),
        source_name="deterministic-test",
        source_lineage={"snapshot": "fixed"},
    )
    root = _manifest(tmp_path, candidate.manifest_sha256)
    family_index = 0
    family_reference = root["families"][family_index]
    family_manifest = _manifest(tmp_path, family_reference["manifest_sha256"])
    table_reference = family_manifest["tables"][0]
    table_manifest = _manifest(tmp_path, table_reference["manifest_sha256"])
    output = pa.BufferOutputStream()
    pq.write_table(pa.table({"wrong": ["2024-01-02"]}), output)
    content = output.getvalue().to_pybytes()
    sha256 = hashlib.sha256(content).hexdigest()
    object_path = _object_path(tmp_path, sha256)
    object_path.parent.mkdir(parents=True, exist_ok=True)
    object_path.write_bytes(content)
    object_reference = table_manifest["objects"][0]
    object_reference["sha256"] = sha256
    object_reference["byte_count"] = len(content)
    table_sha256, table_bytes = _write_manifest(tmp_path, table_manifest)
    table_reference["manifest_sha256"] = table_sha256
    table_reference["manifest_byte_count"] = len(table_bytes)
    _replace_family_manifest(tmp_path, root, family_index, family_manifest)
    replacement_sha256 = _write_candidate_root(tmp_path, root)

    with pytest.raises(GenerationStoreError, match="schema is incompatible"):
        store.validate_generation(replacement_sha256)


def test_family_generation_rejects_self_consistent_shorter_family_coverage(
    tmp_path: Path,
) -> None:
    store = MountedGenerationStore(tmp_path)
    candidate = store.materialize(
        _canonical(),
        prepared_at=datetime(2026, 8, 9, 0, 0, tzinfo=UTC),
        source_name="deterministic-test",
        source_lineage={"snapshot": "fixed"},
    )
    root = _manifest(tmp_path, candidate.manifest_sha256)
    price_index = next(
        index
        for index, family in enumerate(root["families"])
        if family["family_id"] == "equity.eod_price"
    )
    price_reference = root["families"][price_index]
    price_manifest = _manifest(tmp_path, price_reference["manifest_sha256"])
    shorter = dict(price_reference["dataset_coverage"])
    shorter["start"] = shorter["end"]
    shorter["session_count"] = 1
    price_reference["dataset_coverage"] = shorter
    price_manifest["dataset_coverage"] = shorter
    _replace_family_manifest(tmp_path, root, price_index, price_manifest)
    replacement_sha256 = _write_candidate_root(tmp_path, root)

    with pytest.raises(GenerationStoreError, match="not synchronized"):
        store.validate_generation(replacement_sha256)


def test_family_generation_rejects_incomplete_preparation_metadata(
    tmp_path: Path,
) -> None:
    store = MountedGenerationStore(tmp_path)
    candidate = store.materialize(
        _canonical(),
        prepared_at=datetime(2026, 8, 9, 0, 0, tzinfo=UTC),
        source_name="deterministic-test",
        source_lineage={"snapshot": "fixed"},
    )
    root = _manifest(tmp_path, candidate.manifest_sha256)
    del root["preparation"]["source_name"]
    replacement_sha256 = _write_candidate_root(tmp_path, root)

    with pytest.raises(GenerationStoreError, match="preparation"):
        store.inspect_root(replacement_sha256)


def test_family_generation_rejects_coverage_not_backed_by_physical_data(
    tmp_path: Path,
) -> None:
    canonical = _canonical()
    canonical["field_catalog"] = canonical["field_catalog"][:1]
    store = MountedGenerationStore(tmp_path)
    candidate = store.materialize(
        canonical,
        prepared_at=datetime(2026, 8, 9, 0, 0, tzinfo=UTC),
        source_name="deterministic-test",
        source_lineage={"snapshot": "fixed"},
    )
    root = _manifest(tmp_path, candidate.manifest_sha256)
    catalog_index = next(
        index
        for index, family in enumerate(root["families"])
        if family["family_id"] == "data.field_catalog"
    )
    catalog_reference = root["families"][catalog_index]
    catalog_manifest = _manifest(tmp_path, catalog_reference["manifest_sha256"])
    false_coverage = {"kind": "field-set", "field_count": 2}
    catalog_reference["dataset_coverage"] = false_coverage
    catalog_manifest["dataset_coverage"] = false_coverage
    _replace_family_manifest(tmp_path, root, catalog_index, catalog_manifest)
    root["field_availability"] = [
        "market.turnover.cny",
        "price.close.adjusted",
    ]
    replacement_sha256 = _write_candidate_root(tmp_path, root)

    with pytest.raises(GenerationStoreError, match="root projection|Coverage projection"):
        store.validate_generation(replacement_sha256)


def test_materialized_generation_reopens_every_canonical_table_after_restart(
    tmp_path: Path,
) -> None:
    canonical = _canonical()
    store = MountedGenerationStore(tmp_path)

    materialized = store.materialize(
        canonical,
        prepared_at=datetime(2026, 8, 9, 0, 0, tzinfo=UTC),
        source_name="deterministic-test",
        source_lineage={"snapshot": "fixed"},
    )
    reopened = MountedGenerationStore(tmp_path).validate_generation(materialized.manifest_sha256)

    assert reopened.manifest_sha256 == materialized.manifest_sha256
    assert reopened.data_identity == materialized.data_identity
    assert reopened.families[0].dataset_coverage == {
        "kind": "research-session-range",
        "start": canonical["research_calendar"][0],
        "end": canonical["research_calendar"][-1],
        "session_count": len(canonical["research_calendar"]),
    }
    assert reopened.data_through_session == canonical["research_calendar"][-1]
    assert reopened.field_availability == (
        "market.turnover.cny",
        "price.close.adjusted",
    )
    assert reopened.preparation == {
        "prepared_at": "2026-08-09T00:00:00+00:00",
        "source_lineage_sha256": hashlib.sha256(
            canonical_json_bytes({"snapshot": "fixed"})
        ).hexdigest(),
        "source_name": "deterministic-test",
    }
    assert _open_all(MountedGenerationStore(tmp_path), materialized.manifest_sha256) == canonical

    root = _manifest(tmp_path, materialized.manifest_sha256)
    assert len(canonical_json_bytes(root)) <= GENERATION_MANIFEST_MAX_BYTES
    assert root["schema_contract"] == "canonical-research"
    assert "dataset_coverage" not in root
    assert "st_designations" not in {
        table_name for family in root["families"] for table_name in family["table_names"]
    }
    price_family = next(
        family for family in root["families"] if family["family_id"] == "equity.eod_price"
    )
    price_family_manifest = _manifest(tmp_path, price_family["manifest_sha256"])
    price_table = price_family_manifest["tables"][0]
    price_manifest = _manifest(tmp_path, price_table["manifest_sha256"])
    assert len(canonical_json_bytes(price_manifest)) <= GENERATION_MANIFEST_MAX_BYTES
    assert len(price_manifest["objects"]) == 2
    assert price_manifest["partitioning"] == {
        "kind": "research-session-block",
        "session_count": 64,
    }
    assert price_manifest["writer_contract"]["compression"]["codec"] == "zstd"


def test_reordered_source_rows_reuse_identical_physical_data_objects(tmp_path: Path) -> None:
    canonical = _canonical()
    reordered = copy.deepcopy(canonical)
    for table in (
        "instruments",
        "prices",
        "trading_states",
        "price_limits",
        "base_pool",
        "industry_membership",
        "field_catalog",
    ):
        reordered[table] = list(reversed(reordered[table]))
    reordered["liquidity_universes"] = {
        name: list(reversed(rows))
        for name, rows in reversed(tuple(reordered["liquidity_universes"].items()))
    }
    store = MountedGenerationStore(tmp_path)
    preparation = {
        "prepared_at": datetime(2026, 8, 9, 0, 0, tzinfo=UTC),
        "source_name": "deterministic-test",
        "source_lineage": {"snapshot": "fixed"},
    }

    first = store.materialize(canonical, **preparation)
    object_names = sorted(path.name for path in (tmp_path / "objects").rglob("*.parquet"))
    second = store.materialize(reordered, **preparation)

    assert second.data_identity == first.data_identity
    assert second.manifest_sha256 == first.manifest_sha256
    assert sorted(path.name for path in (tmp_path / "objects").rglob("*.parquet")) == object_names
    assert _open_all(MountedGenerationStore(tmp_path), second.manifest_sha256) == canonical


@pytest.mark.parametrize("session_count", (22, 4_000))
def test_refresh_window_and_rewritten_partition_count_do_not_grow_with_history(
    tmp_path: Path,
    session_count: int,
) -> None:
    canonical = _canonical(session_count)
    store = MountedGenerationStore(tmp_path)
    current = store.materialize(
        canonical,
        prepared_at=datetime(2026, 8, 9, 0, 0, tzinfo=UTC),
        source_name="deterministic-test",
        source_lineage={"snapshot": "current"},
    )

    refresh_base = store.open_refresh_base(current.manifest_sha256)
    replacement = copy.deepcopy(refresh_base.canonical)
    prices = replacement["prices"]
    assert isinstance(prices, list)
    prices[-1]["turnover_cny"] = "999999.00"
    replace_from_session = str(replacement["research_calendar"][-20])
    candidate = store.materialize_refresh(
        predecessor_manifest_sha256=current.manifest_sha256,
        replacement_canonical=replacement,
        replace_from_session=replace_from_session,
        prepared_at=datetime(2026, 8, 10, 0, 0, tzinfo=UTC),
        source_name="deterministic-test",
        source_lineage={"snapshot": "refresh"},
    )

    assert len(refresh_base.canonical["research_calendar"]) <= 39
    current_root = _manifest(tmp_path, current.manifest_sha256)
    candidate_root = _manifest(tmp_path, candidate.manifest_sha256)
    current_prices = _family_table_object_sha256s(
        tmp_path, current_root, "equity.eod_price", "eod_prices"
    )
    candidate_prices = _family_table_object_sha256s(
        tmp_path, candidate_root, "equity.eod_price", "eod_prices"
    )
    assert len(set(candidate_prices) - set(current_prices)) == 1
    assert candidate_prices[:-1] == current_prices[:-1]

    reopened = _open_all(store, candidate.manifest_sha256)
    expected = copy.deepcopy(canonical)
    expected["prices"][-1]["turnover_cny"] = "999999.00"
    assert reopened == expected


def test_refresh_canonicalizes_each_rewritten_price_partition_once(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    canonical = _canonical(GENERATION_SESSION_PARTITION_COUNT + 2)
    store = MountedGenerationStore(tmp_path)
    current = store.materialize(
        canonical,
        prepared_at=datetime(2026, 8, 9, 0, 0, tzinfo=UTC),
        source_name="deterministic-test",
        source_lineage={"snapshot": "current"},
    )
    replacement = copy.deepcopy(store.open_refresh_base(current.manifest_sha256).canonical)
    replacement["prices"][-1]["turnover_cny"] = "999999.00"
    original = serialization_module.canonicalize_parquet_rows
    eod_canonicalization_sizes: list[int] = []

    def record_canonicalization(
        rows: Sequence[Mapping[str, object]],
        contract: ParquetWriterContract,
    ) -> list[dict[str, object]]:
        if getattr(contract, "name", None) == "canonical-generation-eod-prices":
            eod_canonicalization_sizes.append(len(rows))
        return original(rows, contract)

    monkeypatch.setattr(
        generation_store_module,
        "canonicalize_parquet_rows",
        record_canonicalization,
    )
    monkeypatch.setattr(
        serialization_module,
        "canonicalize_parquet_rows",
        record_canonicalization,
    )

    store.materialize_refresh(
        predecessor_manifest_sha256=current.manifest_sha256,
        replacement_canonical=replacement,
        replace_from_session=str(replacement["research_calendar"][-20]),
        prepared_at=datetime(2026, 8, 10, 0, 0, tzinfo=UTC),
        source_name="deterministic-test",
        source_lineage={"snapshot": "refresh"},
    )

    assert eod_canonicalization_sizes == [
        GENERATION_SESSION_PARTITION_COUNT * 2,
        GENERATION_SESSION_PARTITION_COUNT * 2,
        4,
    ]


def test_refresh_does_not_open_immutable_partitions_before_its_window(
    tmp_path: Path,
) -> None:
    canonical = _canonical(GENERATION_SESSION_PARTITION_COUNT * 3)
    store = MountedGenerationStore(tmp_path)
    current = store.materialize(
        canonical,
        prepared_at=datetime(2026, 8, 9, 0, 0, tzinfo=UTC),
        source_name="deterministic-test",
        source_lineage={"snapshot": "current"},
    )
    current_root = _manifest(tmp_path, current.manifest_sha256)
    first_price_object = _family_table_object_sha256s(
        tmp_path,
        current_root,
        "equity.eod_price",
        "eod_prices",
    )[0]
    immutable_path = _object_path(tmp_path, first_price_object)
    immutable_bytes = immutable_path.read_bytes()
    immutable_path.write_bytes(b"outside-refresh-window")

    refresh_base = store.open_refresh_base(current.manifest_sha256)
    replacement = copy.deepcopy(refresh_base.canonical)
    replacement["prices"][-1]["turnover_cny"] = "999999.00"
    replace_from_session = str(replacement["research_calendar"][-20])
    candidate = store.materialize_refresh(
        predecessor_manifest_sha256=current.manifest_sha256,
        replacement_canonical=replacement,
        replace_from_session=replace_from_session,
        prepared_at=datetime(2026, 8, 10, 0, 0, tzinfo=UTC),
        source_name="deterministic-test",
        source_lineage={"snapshot": "refresh"},
    )

    immutable_path.write_bytes(immutable_bytes)
    assert store.validate_generation(candidate.manifest_sha256) == candidate


@pytest.mark.parametrize("session_count", (128, 4_000, 4_048))
def test_refresh_publication_validation_scans_only_changed_session_blocks(
    tmp_path: Path, session_count: int,
) -> None:
    from thesistrace.data.io_metrics import measure_data_io

    store, current, candidate = _refresh_validation_fixture(tmp_path, session_count)
    with measure_data_io() as work:
        checked = store.validate_refresh_candidate(
            candidate.manifest_sha256,
            predecessor_manifest_sha256=current.manifest_sha256,
        )
    assert checked == candidate
    # Two stocks, at most two changed 64-session blocks across the market tables.
    # The bound concerns decoded business rows, not timing or private call counts.
    # The small calendar is read for both roots; historical price/state/value
    # rows must remain bounded by the changed block rather than history length.
    assert work.rows_scanned - 2 * session_count < 1_500
    assert store.validate_generation(candidate.manifest_sha256) == checked


@pytest.mark.parametrize("damage", ("missing", "corrupt", "schema", "price_factor", "calendar"))
def test_refresh_publication_validation_rejects_damaged_changed_data(
    tmp_path: Path, damage: str,
) -> None:
    store, current, candidate = _refresh_validation_fixture(tmp_path, 128)
    root = _manifest(tmp_path, candidate.manifest_sha256)
    family_id = "market.research_calendar" if damage == "calendar" else "equity.eod_price"
    family_index = next(i for i, f in enumerate(root["families"])
                        if f["family_id"] == family_id)
    family = _manifest(tmp_path, root["families"][family_index]["manifest_sha256"])
    reference = family["tables"][0]
    table = _manifest(tmp_path, reference["manifest_sha256"])
    object_ref = table["objects"][-1]
    path = _object_path(tmp_path, object_ref["sha256"])
    digest = candidate.manifest_sha256
    if damage == "missing":
        path.unlink()
    elif damage == "corrupt":
        path.write_bytes(b"damaged new data")
    else:
        output = pa.BufferOutputStream()
        if damage == "schema":
            pq.write_table(pa.table({"wrong": [1]}), output)
            content = output.getvalue().to_pybytes()
        else:
            rows = pq.read_table(path).to_pylist()
            if damage == "calendar":
                rows[-1]["session"] = "2030-01-02"
                object_ref["last_sort_key"] = ["2030-01-02"]
            else:
                rows[-1]["close_adj"] += Decimal("1")
            contract = next(s.contract for s in MARKET_CANDIDATE_TABLE_SPECS
                            if s.name == reference["name"])
            content = serialization_module.parquet_bytes(rows, contract)
        sha256 = hashlib.sha256(content).hexdigest()
        altered = _object_path(tmp_path, sha256)
        altered.parent.mkdir(parents=True, exist_ok=True)
        altered.write_bytes(content)
        object_ref.update(sha256=sha256, byte_count=len(content))
        table_sha256, table_bytes = _write_manifest(tmp_path, table)
        reference.update(manifest_sha256=table_sha256, manifest_byte_count=len(table_bytes))
        _replace_family_manifest(tmp_path, root, family_index, family)
        digest = _write_candidate_root(tmp_path, root)
    with pytest.raises(GenerationStoreError):
        store.validate_refresh_candidate(
            digest, predecessor_manifest_sha256=current.manifest_sha256,
        )


def test_refresh_reuses_published_history_but_explicit_audit_detects_its_damage(tmp_path):
    store, current, candidate = _refresh_validation_fixture(tmp_path, 128)
    first = _family_table_object_sha256s(
        tmp_path, _manifest(tmp_path, current.manifest_sha256), "equity.eod_price", "eod_prices",
    )[0]
    _object_path(tmp_path, first).write_bytes(b"damaged previously published history")
    assert store.validate_refresh_candidate(
        candidate.manifest_sha256, predecessor_manifest_sha256=current.manifest_sha256,
    ) == candidate
    with pytest.raises(GenerationStoreError):
        store.validate_generation(candidate.manifest_sha256)


def _refresh_validation_fixture(root: Path, session_count: int):
    store = MountedGenerationStore(root)
    current = store.materialize(
        _canonical(session_count), prepared_at=datetime(2026, 8, 9, tzinfo=UTC),
        source_name="fixture", source_lineage={"fixture": "accepted"},
    )
    replacement = copy.deepcopy(store.open_refresh_base(current.manifest_sha256).canonical)
    replacement["prices"][-1]["turnover_cny"] = "999999.00"
    candidate = store.materialize_refresh(
        predecessor_manifest_sha256=current.manifest_sha256,
        replacement_canonical=replacement,
        replace_from_session=replacement["research_calendar"][-20],
        prepared_at=datetime(2026, 8, 10, tzinfo=UTC),
        source_name="fixture", source_lineage={"fixture": "incremental"},
    )
    return store, current, candidate


def test_reference_inventory_does_not_reopen_parquet_objects(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = MountedGenerationStore(tmp_path)
    generation = store.materialize(
        _canonical(22),
        prepared_at=datetime(2026, 8, 9, 0, 0, tzinfo=UTC),
        source_name="deterministic-test",
        source_lineage={"snapshot": "current"},
    )

    def reject_parquet_open(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("reference inventory must not open Parquet")

    monkeypatch.setattr(store, "_open_partition", reject_parquet_open)

    references = store.referenced_files(generation.manifest_sha256)

    assert GenerationFileRef("manifest", generation.manifest_sha256) in references


def test_admission_projection_opens_only_research_calendar(
    tmp_path: Path,
) -> None:
    canonical = _canonical()
    store = MountedGenerationStore(tmp_path)
    generation = store.materialize(
        canonical,
        prepared_at=datetime(2026, 8, 9, 0, 0, tzinfo=UTC),
        source_name="deterministic-test",
        source_lineage={"snapshot": "fixed"},
    )
    root = _manifest(tmp_path, generation.manifest_sha256)
    price_family = next(
        reference for reference in root["families"] if reference["family_id"] == "equity.eod_price"
    )
    price_family_manifest = _manifest(tmp_path, price_family["manifest_sha256"])
    price_manifest = _manifest(tmp_path, price_family_manifest["tables"][0]["manifest_sha256"])
    _object_path(tmp_path, price_manifest["objects"][0]["sha256"]).unlink()

    admission = MountedGenerationStore(tmp_path).open_admission(generation.manifest_sha256)

    assert admission.generation.manifest_sha256 == generation.manifest_sha256
    assert admission.generation.families[0].dataset_coverage == {
        "kind": "research-session-range",
        "start": canonical["research_calendar"][0],
        "end": canonical["research_calendar"][-1],
        "session_count": len(canonical["research_calendar"]),
    }
    assert admission.generation.field_availability == (
        "market.turnover.cny",
        "price.close.adjusted",
    )
    assert admission.research_calendar == tuple(canonical["research_calendar"])
    assert store.maximum_universe_cardinality(
        generation.manifest_sha256,
        universe="top3000",
        start_session=str(canonical["research_calendar"][0]),
        end_session=str(canonical["research_calendar"][-1]),
    ) == max(
        len({str(instrument_id) for instrument_id in row["instrument_ids"]})
        for row in canonical["liquidity_universes"]["top3000"]
    )
    with pytest.raises(GenerationStoreError, match="missing"):
        MountedGenerationStore(tmp_path).validate_generation(generation.manifest_sha256)


def test_universe_count_uses_manifest_statistics_without_parquet_scans(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    canonical = _canonical(session_count=GENERATION_SESSION_PARTITION_COUNT * 2 + 1)
    store = MountedGenerationStore(tmp_path)
    generation = store.materialize(
        canonical,
        prepared_at=datetime(2026, 8, 9, 0, 0, tzinfo=UTC),
        source_name="deterministic-test",
        source_lineage={"snapshot": "fixed"},
    )
    opened: list[int] = []
    original = store._open_partition_projection

    def record_partition(spec, object_ref, ordinal, *, columns, instrument_ids):
        if spec.name == "liquidity_universes":
            opened.append(ordinal)
        return original(
            spec,
            object_ref,
            ordinal,
            columns=columns,
            instrument_ids=instrument_ids,
        )

    monkeypatch.setattr(store, "_open_partition_projection", record_partition)
    final_session = str(canonical["research_calendar"][-1])

    assert (
        store.maximum_universe_cardinality(
            generation.manifest_sha256,
            universe="top3000",
            start_session=final_session,
            end_session=final_session,
        )
        == 2
    )
    assert opened == []


def test_maximum_universe_cardinality_does_not_count_membership_churn(
    tmp_path: Path,
) -> None:
    canonical = _canonical(session_count=4)
    for rows in canonical["liquidity_universes"].values():
        for ordinal, row in enumerate(rows):
            row["instrument_ids"] = ["equity:A.SH" if ordinal % 2 == 0 else "equity:B.SZ"]
    store = MountedGenerationStore(tmp_path)
    generation = store.materialize(
        canonical,
        prepared_at=datetime(2026, 8, 9, 0, 0, tzinfo=UTC),
        source_name="deterministic-test",
        source_lineage={"snapshot": "membership-churn"},
    )

    assert (
        store.maximum_universe_cardinality(
            generation.manifest_sha256,
            universe="top3000",
            start_session=str(canonical["research_calendar"][0]),
            end_session=str(canonical["research_calendar"][-1]),
        )
        == 1
    )


def test_universe_member_union_cardinalities_count_membership_churn_per_slice(
    tmp_path: Path,
) -> None:
    canonical = _canonical(session_count=4)
    for rows in canonical["liquidity_universes"].values():
        for ordinal, row in enumerate(rows):
            row["instrument_ids"] = ["equity:A.SH" if ordinal % 2 == 0 else "equity:B.SZ"]
    store = MountedGenerationStore(tmp_path)
    generation = store.materialize(
        canonical,
        prepared_at=datetime(2026, 8, 9, 0, 0, tzinfo=UTC),
        source_name="deterministic-test",
        source_lineage={"snapshot": "membership-churn"},
    )
    sessions = tuple(str(value) for value in canonical["research_calendar"])

    counts = store.universe_member_union_cardinalities(
        generation.manifest_sha256,
        universe="top3000",
        session_windows=((sessions[0], sessions[1]), (sessions[2],), sessions),
    )

    assert counts == (2, 1, 2)


@pytest.mark.parametrize("damage", ["missing", "corrupt"])
def test_missing_or_corrupt_object_is_never_reopened_as_a_generation(
    tmp_path: Path,
    damage: str,
) -> None:
    store = MountedGenerationStore(tmp_path)
    generation = store.materialize(
        _canonical(),
        prepared_at=datetime(2026, 8, 9, 0, 0, tzinfo=UTC),
        source_name="deterministic-test",
        source_lineage={"snapshot": "fixed"},
    )
    root = _manifest(tmp_path, generation.manifest_sha256)
    family = _manifest(tmp_path, root["families"][0]["manifest_sha256"])
    table = _manifest(tmp_path, family["tables"][0]["manifest_sha256"])
    object_sha256 = table["objects"][0]["sha256"]
    object_path = _object_path(tmp_path, object_sha256)
    if damage == "missing":
        object_path.unlink()
    else:
        object_path.write_bytes(b"corrupt")

    with pytest.raises(GenerationStoreError, match="missing|checksum|byte count"):
        MountedGenerationStore(tmp_path).validate_generation(generation.manifest_sha256)

    if damage == "corrupt":
        with pytest.raises(GenerationStoreError, match="immutable"):
            store.materialize(
                _canonical(),
                prepared_at=datetime(2026, 8, 9, 0, 0, tzinfo=UTC),
                source_name="deterministic-test",
                source_lineage={"snapshot": "fixed"},
            )


def test_partial_or_incompatible_manifest_is_rejected(tmp_path: Path) -> None:
    store = MountedGenerationStore(tmp_path)
    generation = store.materialize(
        _canonical(),
        prepared_at=datetime(2026, 8, 9, 0, 0, tzinfo=UTC),
        source_name="deterministic-test",
        source_lineage={"snapshot": "fixed"},
    )
    _manifest_path(tmp_path, generation.manifest_sha256).write_bytes(b'{"format":')
    with pytest.raises(GenerationStoreError, match="checksum"):
        store.validate_generation(generation.manifest_sha256)

    incompatible = canonical_json_bytes(
        {"format": "thesistrace-canonical-generation", "version": 2}
    )
    incompatible_sha256 = hashlib.sha256(incompatible).hexdigest()
    incompatible_path = _manifest_path(tmp_path, incompatible_sha256)
    incompatible_path.parent.mkdir(parents=True, exist_ok=True)
    incompatible_path.write_bytes(incompatible)
    with pytest.raises(GenerationStoreError, match="incompatible"):
        store.validate_generation(incompatible_sha256)


def test_inconsistent_adjusted_price_derivation_is_rejected(tmp_path: Path) -> None:
    canonical = _canonical()
    canonical["prices"][0]["close_adj"] = "999.00000000"

    with pytest.raises(GenerationStoreError, match="derivation"):
        MountedGenerationStore(tmp_path).materialize(
            canonical,
            prepared_at=datetime(2026, 8, 9, 0, 0, tzinfo=UTC),
            source_name="deterministic-test",
            source_lineage={"snapshot": "fixed"},
        )


def test_base_pool_cannot_include_an_instrument_after_terminal_delisting(
    tmp_path: Path,
) -> None:
    canonical = _canonical()
    canonical["instruments"][0]["listed_to"] = canonical["research_calendar"][1]

    with pytest.raises(GenerationStoreError, match="Base Pool membership is invalid"):
        MountedGenerationStore(tmp_path).materialize(
            canonical,
            prepared_at=datetime(2026, 8, 9, 0, 0, tzinfo=UTC),
            source_name="deterministic-test",
            source_lineage={"snapshot": "fixed"},
        )


def test_oversized_or_symlinked_addressed_files_are_rejected_before_parsing(
    tmp_path: Path,
) -> None:
    oversized_sha256 = "0" * 64
    oversized = _manifest_path(tmp_path, oversized_sha256)
    oversized.parent.mkdir(parents=True)
    with oversized.open("wb") as stream:
        stream.truncate(GENERATION_MANIFEST_MAX_BYTES + 1)
    with pytest.raises(GenerationStoreError, match="byte bound"):
        MountedGenerationStore(tmp_path).validate_generation(oversized_sha256)

    store = MountedGenerationStore(tmp_path)
    generation = store.materialize(
        _canonical(),
        prepared_at=datetime(2026, 8, 9, 0, 0, tzinfo=UTC),
        source_name="deterministic-test",
        source_lineage={"snapshot": "fixed"},
    )
    root = _manifest(tmp_path, generation.manifest_sha256)
    family = _manifest(tmp_path, root["families"][0]["manifest_sha256"])
    table = _manifest(tmp_path, family["tables"][0]["manifest_sha256"])
    object_path = _object_path(tmp_path, table["objects"][0]["sha256"])
    external = tmp_path / "external.parquet"
    external.write_bytes(object_path.read_bytes())
    object_path.unlink()
    object_path.symlink_to(external)
    with pytest.raises(GenerationStoreError, match="unsafe"):
        store.validate_generation(generation.manifest_sha256)


def test_parent_directory_symlink_cannot_escape_the_mount(tmp_path: Path) -> None:
    external = tmp_path.parent / f"{tmp_path.name}-external"
    external.mkdir()
    (tmp_path / "objects").symlink_to(external, target_is_directory=True)

    with pytest.raises(GenerationStoreError, match="unsafe"):
        MountedGenerationStore(tmp_path).materialize(
            _canonical(),
            prepared_at=datetime(2026, 8, 9, 0, 0, tzinfo=UTC),
            source_name="deterministic-test",
            source_lineage={"snapshot": "fixed"},
        )

    assert not tuple(external.iterdir())


def test_fifo_object_is_rejected_without_blocking(tmp_path: Path) -> None:
    store = MountedGenerationStore(tmp_path)
    generation = store.materialize(
        _canonical(),
        prepared_at=datetime(2026, 8, 9, 0, 0, tzinfo=UTC),
        source_name="deterministic-test",
        source_lineage={"snapshot": "fixed"},
    )
    root = _manifest(tmp_path, generation.manifest_sha256)
    family = _manifest(tmp_path, root["families"][0]["manifest_sha256"])
    table = _manifest(tmp_path, family["tables"][0]["manifest_sha256"])
    object_path = _object_path(tmp_path, table["objects"][0]["sha256"])
    object_path.unlink()
    os.mkfifo(object_path)

    with pytest.raises(GenerationStoreError, match="regular file"):
        store.validate_generation(generation.manifest_sha256)


def test_concurrent_materializers_publish_one_identical_generation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    barrier = threading.Barrier(8)
    lock = threading.Lock()
    competing_threads: set[int] = set()
    real_link = os.link

    def racing_link(*args: object, **kwargs: object) -> None:
        identity = threading.get_ident()
        with lock:
            first_install = identity not in competing_threads
            competing_threads.add(identity)
        if first_install:
            barrier.wait(timeout=10)
        real_link(*args, **kwargs)

    monkeypatch.setattr(os, "link", racing_link)

    def materialize() -> tuple[str, str]:
        generation = MountedGenerationStore(tmp_path).materialize(
            _canonical(),
            prepared_at=datetime(2026, 8, 9, 0, 0, tzinfo=UTC),
            source_name="deterministic-test",
            source_lineage={"snapshot": "fixed"},
        )
        return generation.manifest_sha256, generation.data_identity

    with ThreadPoolExecutor(max_workers=8) as executor:
        outcomes = tuple(executor.map(lambda _: materialize(), range(16)))

    assert len(set(outcomes)) == 1
    assert len(competing_threads) == 8
    manifest_sha256, _ = outcomes[0]
    assert _open_all(MountedGenerationStore(tmp_path), manifest_sha256) == _canonical()


def test_directory_sync_failure_never_exposes_a_complete_generation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from thesistrace.data import generation_files

    linked = False
    real_link = os.link
    real_sync = generation_files._fsync_directory

    def tracked_link(*args: object, **kwargs: object) -> None:
        nonlocal linked
        real_link(*args, **kwargs)
        linked = True

    def failing_sync(descriptor: int) -> None:
        if linked:
            raise OSError("injected directory fsync failure")
        real_sync(descriptor)

    monkeypatch.setattr(os, "link", tracked_link)
    monkeypatch.setattr(generation_files, "_fsync_directory", failing_sync)
    with pytest.raises(GenerationStoreError, match="filesystem write failed"):
        MountedGenerationStore(tmp_path).materialize(
            _canonical(),
            prepared_at=datetime(2026, 8, 9, 0, 0, tzinfo=UTC),
            source_name="deterministic-test",
            source_lineage={"snapshot": "fixed"},
        )

    assert not tuple((tmp_path / "manifests").rglob("*.json"))


def test_link_failure_is_wrapped_and_never_exposes_a_complete_generation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def failing_link(*args: object, **kwargs: object) -> None:
        raise OSError("injected link failure")

    monkeypatch.setattr(os, "link", failing_link)
    with pytest.raises(GenerationStoreError, match="filesystem write failed"):
        MountedGenerationStore(tmp_path).materialize(
            _canonical(),
            prepared_at=datetime(2026, 8, 9, 0, 0, tzinfo=UTC),
            source_name="deterministic-test",
            source_lineage={"snapshot": "fixed"},
        )

    assert not tuple((tmp_path / "manifests").rglob("*.json"))


def test_link_race_loser_syncs_the_winner_directory_entry(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from thesistrace.data import generation_files

    content = b"identical addressed content"
    sha256 = hashlib.sha256(content).hexdigest()
    target = tmp_path / "objects" / "sha256" / sha256[:2] / f"{sha256}.bin"
    barrier = threading.Barrier(2)
    winner_ready = threading.Event()
    winner_id: int | None = None
    winner_failed = False
    real_link = os.link
    real_sync = generation_files._fsync_directory

    def racing_link(*args: object, **kwargs: object) -> None:
        nonlocal winner_id
        barrier.wait(timeout=10)
        try:
            real_link(*args, **kwargs)
        except FileExistsError:
            assert winner_ready.wait(timeout=10)
            raise
        winner_id = threading.get_ident()
        winner_ready.set()

    def winner_sync_fails_once(descriptor: int) -> None:
        nonlocal winner_failed
        if threading.get_ident() == winner_id and not winner_failed:
            winner_failed = True
            raise OSError("injected winner directory fsync failure")
        real_sync(descriptor)

    monkeypatch.setattr(os, "link", racing_link)
    monkeypatch.setattr(generation_files, "_fsync_directory", winner_sync_fails_once)

    def attempt() -> str:
        try:
            AddressedFileStore(tmp_path).store(target, sha256, content)
        except AddressedFileError:
            return "failed"
        return "succeeded"

    with ThreadPoolExecutor(max_workers=2) as executor:
        outcomes = tuple(executor.map(lambda _: attempt(), range(2)))

    assert sorted(outcomes) == ["failed", "succeeded"]
    assert winner_failed
    assert (
        AddressedFileStore(tmp_path).read(
            target,
            sha256,
            expected_byte_count=len(content),
            max_byte_count=len(content),
        )
        == content
    )


def test_addressed_file_deletion_is_idempotent_and_cannot_follow_a_symlink(
    tmp_path: Path,
) -> None:
    content = b"retired immutable object"
    sha256 = hashlib.sha256(content).hexdigest()
    target = tmp_path / "objects" / "sha256" / sha256[:2] / f"{sha256}.parquet"
    files = AddressedFileStore(tmp_path)
    files.store(target, sha256, content)

    assert files.delete(target) is True
    assert files.delete(target) is False

    external = tmp_path.parent / f"{tmp_path.name}-external"
    external.write_bytes(b"must remain")
    target.symlink_to(external)
    with pytest.raises(AddressedFileError, match="unsafe"):
        files.delete(target)
    assert external.read_bytes() == b"must remain"


def _open_all(store: MountedGenerationStore, manifest_sha256: str) -> dict[str, object]:
    return store.open_refresh_base(
        manifest_sha256,
        overlap_session_count=100_000,
        universe_lookback_session_count=99_999,
    ).canonical


def _canonical(
    session_count: int = GENERATION_SESSION_PARTITION_COUNT + 1,
    *, sessions: list[str] | None = None,
) -> dict[str, object]:
    if sessions is None:
        sessions = _research_sessions(session_count)
    instruments = (
        {
            "instrument_id": "equity:A.SH",
            "ts_code": "A.SH",
            "asset_type": "ordinary_a_share",
            "exchange": "SSE",
            "board": "main",
            "listed_from": sessions[0],
            "listed_to": "",
        },
        {
            "instrument_id": "equity:B.SZ",
            "ts_code": "B.SZ",
            "asset_type": "ordinary_a_share",
            "exchange": "SZSE",
            "board": "main",
            "listed_from": sessions[0],
            "listed_to": "",
        },
    )
    prices: list[dict[str, str]] = []
    states: list[dict[str, str]] = []
    limits: list[dict[str, str]] = []
    base_pool: list[dict[str, object]] = []
    universes = {name: [] for name in ("top300", "top1000", "top2000", "top3000")}
    for ordinal, session in enumerate(sessions):
        members = ["equity:A.SH", "equity:B.SZ"]
        ranked_members = ["equity:B.SZ", "equity:A.SH"]
        base_pool.append({"session": session, "instrument_ids": members})
        for universe_rows in universes.values():
            universe_rows.append(
                {
                    "session": session,
                    "instrument_ids": ranked_members,
                    "status": "available",
                }
            )
        for instrument_index, instrument_id in enumerate(members):
            raw = 10 + ordinal + instrument_index
            states.append({"session": session, "instrument_id": instrument_id, "state": "normal"})
            prices.append(
                {
                    "session": session,
                    "instrument_id": instrument_id,
                    "open_raw": f"{raw}.0000",
                    "high_raw": f"{raw + 1}.0000",
                    "low_raw": f"{raw - 1}.0000",
                    "close_raw": f"{raw}.5000",
                    "pre_close_raw": f"{raw}.0000",
                    "change_raw": "0.5000",
                    "pct_change_raw": "5.000000",
                    "volume_shares": "10000",
                    "turnover_cny": f"{raw * 10000}.00",
                    "adjustment_factor": "1.000000",
                    "open_adj": f"{raw}.00000000",
                    "high_adj": f"{raw + 1}.00000000",
                    "low_adj": f"{raw - 1}.00000000",
                    "close_adj": f"{raw}.50000000",
                    "trading_state": "normal",
                }
            )
            limits.append(
                {
                    "session": session,
                    "instrument_id": instrument_id,
                    "upper": f"{raw + 1}.0000",
                    "lower": f"{raw - 1}.0000",
                }
            )
    return {
        "schema_version": "canonical-eod",
        "research_calendar": sessions,
        "instruments": list(instruments),
        "prices": prices,
        "trading_states": states,
        "price_limits": limits,
        "base_pool": base_pool,
        "liquidity_universes": universes,
        "industry_membership": [
            {
                "instrument_id": instrument["instrument_id"],
                "active_from": sessions[0],
                "active_to": "",
                "sw2021_l1": "801780",
                "sw2021_l2": "801783",
                "sw2021_l3": "851911",
            }
            for instrument in instruments
        ],
        "field_catalog": [
            {
                "name": "amount",
                "field_id": "market.turnover.cny",
                "definition": "turnover amount",
                "unit": "CNY",
                "time_semantics": "post-close",
                "alpha_authorable": True,
                "release_available_from": sessions[-1],
                "coverage": "canonical EOD price rows",
            },
            {
                "name": "close",
                "field_id": "price.close.adjusted",
                "definition": "adjusted close",
                "unit": "CNY/share",
                "time_semantics": "post-close",
                "alpha_authorable": True,
                "release_available_from": sessions[-1],
                "coverage": "canonical EOD price rows",
            },
        ],
    }


def _research_sessions(count: int) -> list[str]:
    current = date(2024, 1, 2)
    sessions: list[str] = []
    while len(sessions) < count:
        if current.weekday() < 5:
            sessions.append(current.isoformat())
        current += timedelta(days=1)
    return sessions


def _manifest(root: Path, sha256: str) -> dict[str, object]:
    return json.loads(_manifest_path(root, sha256).read_bytes())


def _table_object_sha256s(
    root: Path,
    generation: dict[str, object],
    table_name: str,
) -> list[str]:
    table_reference = next(
        reference for reference in generation["tables"] if reference["name"] == table_name
    )
    table_manifest = _manifest(root, table_reference["manifest_sha256"])
    return [str(reference["sha256"]) for reference in table_manifest["objects"]]


def _family_table_object_sha256s(
    root: Path,
    generation: dict[str, object],
    family_id: str,
    table_name: str,
) -> list[str]:
    family_reference = next(
        reference for reference in generation["families"] if reference["family_id"] == family_id
    )
    family_manifest = _manifest(root, family_reference["manifest_sha256"])
    return _table_object_sha256s(root, family_manifest, table_name)


def _manifest_path(root: Path, sha256: str) -> Path:
    return root / "manifests" / "sha256" / sha256[:2] / f"{sha256}.json"


def _object_path(root: Path, sha256: str) -> Path:
    return root / "objects" / "sha256" / sha256[:2] / f"{sha256}.parquet"


def _write_manifest(root: Path, value: dict[str, object]) -> tuple[str, bytes]:
    content = canonical_json_bytes(value)
    sha256 = hashlib.sha256(content).hexdigest()
    path = _manifest_path(root, sha256)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)
    return sha256, content


def _replace_family_manifest(
    storage_root: Path,
    candidate_root: dict[str, object],
    family_index: int,
    family_manifest: dict[str, object],
) -> None:
    sha256, content = _write_manifest(storage_root, family_manifest)
    reference = candidate_root["families"][family_index]
    reference["manifest_sha256"] = sha256
    reference["manifest_byte_count"] = len(content)


def _write_candidate_root(storage_root: Path, root: dict[str, object]) -> str:
    identity = {
        "schema_contract": root["schema_contract"],
        "data_through_session": root["data_through_session"],
        "research_sessions": root["research_sessions"],
        "field_availability": root["field_availability"],
        "families": root["families"],
        "financial_research_readiness": root["financial_research_readiness"],
    }
    root["data_identity"] = hashlib.sha256(canonical_json_bytes(identity)).hexdigest()
    sha256, _ = _write_manifest(storage_root, root)
    return sha256


@pytest.mark.parametrize(
    "reader", ["read_market_slice", "read_composite_slice", "read_columnar_slice"]
)
def test_industry_condition_loads_historical_members_without_neutralization(tmp_path: Path, reader):
    canonical = _canonical()
    for member in canonical["industry_membership"]:
        member["sw2021_l1"] = "801010"
    store = MountedGenerationStore(tmp_path)
    generation = store.materialize(
        canonical,
        prepared_at=datetime(2026, 8, 9, 0, 0, tzinfo=UTC),
        source_name="deterministic-test",
        source_lineage={"snapshot": "fixed"},
    )
    sessions = canonical["research_calendar"][-2:]
    kwargs = {"fact_instrument_ids": frozenset()} if reader == "read_columnar_slice" else {}
    result = getattr(store, reader)(
        generation.manifest_sha256,
        sessions=sessions,
        universe_name="top300",
        neutralization="none",
        require_industry=True,
        field_bindings={"price.close.adjusted": "close"},
        **kwargs,
    )
    data = result if reader == "read_columnar_slice" else result.research_data
    assert data.industries
    for session in sessions:
        assert data.industries[(session, "equity:A.SH")] == "801010"


def test_common_return_keeps_zero_turnover_members_across_readers_and_slices(tmp_path: Path):
    from thesistrace.alpha_language import alpha_language
    from thesistrace.research_kernel.alpha import (
        evaluate_alpha_matrix,
        evaluate_columnar_alpha_matrix,
    )
    from thesistrace.research_series import slice_research_sessions

    canonical = _canonical(3)
    sessions = canonical["research_calendar"]
    for row in canonical["prices"]:
        if row["instrument_id"] == "equity:B.SZ":
            row["turnover_cny"] = "0"
    store = MountedGenerationStore(tmp_path)
    generation = store.materialize(
        canonical,
        prepared_at=datetime(2026, 8, 9, 0, 0, tzinfo=UTC),
        source_name="deterministic-test",
        source_lineage={"snapshot": "fixed"},
    )
    arguments = dict(
        sessions=sessions,
        universe_name="top300",
        neutralization="none",
        field_bindings={"price.close.adjusted": "close"},
    )
    aligned = store.read_market_slice(generation.manifest_sha256, **arguments).research_data
    columnar = store.read_columnar_slice(
        generation.manifest_sha256,
        **arguments,
        fact_instrument_ids=frozenset(),
    )
    compiled = alpha_language.compile("close * universe_return()")
    for data, evaluator in (
        (aligned, evaluate_alpha_matrix),
        (columnar, evaluate_columnar_alpha_matrix),
    ):
        sliced = slice_research_sessions(data, sessions[:2])
        assert sliced.universe_members[sessions[1]] == ("equity:A.SH",)
        assert set(sliced.historical_universe_members[sessions[1]]) == {
            "equity:A.SH",
            "equity:B.SZ",
        }
        kwargs = {"cancellation_check": lambda: None} if data is columnar else {}
        result = evaluator(sliced, compiled_alpha=compiled, neutralization="none", **kwargs)
        assert result["sessions"][1]["values"] == [
            {"instrument_id": "equity:A.SH", "value": pytest.approx(22 / 21)}
        ]
        assert result["sessions"][1]["common_inputs"] == [
            {
                "identifier": "universe_return",
                "industry_code": None,
                "value": pytest.approx(44 / 483),
                "member_count": 2,
                "valid_count": 2,
                "exclusions": {},
            }
        ]
        assert result["sessions"][0]["common_inputs"][0]["exclusions"] == {
            "insufficient_history": 2,
        }


@pytest.mark.parametrize("invalid", (None, "missing_partition", "unknown_identity", "duplicate"))
def test_daily_basic_history_composes_bounded_partitions_and_preserves_source(
    tmp_path: Path, invalid: str | None,
) -> None:
    from thesistrace.adapters.tushare_daily_basic import (
        DAILY_BASIC_SOURCE_FIELDS,
        TushareDailyBasicSource,
        normalize_daily_basic,
    )
    from thesistrace.data.daily_basic_evidence import (
        MARKET_SOURCE_RECEIPT_DIRECTORY,
        DailyBasicCheckpoint,
    )
    from thesistrace.data.fields import DAILY_BASIC_FIELDS
    from thesistrace.data.source import RawSourceResponse

    canonical = _canonical()
    store = MountedGenerationStore(tmp_path)
    prepared_at = datetime(2026, 9, 13, tzinfo=UTC)
    # The production source retained raw close before it was DSL-authorable.
    from thesistrace.data.canonical_mapping import field_catalog

    canonical["field_catalog"] = field_catalog(canonical["research_calendar"][-1])
    next(row for row in canonical["field_catalog"]
         if row["field_id"] == "price.close.raw")["alpha_authorable"] = False
    original = store.materialize(canonical, prepared_at=prepared_at,
                                 source_name="test", source_lineage={})
    original_files = store.referenced_files(original.manifest_sha256)
    sessions = original.research_sessions

    class Provider:
        def query_raw(self, api_name, *, params, fields):
            row = {name: None for name in DAILY_BASIC_SOURCE_FIELDS}
            row.update(ts_code="A.SH", trade_date=params["trade_date"], close=10, pe=15)
            # A fully collected day may legitimately have no source rows.
            return RawSourceResponse(tuple(fields), () if params["trade_date"] == (
                sessions[-1].replace("-", "")
            ) else (tuple(row[name] for name in fields),))

    checkpoint = DailyBasicCheckpoint(
        tmp_path / MARKET_SOURCE_RECEIPT_DIRECTORY, collection_key="historical-daily",
    )
    rows = []
    for session in sessions:
        raw = TushareDailyBasicSource(Provider()).collect_session(
            session=session, instrument_codes=("A.SH", "B.SZ"), checkpoint=checkpoint,
        )
        rows.extend(normalize_daily_basic(raw, instrument_ids={"A.SH": "equity:A.SH"}))
    evidence = [{"collection_key": "historical-daily", **checkpoint.seal(sessions)}]
    if invalid == "unknown_identity":
        rows[0]["instrument_id"] = "equity:UNKNOWN.SH"
    if invalid == "duplicate":
        rows.append(dict(rows[0]))

    def partitions():
        for start in range(0, len(sessions), GENERATION_SESSION_PARTITION_COUNT):
            if invalid == "missing_partition" and start:
                return
            block = sessions[start:start + GENERATION_SESSION_PARTITION_COUNT]
            yield CanonicalSessionPartition(sessions=block, canonical={
                "daily_basic": [row for row in rows if row["session"] in block],
                "daily_basic_sessions": [{"session": day} for day in block],
            })

    if invalid is not None:
        with pytest.raises(GenerationStoreError):
            store.materialize_daily_basic_history(
                original.manifest_sha256, partitions(), source_evidence=evidence,
                prepared_at=prepared_at,
            )
        assert store.validate_generation(original.manifest_sha256) == original
        return
    expanded = store.materialize_daily_basic_history(
        original.manifest_sha256, partitions(), source_evidence=evidence,
        prepared_at=prepared_at,
    )
    reopened = MountedGenerationStore(tmp_path)
    assert reopened.validate_generation(expanded.manifest_sha256) == expanded
    assert store.inspect_root(original.manifest_sha256) == original
    assert store.referenced_files(original.manifest_sha256) == original_files
    before = {family.family_id: family for family in original.families}
    after = {family.family_id: family for family in expanded.families}
    assert all(after[name] == family for name, family in before.items()
               if name != "data.field_catalog")
    assert set(expanded.field_availability) - set(original.field_availability) == {
        field.field_id for field in DAILY_BASIC_FIELDS
    }
    pe = next(field.field_id for field in DAILY_BASIC_FIELDS if field.alpha.identifier == "pe")
    result = reopened.read_composite_slice(
        expanded.manifest_sha256, sessions=list(sessions[-2:]), universe_name="top300",
        neutralization="none", field_bindings={pe: "pe"},
    )
    assert result.research_data.fields[pe] == {(sessions[-2], "equity:A.SH"): Decimal(15)}
    assert reopened.daily_basic_source_evidence(expanded.manifest_sha256) == tuple(evidence)
    refreshed_catalog = reopened.open_refresh_base(expanded.manifest_sha256).canonical[
        "field_catalog"
    ]
    assert next(row for row in refreshed_catalog if row["field_id"] == "price.close.raw")[
        "alpha_authorable"
    ] is True


def test_daily_basic_family_reads_exact_dates_and_preserves_old_root(tmp_path: Path) -> None:
    from thesistrace.data.canonical_mapping import daily_basic_field_catalog
    from thesistrace.data.fields import DAILY_BASIC_FIELDS

    canonical = _canonical()
    store = MountedGenerationStore(tmp_path)
    prepared_at = datetime(2026, 9, 12, tzinfo=UTC)
    original = store.materialize(canonical, prepared_at=prepared_at,
                                 source_name='test', source_lineage={})
    sessions = canonical['research_calendar'][-3:]
    canonical['daily_basic_sessions'] = [{'session': s} for s in sessions]
    canonical['daily_basic'] = [{
        'session': sessions[0], 'instrument_id': 'equity:A.SH', 'source_close': '10',
        **{field.source_column: '15' if field.alpha.identifier == 'pe' else None
           for field in DAILY_BASIC_FIELDS},
    }]
    canonical['field_catalog'] = field_catalog(sessions[-1])
    canonical['field_catalog'].extend(daily_basic_field_catalog(sessions[-1]))
    expanded = store.materialize(canonical, prepared_at=prepared_at,
                                 source_name='test', source_lineage={})
    pe = next(field for field in DAILY_BASIC_FIELDS if field.alpha.identifier == 'pe')
    assert pe.field_id not in store.inspect_root(original.manifest_sha256).field_availability
    assert pe.field_id in expanded.field_availability
    family = next(f for f in expanded.families if f.family_id == 'equity.daily_basic')
    assert family.dataset_coverage == {
        'kind': 'research-session-range', 'start': sessions[0], 'end': sessions[-1],
        'session_count': 3,
    }
    reopened = MountedGenerationStore(tmp_path)
    assert reopened.validate_generation(expanded.manifest_sha256) == expanded
    result = reopened.read_composite_slice(
        expanded.manifest_sha256, sessions=sessions, universe_name='top300',
        neutralization='none', field_bindings={pe.field_id: 'pe', 'price.close.raw': 'close_raw'},
    )
    expected_raw = next(row['close_raw'] for row in canonical['prices']
                        if row['session'] == sessions[0] and row['instrument_id'] == 'equity:A.SH')
    assert result.research_data.fields['price.close.raw'][(sessions[0], 'equity:A.SH')] == (
        Decimal(expected_raw)
    )
    # daily_basic.source_close is not a price substitute.
    assert Decimal(expected_raw) != Decimal('10')
    assert result.research_data.fields[pe.field_id] == {
        (sessions[0], 'equity:A.SH'): Decimal('15'),
    }
    columnar = reopened.read_columnar_slice(
        expanded.manifest_sha256, sessions=sessions, universe_name='top300',
        neutralization='none', field_bindings={pe.field_id: 'pe'}, fact_instrument_ids=frozenset(),
    )
    matrix = columnar.numeric_field_matrices((pe.field_id,), ('equity:A.SH',))[pe.field_id]
    import math
    assert matrix[0, 0] == 15
    assert math.isnan(matrix[0, 1]) and math.isnan(matrix[0, 2])


    static_names = {"schema_version", "research_calendar", "instruments", "field_catalog",
                    "industry_membership", "daily_basic_sessions"}
    full_calendar = canonical["research_calendar"]

    def partitions() -> Iterator[CanonicalSessionPartition]:
        for start in range(0, len(full_calendar), GENERATION_SESSION_PARTITION_COUNT):
            block = full_calendar[start:start + GENERATION_SESSION_PARTITION_COUNT]
            selected = set(block)
            yield CanonicalSessionPartition(sessions=tuple(block), canonical={
                **{name: [row for row in canonical[name] if row["session"] in selected]
                   for name in ("prices", "trading_states", "price_limits", "base_pool",
                                "daily_basic", "daily_basic_sessions")},
                "liquidity_universes": {
                    name: [row for row in rows if row["session"] in selected]
                    for name, rows in canonical["liquidity_universes"].items()
                },
            })

    streamed = reopened.materialize_bootstrap_stream(CanonicalBootstrapStream(
        source_name="test", source_lineage={},
        static={name: canonical[name] for name in static_names},
        covered_session_range=(full_calendar[0], full_calendar[-1]), partitions=partitions,
    ), prepared_at=prepared_at)
    assert streamed == expanded
    assert reopened.validate_generation(streamed.manifest_sha256) == expanded

    first_refresh = reopened.materialize_refresh(
        predecessor_manifest_sha256=original.manifest_sha256,
        replacement_canonical=canonical, replace_from_session=sessions[0],
        prepared_at=prepared_at, source_name='test', source_lineage={},
    )
    assert first_refresh == expanded

    price_only = copy.deepcopy(canonical)
    del price_only['daily_basic']
    del price_only['daily_basic_sessions']
    price_only['field_catalog'] = field_catalog(full_calendar[-1])
    refreshed = reopened.materialize_refresh(
        predecessor_manifest_sha256=expanded.manifest_sha256,
        replacement_canonical=price_only, replace_from_session=sessions[-2],
        prepared_at=prepared_at, source_name='test', source_lineage={},
    )
    assert next(f for f in refreshed.families if f.family_id == 'equity.daily_basic') == family
    assert pe.field_id in refreshed.field_availability
    assert reopened.validate_generation(refreshed.manifest_sha256) == refreshed

    updated = copy.deepcopy(canonical)
    updated['daily_basic'][0]['pe'] = None
    updated['daily_basic'].append({
        **updated['daily_basic'][0], 'session': sessions[-1], 'pe': '22',
    })
    advanced = reopened.materialize_refresh(
        predecessor_manifest_sha256=expanded.manifest_sha256,
        replacement_canonical=updated, replace_from_session=sessions[0],
        prepared_at=prepared_at, source_name='test', source_lineage={},
    )
    assert reopened.validate_generation(advanced.manifest_sha256) == advanced
    values = reopened.read_composite_slice(
        advanced.manifest_sha256, sessions=sessions, universe_name='top300',
        neutralization='none', field_bindings={pe.field_id: 'pe'},
    ).research_data.fields[pe.field_id]
    assert values == {(sessions[0], 'equity:A.SH'): None,
                      (sessions[-1], 'equity:A.SH'): Decimal('22')}
    assert reopened.read_composite_slice(
        expanded.manifest_sha256, sessions=sessions, universe_name='top300',
        neutralization='none', field_bindings={pe.field_id: 'pe'},
    ).research_data.fields[pe.field_id][(sessions[0], 'equity:A.SH')] == Decimal('15')


def test_daily_basic_declared_coverage_cannot_skip_uncollected_session(tmp_path: Path) -> None:
    from thesistrace.data.canonical_mapping import daily_basic_field_catalog

    canonical = _canonical()
    sessions = canonical['research_calendar'][-3:]
    canonical['daily_basic_sessions'] = [{'session': sessions[0]}, {'session': sessions[-1]}]
    canonical['daily_basic'] = []
    canonical['field_catalog'].extend(daily_basic_field_catalog(sessions[-1]))
    with pytest.raises(GenerationStoreError, match='[Cc]overage|[Ss]ession'):
        MountedGenerationStore(tmp_path).materialize(
            canonical, prepared_at=datetime(2026, 9, 12, tzinfo=UTC),
            source_name='test', source_lineage={},
        )


def test_price_refresh_crosses_partition_boundary_with_retained_daily_family(
    tmp_path: Path,
) -> None:
    from thesistrace.data.canonical_mapping import daily_basic_field_catalog
    from thesistrace.data.fields import DAILY_BASIC_FIELDS

    canonical = _canonical(session_count=64)
    calendar = canonical["research_calendar"]
    canonical["daily_basic_sessions"] = [{"session": session} for session in calendar]
    canonical["daily_basic"] = [{
        **dict.fromkeys(field.source_column for field in DAILY_BASIC_FIELDS),
        "session": calendar[-1], "instrument_id": "equity:A.SH",
        "source_close": "999", "pe": "15",
    }]
    canonical["field_catalog"].extend(daily_basic_field_catalog(calendar[-1]))
    store = MountedGenerationStore(tmp_path)
    prepared_at = datetime(2026, 9, 13, tzinfo=UTC)
    original = store.materialize(
        canonical, prepared_at=prepared_at, source_name="test", source_lineage={},
    )
    store.validate_generation(original.manifest_sha256)
    daily = next(f for f in original.families if f.family_id == "equity.daily_basic")
    advanced = _canonical(session_count=65)
    refreshed = store.materialize_refresh(
        predecessor_manifest_sha256=original.manifest_sha256,
        replacement_canonical=advanced, replace_from_session=calendar[-1],
        prepared_at=prepared_at, source_name="test", source_lineage={},
    )
    assert next(f for f in refreshed.families if f.family_id == "equity.daily_basic") == daily
    reopened = MountedGenerationStore(tmp_path)
    assert reopened.validate_generation(refreshed.manifest_sha256) == refreshed
    assert reopened.validate_refresh_candidate(
        refreshed.manifest_sha256, predecessor_manifest_sha256=original.manifest_sha256,
    ) == refreshed
    sessions = advanced["research_calendar"][-2:]
    pe_id = "market.valuation.pe"
    result = reopened.read_columnar_slice(
        refreshed.manifest_sha256, sessions=sessions, universe_name="top300",
        neutralization="none", field_bindings={pe_id: "pe"}, fact_instrument_ids=frozenset(),
    ).numeric_field_matrices((pe_id,), ("equity:A.SH",))[pe_id]
    import math
    assert result[0, 0] == 15
    assert math.isnan(result[0, 1])
    assert reopened.validate_generation(original.manifest_sha256) == original


def test_daily_basic_refresh_base_preserves_normalized_source_values(tmp_path: Path) -> None:
    from thesistrace.adapters.tushare_daily_basic import (
        DAILY_BASIC_SOURCE_FIELDS,
        normalize_daily_basic,
    )
    from thesistrace.data.canonical_mapping import daily_basic_field_catalog
    from thesistrace.data.source import RawSourceResponse

    canonical = _canonical()
    session = canonical["research_calendar"][-1]
    values = dict.fromkeys(DAILY_BASIC_SOURCE_FIELDS)
    values.update(ts_code="A.SH", trade_date=session.replace("-", ""),
                  close="10", pe="15", turnover_rate="1.25", total_mv="0")
    raw = RawSourceResponse(
        DAILY_BASIC_SOURCE_FIELDS,
        (tuple(values[field] for field in DAILY_BASIC_SOURCE_FIELDS),),
    )
    source_rows = list(normalize_daily_basic(raw, instrument_ids={"A.SH": "equity:A.SH"}))
    canonical["daily_basic"] = source_rows
    canonical["daily_basic_sessions"] = [{"session": session}]
    canonical["field_catalog"].extend(daily_basic_field_catalog(session))
    store = MountedGenerationStore(tmp_path)
    generation = store.materialize(
        canonical, prepared_at=datetime(2026, 9, 13, tzinfo=UTC),
        source_name="test", source_lineage={},
    )

    reopened = MountedGenerationStore(tmp_path).open_refresh_base(generation.manifest_sha256)
    assert reopened.canonical["daily_basic"] == source_rows


def test_python_common_loader_uses_preceding_prices_and_its_original_universe(tmp_path):
    canonical = _canonical(3)
    store = MountedGenerationStore(tmp_path)
    generation = store.materialize(
        canonical, prepared_at=datetime(2026, 8, 9, tzinfo=UTC),
        source_name="deterministic-test", source_lineage={"snapshot": "fixed"},
    )
    calendar = canonical["research_calendar"]
    data = store.read_columnar_slice(
        generation.manifest_sha256, sessions=calendar[1:], universe_name="top300",
        neutralization=None, field_bindings={"price.close.adjusted": "close"},
        fact_instrument_ids=frozenset(),
    )
    reference = {
        "kind": "common", "identifier": "universe_advancing_fraction", "industry_code": None,
    }
    loaded, cells = data.strategy_common_loader(calendar[-1], 2, False, 6)
    from thesistrace.research_kernel.program_common import common_window
    history, _ = common_window(
        loaded, session=calendar[-1], days=2, reference=reference, max_cells=6
    )
    assert history.sessions == tuple(calendar[1:])
    assert history.array.tolist() == [[1.0, 1.0]]
    assert cells == 6
    with pytest.raises(ValueError, match="budget"):
        data.strategy_common_loader(calendar[-1], 2, False, 5)
