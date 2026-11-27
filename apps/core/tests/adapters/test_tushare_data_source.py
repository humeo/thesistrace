import copy
import json
from collections.abc import Mapping
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import httpx
import pytest

from thesistrace.adapters.tushare_daily_basic import DAILY_BASIC_SOURCE_FIELDS
from thesistrace.adapters.tushare_data import TushareDataSource, _materialize_increment
from thesistrace.adapters.tushare_provider import (
    TushareAdapter,
    TushareBootstrapArchive,
    TushareSourceError,
    merge_incremental_industries,
    normalize_industries,
    normalize_tushare_increment,
    normalize_tushare_snapshot,
)
from thesistrace.data import BootstrapCollectionPlan, CollectionPlan, DataSourceError
from thesistrace.data.source import (
    CanonicalBootstrapStream,
    RawSourceResponse,
    refresh_collection_plan,
)
from thesistrace.data.validation import validate_release_batch
from thesistrace.fixture import build_fixture


class RecordingTransport:
    def __init__(self, denied_api: str | None = None, denied_code: int = 2002) -> None:
        self.denied_api = denied_api
        self.denied_code = denied_code
        self.payloads: list[dict[str, object]] = []

    def post(self, payload: Mapping[str, object]) -> dict[str, object]:
        copied = dict(payload)
        self.payloads.append(copied)
        if payload["api_name"] == self.denied_api:
            return {"code": self.denied_code, "msg": "permission denied", "data": None}
        fields = str(payload["fields"]).split(",")
        return {
            "code": 0,
            "msg": "",
            "data": {
                "fields": fields,
                "items": [[field for field in fields]],
            },
        }


def normalizer_snapshot(session_keys: list[str]) -> dict[str, list[dict[str, object]]]:
    daily = [
        {
            "ts_code": "600000.SH",
            "trade_date": session,
            "open": "10",
            "high": "11",
            "low": "9",
            "close": "10.5",
            "pre_close": "10",
            "change": "0.5",
            "pct_chg": "5",
            "vol": "100",
            "amount": "1000",
        }
        for session in session_keys
    ]
    return {
        "calendar_sse": [
            {"exchange": "SSE", "cal_date": session, "is_open": "1"} for session in session_keys
        ],
        "calendar_szse": [
            {"exchange": "SZSE", "cal_date": session, "is_open": "1"} for session in session_keys
        ],
        "stock_basic": [
            {
                "ts_code": "600000.SH",
                "exchange": "SSE",
                "market": "主板",
                "list_date": "20220101",
                "delist_date": "",
            }
        ],
        "daily": daily,
        "adjustments": [
            {
                "ts_code": "600000.SH",
                "trade_date": session,
                "adj_factor": "1",
            }
            for session in session_keys
        ],
        "suspensions": [],
        "price_limits": [
            {
                "ts_code": "600000.SH",
                "trade_date": session,
                "up_limit": "11",
                "down_limit": "9",
            }
            for session in session_keys
        ],
        "industry_membership": [
            {
                "ts_code": "600000.SH",
                "in_date": "20220101",
                "out_date": "",
                "l1_code": "801010",
                "l2_code": "801011",
                "l3_code": "850111",
            }
        ],
    }


def normalizer_bootstrap_sessions() -> list[str]:
    return ["20260803", "20260804", "20260805"]


class RecordedProvider:
    def select_market_window(self, *, last_session: str, as_of: date) -> None:
        """This provider has no per-window replay selection."""

    def query_raw(self, api_name, *, params, fields):
        assert api_name == "daily_basic"
        assert tuple(fields) == DAILY_BASIC_SOURCE_FIELDS
        return RawSourceResponse(fields=tuple(fields), items=())

    def __init__(self) -> None:
        self.bootstrap_windows: list[tuple[date, date]] = []
        self.incremental_calls: list[tuple[str, date]] = []

    def collect_bootstrap_snapshot(
        self,
        *,
        start_date: date,
        completed_through_date: date,
    ) -> dict[str, list[dict[str, object]]]:
        self.bootstrap_windows.append((start_date, completed_through_date))
        return {
            "recorded": [],
            "stock_basic": [
                {"ts_code": row["ts_code"]} for row in build_fixture()[1]["instruments"]
            ],
        }

    def collect_incremental_snapshot(
        self,
        *,
        last_session: str,
        as_of: date,
    ) -> dict[str, list[dict[str, object]]]:
        self.incremental_calls.append((last_session, as_of))
        return {
            "recorded": [],
            "stock_basic": [
                {"ts_code": row["ts_code"]} for row in build_fixture()[1]["instruments"]
            ],
        }


def test_tushare_bootstrap_returns_the_canonical_source_batch(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    provider = RecordedProvider()
    _source, canonical = build_fixture()
    monkeypatch.setattr(
        "thesistrace.adapters.tushare_data.normalize_tushare_snapshot",
        lambda _snapshot: (
            {"source": "tushare", "source_contract_version": "tushare-market-v1"},
            canonical,
        ),
    )

    start = date.fromisoformat(str(canonical["research_calendar"][0]))
    end = date.fromisoformat(str(canonical["research_calendar"][-1]))
    batch = TushareDataSource(
        checkpoint_root=tmp_path / "daily-basic", provider=provider
    ).collect_bootstrap(
        BootstrapCollectionPlan(
            as_of=datetime(2026, 8, 3, 18, tzinfo=UTC),
            start_date=start,
            completed_through_date=end,
            collection_key="test-collection",
        )
    )

    assert provider.bootstrap_windows == [(start, end)]
    assert batch.source_name == "tushare"
    assert batch.collection_kind == "bootstrap"
    assert batch.canonical["schema_version"] == "canonical-eod"
    assert batch.covered_session_range == (
        canonical["research_calendar"][0],
        canonical["research_calendar"][-1],
    )


def test_tushare_bootstrap_stream_matches_whole_snapshot_normalization(
    tmp_path: Path,
) -> None:
    sessions = normalizer_bootstrap_sessions()
    snapshot = normalizer_snapshot(sessions)
    lineage, expected = normalize_tushare_snapshot(snapshot)
    market_names = ("daily", "adjustments", "suspensions", "price_limits")
    market_by_session = {
        session: {
            name: [row for row in snapshot[name] if row["trade_date"] == session]
            for name in market_names
        }
        for session in sessions
    }
    archive = TushareBootstrapArchive(
        request_start=date(2026, 8, 3),
        request_end=date(2026, 8, 5),
        foundation={
            name: snapshot[name] for name in ("calendar_sse", "calendar_szse", "stock_basic")
        },
        sessions=tuple(sessions),
        source_lineage=lineage,
        _load_session=market_by_session.__getitem__,
    )

    class ArchiveProvider(RecordedProvider):
        def collect_bootstrap_snapshot(
            self,
            *,
            start_date: date,
            completed_through_date: date,
        ) -> TushareBootstrapArchive:
            self.bootstrap_windows.append((start_date, completed_through_date))
            return archive

    stream = TushareDataSource(
        checkpoint_root=tmp_path / "daily-basic", provider=ArchiveProvider()
    ).collect_bootstrap(
        BootstrapCollectionPlan(
            as_of=datetime(2026, 8, 6, tzinfo=UTC),
            start_date=date(2026, 8, 3),
            completed_through_date=date(2026, 8, 5),
            collection_key="test-collection",
        )
    )

    assert isinstance(stream, CanonicalBootstrapStream)
    actual = dict(stream.static)
    actual.update(
        {
            "prices": [],
            "trading_states": [],
            "price_limits": [],
            "base_pool": [],
            "liquidity_universes": {name: [] for name in expected["liquidity_universes"]},
        }
    )
    for partition in stream.partitions():
        for name in ("prices", "trading_states", "price_limits", "base_pool"):
            actual[name].extend(partition.canonical[name])
        for name, rows in partition.canonical["liquidity_universes"].items():
            actual["liquidity_universes"][name].extend(rows)

    assert actual.pop("daily_basic_sessions") == [
        {"session": session} for session in expected["research_calendar"]
    ]
    added = {row["name"] for row in actual["field_catalog"]} - {
        row["name"] for row in expected["field_catalog"]
    }
    assert len(added) == 15
    actual["field_catalog"] = [row for row in actual["field_catalog"] if row["name"] not in added]
    expected["field_catalog"] = sorted(expected["field_catalog"], key=lambda row: row["field_id"])
    assert actual == expected


def test_tushare_bootstrap_preserves_an_active_instrument_with_missing_market_data(
    tmp_path: Path,
) -> None:
    sessions = normalizer_bootstrap_sessions()
    snapshot = normalizer_snapshot(sessions)
    snapshot["daily"] = [row for row in snapshot["daily"] if row["trade_date"] != sessions[0]]
    snapshot["adjustments"] = [
        row for row in snapshot["adjustments"] if row["trade_date"] != sessions[0]
    ]
    snapshot["price_limits"] = [
        row for row in snapshot["price_limits"] if row["trade_date"] != sessions[0]
    ]

    class MissingMarketDataProvider(RecordedProvider):
        def collect_bootstrap_snapshot(
            self,
            *,
            start_date: date,
            completed_through_date: date,
        ) -> dict[str, list[dict[str, object]]]:
            self.bootstrap_windows.append((start_date, completed_through_date))
            return snapshot

    batch = TushareDataSource(
        checkpoint_root=tmp_path / "daily-basic", provider=MissingMarketDataProvider()
    ).collect_bootstrap(
        BootstrapCollectionPlan(
            as_of=datetime(2026, 8, 6, tzinfo=UTC),
            start_date=date(2026, 8, 3),
            completed_through_date=date(2026, 8, 5),
            collection_key="test-collection",
        )
    )

    assert batch.canonical["trading_states"][0] == {
        "session": "2026-08-03",
        "instrument_id": "equity:600000.SH",
        "state": "data_unavailable",
    }
    assert all(row["session"] != "2026-08-03" for row in batch.canonical["prices"])
    assert all(row["session"] != "2026-08-03" for row in batch.canonical["price_limits"])
    assert batch.canonical["base_pool"][0]["instrument_ids"] == ["equity:600000.SH"]
    validate_release_batch(batch, predecessor_session=None)


def test_tushare_increment_uses_only_frontier_and_previous_canonical(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    provider = RecordedProvider()
    _source, previous = build_fixture()
    frontier = str(previous["research_calendar"][-1])
    appended = "2028-11-27"
    monkeypatch.setattr(
        "thesistrace.adapters.tushare_data.normalize_tushare_increment",
        lambda _snapshot, _previous: (
            {"source": "tushare", "source_contract_version": "tushare-market-v1"},
            {
                "research_calendar_append": [appended],
                "instruments_replace": previous["instruments"],
                "prices_replace": previous["prices"],
                "trading_states_append": [],
                "price_limits_append": [],
                "base_pool_append": [],
                "liquidity_universes_append": {},
                "liquidity_universes_replace": {},
                "price_corrections": [],
            },
        ),
    )

    batch = TushareDataSource(
        checkpoint_root=tmp_path / "daily-basic",
        provider=provider,
        clock=lambda: date(2026, 8, 4),
    ).collect(CollectionPlan.incremental(frontier, previous, collection_key="test-collection"))

    assert provider.incremental_calls == [(frontier, date(2026, 8, 4))]
    assert batch.canonical["research_calendar"] == [
        *previous["research_calendar"],
        appended,
    ]
    assert "industry_membership" not in batch.canonical
    assert batch.covered_session_range == (
        previous["research_calendar"][0],
        appended,
    )


def test_tushare_refresh_reports_source_collection_and_merge_timings(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    provider = RecordedProvider()
    _source, previous = build_fixture()
    frontier = str(previous["research_calendar"][-1])
    appended = "2028-11-27"
    monkeypatch.setattr(
        "thesistrace.adapters.tushare_data.normalize_tushare_increment",
        lambda _snapshot, _previous: (
            {"source": "tushare", "source_contract_version": "tushare-market-v1"},
            {
                "research_calendar_append": [appended],
                "instruments_replace": previous["instruments"],
                "prices_replace": previous["prices"],
                "trading_states_append": [],
                "price_limits_append": [],
                "base_pool_append": [],
                "liquidity_universes_append": {},
                "liquidity_universes_replace": {},
                "price_corrections": [],
            },
        ),
    )
    progress: list[dict[str, object]] = []
    timestamps = iter((10.0, 11.25, 20.0, 23.5, 30.0, 32.0))

    TushareDataSource(
        checkpoint_root=tmp_path / "daily-basic",
        provider=provider,
        clock=lambda: date(2026, 8, 4),
        progress=progress.append,
        monotonic=lambda: next(timestamps),
    ).collect(CollectionPlan.incremental(frontier, previous, collection_key="test-collection"))

    assert progress == [
        {"event": "refresh_timing", "phase": "source_collection", "status": "started"},
        {
            "event": "refresh_timing",
            "phase": "source_collection",
            "status": "completed",
            "elapsed_seconds": 1.25,
        },
        {"event": "refresh_timing", "phase": "merge", "status": "started"},
        {
            "event": "refresh_timing",
            "phase": "merge",
            "status": "completed",
            "elapsed_seconds": 3.5,
        },
        {"event": "refresh_timing", "phase": "daily_basic_collection", "status": "started"},
        {
            "event": "refresh_timing",
            "phase": "daily_basic_collection",
            "status": "completed",
            "elapsed_seconds": 2.0,
        },
    ]


def test_tushare_refresh_merges_exact_overlap_and_recomputes_derived_data(
    tmp_path: Path,
) -> None:
    sessions: list[str] = []
    cursor = date(2026, 7, 1)
    while len(sessions) < 23:
        if cursor.weekday() < 5:
            sessions.append(cursor.strftime("%Y%m%d"))
        cursor += timedelta(days=1)
    bootstrap_snapshot = normalizer_snapshot(sessions[:21])
    _source, previous = normalize_tushare_snapshot(bootstrap_snapshot)
    previous_before_refresh = copy.deepcopy(previous)

    refresh_snapshot = normalizer_snapshot(sessions[1:])
    refresh_snapshot["stock_basic"] = []
    ordinary_missing = sessions[1]
    suspension_session = sessions[2]
    factor_session = sessions[3]
    turnover_session = sessions[4]
    for table in ("daily", "adjustments", "price_limits"):
        refresh_snapshot[table] = [
            row for row in refresh_snapshot[table] if row["trade_date"] != ordinary_missing
        ]
    for table in ("calendar_sse", "calendar_szse"):
        refresh_snapshot[table] = [
            row for row in refresh_snapshot[table] if row["cal_date"] != ordinary_missing
        ]
    refresh_snapshot["daily"] = [
        row for row in refresh_snapshot["daily"] if row["trade_date"] != suspension_session
    ]
    refresh_snapshot["suspensions"] = [
        {
            "ts_code": "600000.SH",
            "trade_date": suspension_session,
            "suspend_timing": "全天",
            "suspend_type": "S",
        }
    ]
    next(row for row in refresh_snapshot["adjustments"] if row["trade_date"] == factor_session)[
        "adj_factor"
    ] = "2"
    next(row for row in refresh_snapshot["daily"] if row["trade_date"] == turnover_session)[
        "amount"
    ] = "9000"

    class RefreshProvider(RecordedProvider):
        def collect_incremental_snapshot(
            self,
            *,
            last_session: str,
            as_of: date,
        ) -> dict[str, list[dict[str, object]]]:
            self.incremental_calls.append((last_session, as_of))
            return copy.deepcopy(refresh_snapshot)

    provider = RefreshProvider()
    plan = refresh_collection_plan(
        datetime(2026, 7, 31, 18, tzinfo=UTC), previous, collection_key="test-collection"
    )
    batch = TushareDataSource(checkpoint_root=tmp_path / "daily-basic", provider=provider).collect(
        plan
    )

    assert previous == previous_before_refresh
    assert "responses" not in batch.source_lineage
    response_row_counts = batch.source_lineage["response_row_counts"]
    assert isinstance(response_row_counts, dict)
    assert response_row_counts["daily"] > 0
    assert provider.incremental_calls == [
        (
            f"{sessions[1][:4]}-{sessions[1][4:6]}-{sessions[1][6:]}",
            date(2026, 7, 31),
        )
    ]
    assert batch.canonical["research_calendar"] == [
        f"{value[:4]}-{value[4:6]}-{value[6:]}" for value in sessions
    ]
    instrument_id = "equity:600000.SH"
    prices = {(row["session"], row["instrument_id"]): row for row in batch.canonical["prices"]}
    previous_prices = {(row["session"], row["instrument_id"]): row for row in previous["prices"]}
    ordinary_position = (
        f"{ordinary_missing[:4]}-{ordinary_missing[4:6]}-{ordinary_missing[6:]}",
        instrument_id,
    )
    assert prices[ordinary_position] == previous_prices[ordinary_position]
    suspension_position = (
        f"{suspension_session[:4]}-{suspension_session[4:6]}-{suspension_session[6:]}",
        instrument_id,
    )
    assert suspension_position not in prices
    assert (
        next(
            row
            for row in batch.canonical["trading_states"]
            if (row["session"], row["instrument_id"]) == suspension_position
        )["state"]
        == "full_session_suspension"
    )
    factor_position = (
        f"{factor_session[:4]}-{factor_session[4:6]}-{factor_session[6:]}",
        instrument_id,
    )
    assert prices[factor_position]["adjustment_factor"] == "2.000000"
    assert prices[factor_position]["open_adj"] == "20.00000000"
    turnover_position = (
        f"{turnover_session[:4]}-{turnover_session[4:6]}-{turnover_session[6:]}",
        instrument_id,
    )
    assert prices[turnover_position]["turnover_cny"] == "9000000.00"
    for rows in batch.canonical["liquidity_universes"].values():
        assert rows[-1]["session"] == batch.canonical["research_calendar"][-1]
        assert len(rows) == len(sessions)
    validate_release_batch(batch, predecessor_session=previous["research_calendar"][-1])


def test_tushare_refresh_applies_an_overlap_only_correction_and_delisting(
    tmp_path: Path,
) -> None:
    sessions = ["20260803", "20260804", "20260805"]
    _source, previous = normalize_tushare_snapshot(normalizer_snapshot(sessions))
    snapshot = normalizer_snapshot(sessions)
    snapshot["stock_basic"][0]["delist_date"] = sessions[-1]
    snapshot["daily"][0]["amount"] = "9000"

    class CorrectionProvider(RecordedProvider):
        def collect_incremental_snapshot(
            self,
            *,
            last_session: str,
            as_of: date,
        ) -> dict[str, list[dict[str, object]]]:
            return copy.deepcopy(snapshot)

    batch = TushareDataSource(
        checkpoint_root=tmp_path / "daily-basic", provider=CorrectionProvider()
    ).collect(
        refresh_collection_plan(
            datetime(2026, 8, 5, 18, tzinfo=UTC), previous, collection_key="test-collection"
        )
    )

    assert batch.canonical["research_calendar"][-1] == previous["research_calendar"][-1]
    first_price = batch.canonical["prices"][0]
    assert first_price["turnover_cny"] == "9000000.00"
    final_position = (previous["research_calendar"][-1], "equity:600000.SH")
    assert final_position not in {
        (row["session"], row["instrument_id"]) for row in batch.canonical["prices"]
    }
    assert final_position not in {
        (row["session"], row["instrument_id"]) for row in batch.canonical["trading_states"]
    }
    validate_release_batch(batch, predecessor_session=previous["research_calendar"][-1])


def test_tushare_refresh_preserves_a_known_data_unavailable_overlap(
    tmp_path: Path,
) -> None:
    sessions = ["20260803", "20260804", "20260805", "20260806"]
    previous_snapshot = normalizer_snapshot(sessions[:3])
    previous_snapshot["daily"] = [
        row for row in previous_snapshot["daily"] if row["trade_date"] != sessions[0]
    ]
    _source, previous = normalize_tushare_snapshot(previous_snapshot)
    snapshot = normalizer_snapshot(sessions)
    snapshot["daily"] = [row for row in snapshot["daily"] if row["trade_date"] != sessions[0]]

    class MissingOverlapProvider(RecordedProvider):
        def collect_incremental_snapshot(
            self,
            *,
            last_session: str,
            as_of: date,
        ) -> dict[str, list[dict[str, object]]]:
            return copy.deepcopy(snapshot)

    batch = TushareDataSource(
        checkpoint_root=tmp_path / "daily-basic", provider=MissingOverlapProvider()
    ).collect(
        refresh_collection_plan(
            datetime(2026, 8, 6, 18, tzinfo=UTC), previous, collection_key="test-collection"
        )
    )

    assert batch.canonical["trading_states"][0]["state"] == "data_unavailable"
    assert all(row["session"] != "2026-08-03" for row in batch.canonical["prices"])


@pytest.mark.parametrize(
    ("missing_fact", "detail_code"),
    (
        ("calendar_szse", "INCOMPLETE_NEW_SESSION_CALENDAR"),
        ("daily", "UNEXPLAINED_DAILY_ABSENCE"),
        ("adjustments", "INCOMPLETE_REQUIRED_MARKET_FACTS"),
        ("price_limits", "INCOMPLETE_REQUIRED_MARKET_FACTS"),
    ),
)
def test_tushare_refresh_rejects_an_incomplete_new_session(
    tmp_path: Path,
    missing_fact: str,
    detail_code: str,
) -> None:
    sessions = ["20260803", "20260804", "20260805", "20260806"]
    _source, previous = normalize_tushare_snapshot(normalizer_snapshot(sessions[:3]))
    snapshot = normalizer_snapshot(sessions)
    key = "cal_date" if missing_fact.startswith("calendar_") else "trade_date"
    snapshot[missing_fact] = [row for row in snapshot[missing_fact] if row[key] != sessions[-1]]

    class IncompleteProvider(RecordedProvider):
        def collect_incremental_snapshot(
            self,
            *,
            last_session: str,
            as_of: date,
        ) -> dict[str, list[dict[str, object]]]:
            return copy.deepcopy(snapshot)

    with pytest.raises(DataSourceError) as failure:
        TushareDataSource(
            checkpoint_root=tmp_path / "daily-basic", provider=IncompleteProvider()
        ).collect(
            refresh_collection_plan(
                datetime(2026, 8, 6, 18, tzinfo=UTC), previous, collection_key="test-collection"
            )
        )

    assert failure.value.detail_code == detail_code
    assert not tuple((tmp_path / "daily-basic").glob("*/price/*/*.json"))
    snapshot = normalizer_snapshot(sessions)
    recovered = TushareDataSource(
        checkpoint_root=tmp_path / "daily-basic", provider=IncompleteProvider(),
    ).collect(refresh_collection_plan(
        datetime(2026, 8, 6, 18, tzinfo=UTC), previous, collection_key="test-collection",
    ))
    assert recovered.covered_session_range[1] == "2026-08-06"


def test_tushare_refresh_rejects_a_new_date_missing_from_both_calendars(
    tmp_path: Path,
) -> None:
    sessions = ["20260803", "20260804", "20260805", "20260806"]
    _source, previous = normalize_tushare_snapshot(normalizer_snapshot(sessions[:3]))
    snapshot = normalizer_snapshot(sessions)
    for table in ("calendar_sse", "calendar_szse"):
        snapshot[table] = [row for row in snapshot[table] if row["cal_date"] != sessions[-1]]

    class MissingCalendarProvider(RecordedProvider):
        def collect_incremental_snapshot(
            self,
            *,
            last_session: str,
            as_of: date,
        ) -> dict[str, list[dict[str, object]]]:
            return copy.deepcopy(snapshot)

    with pytest.raises(DataSourceError) as failure:
        TushareDataSource(
            checkpoint_root=tmp_path / "daily-basic", provider=MissingCalendarProvider()
        ).collect(
            refresh_collection_plan(
                datetime(2026, 8, 6, 18, tzinfo=UTC), previous, collection_key="test-collection"
            )
        )

    assert failure.value.detail_code == "INCOMPLETE_NEW_SESSION_CALENDAR"


@pytest.mark.parametrize("market_fact", ("daily", "adjustments", "suspensions"))
def test_tushare_refresh_rejects_market_facts_for_an_unknown_new_instrument(
    tmp_path: Path,
    market_fact: str,
) -> None:
    sessions = ["20260803", "20260804", "20260805", "20260806"]
    _source, previous = normalize_tushare_snapshot(normalizer_snapshot(sessions[:3]))
    snapshot = normalizer_snapshot(sessions)
    source_row = (
        snapshot[market_fact][-1]
        if snapshot[market_fact]
        else {
            "trade_date": sessions[-1],
            "suspend_type": "S",
        }
    )
    unknown_fact = copy.deepcopy(source_row)
    unknown_fact["ts_code"] = "000001.SZ"
    snapshot[market_fact].append(unknown_fact)

    class MissingInstrumentProvider(RecordedProvider):
        def collect_incremental_snapshot(
            self,
            *,
            last_session: str,
            as_of: date,
        ) -> dict[str, list[dict[str, object]]]:
            return copy.deepcopy(snapshot)

    with pytest.raises(DataSourceError) as failure:
        TushareDataSource(
            checkpoint_root=tmp_path / "daily-basic", provider=MissingInstrumentProvider()
        ).collect(
            refresh_collection_plan(
                datetime(2026, 8, 6, 18, tzinfo=UTC), previous, collection_key="test-collection"
            )
        )

    assert failure.value.detail_code == "INCOMPLETE_NEW_SESSION_INSTRUMENT"


def test_tushare_refresh_filters_price_limits_outside_the_stock_universe(
    tmp_path: Path,
) -> None:
    sessions = ["20260803", "20260804", "20260805", "20260806"]
    _source, previous = normalize_tushare_snapshot(normalizer_snapshot(sessions[:3]))
    snapshot = normalizer_snapshot(sessions)
    for out_of_scope_code in ("510300.SH", "159919.SZ", "900901.SH"):
        unknown_limit = copy.deepcopy(snapshot["price_limits"][-1])
        unknown_limit["ts_code"] = out_of_scope_code
        snapshot["price_limits"].append(unknown_limit)

    class BroadPriceLimitProvider(RecordedProvider):
        def collect_incremental_snapshot(
            self,
            *,
            last_session: str,
            as_of: date,
        ) -> dict[str, list[dict[str, object]]]:
            return copy.deepcopy(snapshot)

    batch = TushareDataSource(
        checkpoint_root=tmp_path / "daily-basic", provider=BroadPriceLimitProvider()
    ).collect(
        refresh_collection_plan(
            datetime(2026, 8, 6, 18, tzinfo=UTC), previous, collection_key="test-collection"
        )
    )

    assert {row["instrument_id"] for row in batch.canonical["price_limits"]} == {"equity:600000.SH"}


def test_tushare_refresh_rejects_a_session_after_the_completed_boundary(
    tmp_path: Path,
) -> None:
    sessions = ["20260803", "20260804", "20260805", "20260806"]
    _source, previous = normalize_tushare_snapshot(normalizer_snapshot(sessions[:3]))
    snapshot = normalizer_snapshot(sessions)

    class FutureSessionProvider(RecordedProvider):
        def collect_incremental_snapshot(
            self,
            *,
            last_session: str,
            as_of: date,
        ) -> dict[str, list[dict[str, object]]]:
            return copy.deepcopy(snapshot)

    with pytest.raises(DataSourceError) as failure:
        TushareDataSource(
            checkpoint_root=tmp_path / "daily-basic", provider=FutureSessionProvider()
        ).collect(
            refresh_collection_plan(
                datetime(2026, 8, 5, 18, tzinfo=UTC), previous, collection_key="test-collection"
            )
        )

    assert failure.value.detail_code == "REFRESH_WINDOW_VIOLATION"


def test_tushare_refresh_supports_coverage_shorter_than_the_overlap_window(
    tmp_path: Path,
) -> None:
    _source, previous = normalize_tushare_snapshot(normalizer_snapshot(["20260701"]))
    snapshot = normalizer_snapshot(["20260701", "20260702"])

    class ShortCoverageProvider(RecordedProvider):
        def collect_incremental_snapshot(
            self,
            *,
            last_session: str,
            as_of: date,
        ) -> dict[str, list[dict[str, object]]]:
            self.incremental_calls.append((last_session, as_of))
            return copy.deepcopy(snapshot)

    plan = refresh_collection_plan(
        datetime(2026, 7, 2, 18, tzinfo=UTC), previous, collection_key="test-collection"
    )
    batch = TushareDataSource(
        checkpoint_root=tmp_path / "daily-basic", provider=ShortCoverageProvider()
    ).collect(plan)

    assert batch.canonical["research_calendar"] == ["2026-07-01", "2026-07-02"]
    assert len(batch.canonical["prices"]) == 2
    for rows in batch.canonical["liquidity_universes"].values():
        assert [row["instrument_ids"] for row in rows] == [
            ["equity:600000.SH"],
            ["equity:600000.SH"],
        ]
    validate_release_batch(batch, predecessor_session="2026-07-01")


@pytest.mark.parametrize(
    ("reason_code", "category"),
    (
        ("TOKEN_MISSING", "authorization"),
        ("MISSING_PERMISSION", "authorization"),
        ("UPSTREAM_UNAVAILABLE", "unavailable"),
        ("INVALID_RESPONSE", "invalid_source_data"),
        ("INCOMPLETE_REQUIRED_MARKET_FACTS", "invalid_source_data"),
    ),
)
def test_tushare_maps_provider_failures_to_data_source_categories(
    tmp_path: Path,
    reason_code: str,
    category: str,
) -> None:
    class FailingProvider(RecordedProvider):
        def collect_bootstrap_snapshot(
            self,
            *,
            start_date: date,
            completed_through_date: date,
        ) -> dict[str, list[dict[str, object]]]:
            raise TushareSourceError(reason_code, source_code=None)

    with pytest.raises(DataSourceError) as failure:
        TushareDataSource(
            checkpoint_root=tmp_path / "daily-basic", provider=FailingProvider()
        ).collect_bootstrap(
            BootstrapCollectionPlan(
                as_of=datetime(2026, 8, 3, 18, tzinfo=UTC),
                start_date=date(2025, 8, 3),
                completed_through_date=date(2026, 8, 3),
                collection_key="test-collection",
            )
        )

    assert failure.value.category == category
    assert failure.value.detail_code == reason_code


def test_tushare_increment_requires_previous_canonical(
    tmp_path: Path,
) -> None:
    with pytest.raises(DataSourceError) as failure:
        TushareDataSource(
            checkpoint_root=tmp_path / "daily-basic", provider=RecordedProvider()
        ).collect(CollectionPlan.incremental("2026-08-03", collection_key="test-collection"))

    assert failure.value.category == "invalid_source_data"
    assert failure.value.detail_code == "PREVIOUS_CANONICAL_REQUIRED"


def test_tushare_rejects_malformed_provider_snapshots_as_source_data(
    tmp_path: Path,
) -> None:
    with pytest.raises(DataSourceError) as failure:
        TushareDataSource(
            checkpoint_root=tmp_path / "daily-basic", provider=RecordedProvider()
        ).collect_bootstrap(
            BootstrapCollectionPlan(
                as_of=datetime(2026, 8, 3, 18, tzinfo=UTC),
                start_date=date(2025, 8, 3),
                completed_through_date=date(2026, 8, 3),
                collection_key="test-collection",
            )
        )

    assert failure.value.category == "invalid_source_data"
    assert failure.value.detail_code == "MALFORMED_PROVIDER_PAYLOAD"


def test_tushare_normalizer_maps_a_complete_bootstrap_and_increment() -> None:
    sessions = normalizer_bootstrap_sessions()
    source, canonical = normalize_tushare_snapshot(normalizer_snapshot(sessions))

    assert source["source_contract_version"] == "tushare-market-v1"
    assert canonical["research_calendar"] == [
        f"{session[:4]}-{session[4:6]}-{session[6:]}" for session in sessions
    ]
    assert canonical["instruments"] == [
        {
            "instrument_id": "equity:600000.SH",
            "ts_code": "600000.SH",
            "asset_type": "ordinary_a_share",
            "exchange": "SSE",
            "board": "main",
            "listed_from": "2022-01-01",
            "listed_to": "",
        }
    ]
    assert len(canonical["prices"]) == len(sessions)
    assert canonical["prices"][0]["volume_shares"] == "10000"
    assert canonical["prices"][0]["turnover_cny"] == "1000000.00"
    assert "st_designations" not in canonical

    next_session = (
        date.fromisoformat(canonical["research_calendar"][-1]) + timedelta(days=1)
    ).strftime("%Y%m%d")
    source_delta, canonical_delta = normalize_tushare_increment(
        normalizer_snapshot([next_session]),
        canonical,
    )

    assert source_delta["corrections"] == []
    assert canonical_delta["research_calendar_append"] == [
        f"{next_session[:4]}-{next_session[4:6]}-{next_session[6:]}"
    ]
    assert len(canonical_delta["prices_replace"]) == len(sessions) + 1
    assert "st_designations_append" not in canonical_delta
    assert canonical_delta["price_corrections"] == []


def test_industry_normalizer_scopes_memberships_to_canonical_instruments() -> None:
    sessions = normalizer_bootstrap_sessions()
    snapshot = normalizer_snapshot(sessions)
    out_of_scope_industries = [
        {
            "ts_code": ts_code,
            "in_date": "20220101",
            "out_date": "",
            "l1_code": "801010",
            "l2_code": "801011",
            "l3_code": "850111",
        }
        for ts_code in ("920007.BJ", "001235.SZ")
    ]
    snapshot["industry_membership"].extend(out_of_scope_industries)

    canonical = normalize_industries(
        snapshot["industry_membership"],
        allowed_codes={"600000.SH"},
    )

    assert [row["instrument_id"] for row in canonical] == ["equity:600000.SH"]


def test_tushare_normalizer_keeps_historical_adjusted_prices_stable_when_future_factors_arrive(
) -> None:
    sessions = normalizer_bootstrap_sessions()
    snapshot = normalizer_snapshot(sessions)
    for row, factor in zip(snapshot["adjustments"], ("1", "2", "4"), strict=True):
        row["adj_factor"] = factor

    _source, canonical = normalize_tushare_snapshot(snapshot)

    assert "adjustment_anchors" not in canonical
    assert [row["open_adj"] for row in canonical["prices"]] == [
        "10.00000000",
        "20.00000000",
        "40.00000000",
    ]
    assert all("adjustment_anchor_factor" not in row for row in canonical["prices"])

    next_session = "20260806"
    increment = normalizer_snapshot([next_session])
    increment["adjustments"][0]["adj_factor"] = "8"
    _lineage, delta = normalize_tushare_increment(increment, canonical)

    assert [row["open_adj"] for row in delta["prices_replace"]] == [
        "10.00000000",
        "20.00000000",
        "40.00000000",
        "80.00000000",
    ]


@pytest.mark.parametrize(
    ("field", "value", "reason_code"),
    (
        ("open", "NaN", "INVALID_DECIMAL"),
        ("low", "12", "INVALID_DAILY_BAR"),
    ),
)
def test_tushare_normalizer_rejects_invalid_market_values(
    field: str,
    value: str,
    reason_code: str,
) -> None:
    snapshot = normalizer_snapshot(normalizer_bootstrap_sessions())
    snapshot["daily"][0][field] = value

    with pytest.raises(TushareSourceError) as failure:
        normalize_tushare_snapshot(snapshot)

    assert failure.value.reason_code == reason_code


@pytest.mark.parametrize(
    ("suspend_timing", "reason_code"),
    (
        ("全天", "CONTRADICTORY_SUSPENSION_EVIDENCE"),
        ("无法识别", "AMBIGUOUS_SUSPENSION_EVIDENCE"),
    ),
)
def test_tushare_normalizer_rejects_invalid_suspension_evidence(
    suspend_timing: str,
    reason_code: str,
) -> None:
    sessions = normalizer_bootstrap_sessions()
    snapshot = normalizer_snapshot(sessions)
    snapshot["suspensions"] = [
        {
            "ts_code": "600000.SH",
            "trade_date": sessions[0],
            "suspend_timing": suspend_timing,
        }
    ]

    with pytest.raises(TushareSourceError) as failure:
        normalize_tushare_snapshot(snapshot)

    assert failure.value.reason_code == reason_code


def test_tushare_normalizer_maps_null_timing_suspension_to_full_session() -> None:
    sessions = normalizer_bootstrap_sessions()
    snapshot = normalizer_snapshot(sessions)
    snapshot["daily"] = [
        row for row in snapshot["daily"] if row["trade_date"] != sessions[0]
    ]
    snapshot["suspensions"] = [
        {
            "ts_code": "600000.SH",
            "trade_date": sessions[0],
            "suspend_timing": None,
            "suspend_type": "S",
        }
    ]

    _source, canonical = normalize_tushare_snapshot(snapshot)

    assert canonical["trading_states"][0]["state"] == "full_session_suspension"


def test_tushare_normalizer_preserves_price_when_suspension_timing_is_unavailable() -> None:
    sessions = normalizer_bootstrap_sessions()
    snapshot = normalizer_snapshot(sessions)
    snapshot["suspensions"] = [
        {
            "ts_code": "600000.SH",
            "trade_date": sessions[0],
            "suspend_timing": None,
            "suspend_type": "S",
        }
    ]

    _source, canonical = normalize_tushare_snapshot(snapshot)

    assert canonical["trading_states"][0]["state"] == "data_unavailable"
    assert canonical["prices"][0]["session"] == "2026-08-03"
    assert canonical["prices"][0]["trading_state"] == "data_unavailable"


def test_tushare_normalizer_preserves_price_when_price_limit_is_unavailable() -> None:
    sessions = normalizer_bootstrap_sessions()
    snapshot = normalizer_snapshot(sessions)
    snapshot["price_limits"] = [
        row for row in snapshot["price_limits"] if row["trade_date"] != sessions[0]
    ]

    _source, canonical = normalize_tushare_snapshot(snapshot)

    assert canonical["trading_states"][0]["state"] == "data_unavailable"
    assert canonical["prices"][0]["session"] == "2026-08-03"
    assert canonical["prices"][0]["trading_state"] == "data_unavailable"
    assert all(
        row["session"] != "2026-08-03" for row in canonical["price_limits"]
    )


def test_tushare_normalizer_omits_price_when_adjustment_factor_is_unavailable() -> None:
    sessions = normalizer_bootstrap_sessions()
    snapshot = normalizer_snapshot(sessions)
    snapshot["adjustments"] = [
        row for row in snapshot["adjustments"] if row["trade_date"] != sessions[0]
    ]

    _source, canonical = normalize_tushare_snapshot(snapshot)

    assert canonical["trading_states"][0]["state"] == "data_unavailable"
    assert all(row["session"] != "2026-08-03" for row in canonical["prices"])
    assert all(row["session"] != "2026-08-03" for row in canonical["price_limits"])


def test_tushare_normalizer_maps_market_open_sentinel_to_full_session() -> None:
    sessions = normalizer_bootstrap_sessions()
    snapshot = normalizer_snapshot(sessions)
    snapshot["daily"] = [
        row for row in snapshot["daily"] if row["trade_date"] != sessions[0]
    ]
    snapshot["suspensions"] = [
        {
            "ts_code": "600000.SH",
            "trade_date": sessions[0],
            "suspend_timing": "09:30-09:30",
            "suspend_type": "S",
        }
    ]

    _source, canonical = normalize_tushare_snapshot(snapshot)

    assert canonical["trading_states"][0]["state"] == "full_session_suspension"


def test_tushare_normalizer_carries_full_session_suspension_until_daily_resumes() -> None:
    sessions = normalizer_bootstrap_sessions()
    snapshot = normalizer_snapshot(sessions)
    snapshot["daily"] = [
        row for row in snapshot["daily"] if row["trade_date"] not in sessions[:2]
    ]
    snapshot["suspensions"] = [
        {
            "ts_code": "600000.SH",
            "trade_date": sessions[0],
            "suspend_timing": "09:30-09:30",
            "suspend_type": "S",
        }
    ]

    _source, canonical = normalize_tushare_snapshot(snapshot)

    assert [row["state"] for row in canonical["trading_states"][:3]] == [
        "full_session_suspension",
        "full_session_suspension",
        "normal",
    ]


@pytest.mark.parametrize(
    "suspend_timing",
    (
        "9:31-9:41",
        "9:35-9:45,9:47-9:57",
        "9:31-9:41,9:42-9:52",
        "9:32-9:42,9:44-9:54",
    ),
)
def test_tushare_normalizer_maps_non_padded_intraday_suspension_after_open(
    suspend_timing: str,
) -> None:
    sessions = normalizer_bootstrap_sessions()
    snapshot = normalizer_snapshot(sessions)
    snapshot["suspensions"] = [
        {
            "ts_code": "600000.SH",
            "trade_date": sessions[0],
            "suspend_timing": suspend_timing,
            "suspend_type": "S",
        }
    ]

    _source, canonical = normalize_tushare_snapshot(snapshot)

    assert canonical["trading_states"][0]["state"] == "after_open_suspension"


def test_tushare_increment_carries_predecessor_full_session_suspension() -> None:
    sessions = normalizer_bootstrap_sessions()
    predecessor_snapshot = normalizer_snapshot(sessions)
    predecessor_snapshot["daily"] = [
        row for row in predecessor_snapshot["daily"] if row["trade_date"] != sessions[-1]
    ]
    predecessor_snapshot["suspensions"] = [
        {
            "ts_code": "600000.SH",
            "trade_date": sessions[-1],
            "suspend_timing": "09:30-09:30",
            "suspend_type": "S",
        }
    ]
    _source, predecessor = normalize_tushare_snapshot(predecessor_snapshot)
    next_session = (
        date.fromisoformat(str(predecessor["research_calendar"][-1])) + timedelta(days=1)
    ).strftime("%Y%m%d")
    increment = normalizer_snapshot([next_session])
    increment["daily"] = []

    _lineage, delta = normalize_tushare_increment(increment, predecessor)

    assert delta["trading_states_append"] == [
        {
            "session": f"{next_session[:4]}-{next_session[4:6]}-{next_session[6:]}",
            "instrument_id": "equity:600000.SH",
            "state": "full_session_suspension",
        }
    ]


def test_tushare_increment_rejects_historical_reference_changes() -> None:
    sessions = normalizer_bootstrap_sessions()
    _source, canonical = normalize_tushare_snapshot(normalizer_snapshot(sessions))
    next_session = (
        date.fromisoformat(canonical["research_calendar"][-1]) + timedelta(days=1)
    ).strftime("%Y%m%d")
    snapshot = normalizer_snapshot([next_session])

    instrument_change = copy.deepcopy(snapshot)
    instrument_change["stock_basic"][0]["list_date"] = "20210101"
    with pytest.raises(TushareSourceError) as instrument_failure:
        normalize_tushare_increment(instrument_change, canonical)
    assert (
        instrument_failure.value.reason_code == "HISTORICAL_INSTRUMENT_CORRECTION_REQUIRES_REVIEW"
    )

def test_industry_merge_backfills_newly_discovered_historical_memberships() -> None:
    prior = [
        {
            "instrument_id": "equity:600000.SH",
            "active_from": "2022-01-03",
            "active_to": "",
            "sw2021_l1": "801010",
            "sw2021_l2": "801011",
            "sw2021_l3": "850111",
        }
    ]
    current = [
        *copy.deepcopy(prior),
        {
            "instrument_id": "equity:000001.SZ",
            "active_from": "2020-01-02",
            "active_to": "",
            "sw2021_l1": "801780",
            "sw2021_l2": "801781",
            "sw2021_l3": "851911",
        },
    ]

    merged = merge_incremental_industries(prior, current, "2026-08-03")

    assert merged == sorted(current, key=lambda row: (row["instrument_id"], row["active_from"]))


def test_tushare_rejects_responses_missing_requested_fields() -> None:
    class MissingFieldTransport:
        def post(self, payload: dict[str, object]) -> dict[str, object]:
            return {
                "code": 0,
                "msg": "",
                "data": {"fields": ["ts_code"], "items": [["600000.SH"]]},
            }

    provider = TushareAdapter(
        token="recorded-token",
        transport=MissingFieldTransport(),
        throttle_seconds=0,
    )

    with pytest.raises(TushareSourceError) as failure:
        provider.query(
            "daily",
            params={},
            fields=("ts_code", "trade_date"),
        )

    assert failure.value.reason_code == "INVALID_RESPONSE"


def test_tushare_raw_query_preserves_source_field_and_row_order() -> None:
    class FinancialTransport:
        def post(self, payload: dict[str, object]) -> dict[str, object]:
            assert payload["api_name"] == "income"
            assert payload["fields"] == "ts_code,ann_date,revenue"
            return {
                "code": 0,
                "msg": "",
                "data": {
                    "fields": ["ann_date", "ts_code", "revenue"],
                    "items": [
                        ["20260425", "000001.SZ", None],
                        ["20260425", "000001.SZ", 35277000000],
                    ],
                },
            }

    provider = TushareAdapter(
        token="recorded-token",
        transport=FinancialTransport(),
        throttle_seconds=0,
    )

    response = provider.query_raw(
        "income",
        params={"ts_code": "000001.SZ"},
        fields=("ts_code", "ann_date", "revenue"),
    )

    assert response.fields == ("ann_date", "ts_code", "revenue")
    assert response.items == (
        ("20260425", "000001.SZ", None),
        ("20260425", "000001.SZ", 35277000000),
    )


def test_tushare_provider_preflight_checks_every_contract_without_exposing_token() -> None:
    transport = RecordingTransport()
    provider = TushareAdapter(
        token="deployment-secret-token",
        transport=transport,
        throttle_seconds=0,
    )

    result = provider.preflight()

    assert result["status"] == "available"
    assert result["source"] == "tushare"
    assert result["source_contract_version"] == "tushare-market-v1"
    assert {(item["contract"], item["api_name"]) for item in result["permissions"]} == {
        ("reference", "stock_basic"),
        ("calendar_sse", "trade_cal"),
        ("calendar_szse", "trade_cal"),
        ("daily", "daily"),
        ("adjustment", "adj_factor"),
        ("suspension", "suspend_d"),
        ("price_limit", "stk_limit"),
        ("benchmark_csi300_price_index_open", "index_daily"),
    }
    assert all(item["status"] == "available" for item in result["permissions"])
    assert "deployment-secret-token" not in repr(result)
    assert all(payload["token"] == "deployment-secret-token" for payload in transport.payloads)
    suspension_probe = next(
        payload for payload in transport.payloads if payload["api_name"] == "suspend_d"
    )
    assert suspension_probe["params"]["suspend_type"] == "S"


def test_market_provider_preflight_does_not_require_industry_capability() -> None:
    transport = RecordingTransport(denied_api="index_member_all", denied_code=2002)
    provider = TushareAdapter(
        token="secret",
        transport=transport,
        throttle_seconds=0,
    )

    result = provider.preflight()

    assert result["status"] == "available"
    assert {payload["api_name"] for payload in transport.payloads}.isdisjoint(
        {"index_classify", "index_member_all"}
    )


@pytest.mark.parametrize("denied_code", [2002])
def test_tushare_provider_names_the_denied_contract_and_api(denied_code: int) -> None:
    provider = TushareAdapter(
        token="secret",
        transport=RecordingTransport(denied_api="stk_limit", denied_code=denied_code),
        throttle_seconds=0,
    )

    with pytest.raises(TushareSourceError) as failure:
        provider.preflight()

    assert failure.value.diagnostic() == {
        "reason_code": "MISSING_PERMISSION",
        "source_code": denied_code,
        "contract": "price_limit",
        "api_name": "stk_limit",
    }


def test_tushare_provider_retries_rate_limit_with_exponential_backoff() -> None:
    class RateLimitedTransport:
        def __init__(self) -> None:
            self.calls = 0

        def post(self, payload: Mapping[str, object]) -> dict[str, object]:
            self.calls += 1
            if self.calls < 3:
                return {"code": 40203, "msg": "rate limited", "data": None}
            fields = str(payload["fields"]).split(",")
            return {"code": 0, "msg": "", "data": {"fields": fields, "items": []}}

    transport = RateLimitedTransport()
    sleeps: list[float] = []
    progress: list[dict[str, object]] = []
    provider = TushareAdapter(
        token="secret",
        transport=transport,
        throttle_seconds=0,
        rate_limit_backoff_seconds=2,
        max_attempts=3,
        sleeper=sleeps.append,
        progress=progress.append,
    )

    assert provider.query(
        "adj_factor",
        params={"trade_date": "20260803"},
        fields=("ts_code",),
    ) == []
    assert transport.calls == 3
    assert sleeps == [2, 4]
    assert progress == [
        {
            "event": "rate_limited",
            "api_name": "adj_factor",
            "attempt": 1,
            "retry_in_seconds": 2,
        },
        {
            "event": "rate_limited",
            "api_name": "adj_factor",
            "attempt": 2,
            "retry_in_seconds": 4,
        },
    ]


def test_tushare_provider_paces_each_upstream_request() -> None:
    clock = PacingClock()
    sleeps: list[float] = []
    provider = TushareAdapter(
        token="secret",
        transport=RecordingTransport(),
        throttle_seconds=0.5,
        sleeper=lambda delay: (sleeps.append(delay), clock.sleep(delay)),
        monotonic=clock.monotonic,
    )

    provider.query("daily", params={"trade_date": "20260803"}, fields=("ts_code",))
    provider.query("adj_factor", params={"trade_date": "20260803"}, fields=("ts_code",))

    assert sleeps == [0.5]


@pytest.mark.parametrize(
    ("api_name", "expected_limit"),
    (
        ("daily", 6_000),
        ("stk_limit", 5_800),
        ("index_member_all", 2_000),
        ("adj_factor", 5_000),
    ),
)
def test_tushare_provider_uses_documented_endpoint_page_sizes(
    api_name: str,
    expected_limit: int,
) -> None:
    transport = RecordingTransport()
    provider = TushareAdapter(
        token="secret",
        transport=transport,
        throttle_seconds=0,
    )

    provider.query_paginated(
        api_name,
        params={"trade_date": "20260803"},
        fields=("ts_code",),
        primary_key=("ts_code",),
    )

    assert transport.payloads[0]["params"] == {
        "trade_date": "20260803",
        "limit": expected_limit,
        "offset": 0,
    }


def test_tushare_provider_reports_exhausted_rate_limit_as_unavailable() -> None:
    sleeps: list[float] = []
    provider = TushareAdapter(
        token="secret",
        transport=RecordingTransport(denied_api="adj_factor", denied_code=40203),
        throttle_seconds=0,
        rate_limit_backoff_seconds=2,
        max_attempts=3,
        sleeper=sleeps.append,
    )

    with pytest.raises(TushareSourceError) as failure:
        provider.query("adj_factor", params={"trade_date": "20260803"}, fields=("ts_code",))

    assert failure.value.diagnostic() == {
        "reason_code": "UPSTREAM_RATE_LIMITED",
        "source_code": 40203,
        "api_name": "adj_factor",
    }
    assert sleeps == [2, 4]


def test_tushare_provider_retries_transient_source_rejection() -> None:
    class TransientlyRejectedTransport:
        def __init__(self) -> None:
            self.calls = 0

        def post(self, payload: Mapping[str, object]) -> dict[str, object]:
            self.calls += 1
            if self.calls < 3:
                return {"code": 50101, "msg": "transient rejection", "data": None}
            fields = str(payload["fields"]).split(",")
            return {"code": 0, "msg": "", "data": {"fields": fields, "items": []}}

    transport = TransientlyRejectedTransport()
    sleeps: list[float] = []
    progress: list[dict[str, object]] = []
    provider = TushareAdapter(
        token="secret",
        transport=transport,
        throttle_seconds=0,
        rate_limit_backoff_seconds=2,
        max_attempts=3,
        sleeper=sleeps.append,
        progress=progress.append,
    )

    assert provider.query(
        "daily",
        params={"start_date": "20250803", "end_date": "20260803"},
        fields=("ts_code",),
    ) == []
    assert transport.calls == 3
    assert sleeps == [2, 4]
    assert progress == [
        {
            "event": "upstream_retry",
            "api_name": "daily",
            "source_code": 50101,
            "attempt": 1,
            "retry_in_seconds": 2,
        },
        {
            "event": "upstream_retry",
            "api_name": "daily",
            "source_code": 50101,
            "attempt": 2,
            "retry_in_seconds": 4,
        },
    ]


def test_tushare_bootstrap_queries_market_facts_one_session_at_a_time() -> None:
    progress: list[dict[str, object]] = []

    class WindowRecordingAdapter(TushareAdapter):
        def __init__(self) -> None:
            super().__init__(
                token="secret",
                transport=RecordingTransport(),
                throttle_seconds=0,
                progress=progress.append,
            )
            self.calls: list[tuple[str, dict[str, object]]] = []

        def query_paginated(
            self,
            api_name: str,
            *,
            params: Mapping[str, object],
            fields: tuple[str, ...],
            primary_key: tuple[str, ...],
        ) -> list[dict[str, object]]:
            del fields, primary_key
            self.calls.append((api_name, dict(params)))
            if api_name == "trade_cal":
                exchange = str(params["exchange"])
                return [
                    {
                        "exchange": exchange,
                        "cal_date": "20260803",
                        "is_open": "1",
                        "pretrade_date": "20260731",
                    },
                    {
                        "exchange": exchange,
                        "cal_date": "20260804",
                        "is_open": "1",
                        "pretrade_date": "20260803",
                    },
                    {
                        "exchange": exchange,
                        "cal_date": "20260805",
                        "is_open": "0",
                        "pretrade_date": "20260804",
                    },
                ]
            if api_name == "stock_basic":
                if params["list_status"] != "L":
                    return []
                return [
                    {
                        "ts_code": "600000.SH",
                        "exchange": "SSE",
                        "market": "主板",
                        "list_status": "L",
                        "list_date": "20220103",
                        "delist_date": "",
                    }
                ]
            if api_name == "daily":
                session = str(params.get("trade_date", "20260804"))
                return [
                    {
                        "ts_code": "600000.SH",
                        "trade_date": session,
                        "open": "10",
                        "high": "11",
                        "low": "9",
                        "close": "10.5",
                        "pre_close": "10",
                        "change": "0.5",
                        "pct_chg": "5",
                        "vol": "100",
                        "amount": "1000",
                    }
                ]
            if api_name == "adj_factor":
                session = str(params.get("trade_date", "20260804"))
                return [{"ts_code": "600000.SH", "trade_date": session, "adj_factor": "1"}]
            if api_name == "stk_limit":
                session = str(params.get("trade_date", "20260804"))
                return [
                    {
                        "ts_code": "600000.SH",
                        "trade_date": session,
                        "pre_close": "10",
                        "up_limit": "11",
                        "down_limit": "9",
                    }
                ]
            return []

    provider = WindowRecordingAdapter()
    archive = provider.collect_bootstrap_snapshot(
        start_date=date(2025, 8, 4),
        completed_through_date=date(2026, 8, 5),
    )
    snapshot = archive.materialize()

    calendar_calls = [params for api, params in provider.calls if api == "trade_cal"]
    assert calendar_calls == [
        {"exchange": "SSE", "start_date": "20250804", "end_date": "20260805"},
        {"exchange": "SZSE", "start_date": "20250804", "end_date": "20260805"},
    ]
    expected_session_requests = [
        {"trade_date": "20260803"},
        {"trade_date": "20260804"},
    ]
    for api_name in ("daily", "adj_factor", "stk_limit"):
        assert [params for api, params in provider.calls if api == api_name] == (
            expected_session_requests
        )
    assert [params for api, params in provider.calls if api == "suspend_d"] == [
        {**params, "suspend_type": "S"} for params in expected_session_requests
    ]
    assert [row["trade_date"] for row in snapshot["daily"]] == ["20260803", "20260804"]
    assert [event for event in progress if event["event"] == "collection_progress"] == [
        {
            "event": "collection_progress",
            "phase": "market_facts",
            "session": "20260803",
            "completed_sessions": 1,
            "total_sessions": 2,
            "source": "upstream",
        },
        {
            "event": "collection_progress",
            "phase": "market_facts",
            "session": "20260804",
            "completed_sessions": 2,
            "total_sessions": 2,
            "source": "upstream",
        },
    ]
    assert "st" not in snapshot
    assert all(api_name != "stock_st" for api_name, _params in provider.calls)
    assert {api_name for api_name, _params in provider.calls}.isdisjoint(
        {"index_classify", "index_member_all"}
    )
    phase_events = [event for event in progress if event["event"] == "collection_phase"]
    assert [(event["phase"], event["status"]) for event in phase_events] == [
        ("calendar", "started"),
        ("calendar", "completed"),
        ("instrument_reference", "started"),
        ("instrument_reference", "completed"),
        ("market_facts", "started"),
        ("market_facts", "completed"),
    ]


def test_tushare_bootstrap_resumes_after_per_session_checkpoint(
    tmp_path: Path,
) -> None:
    class CheckpointAdapter(TushareAdapter):
        def __init__(self, checkpoint: Path, *, fail_market_facts: bool) -> None:
            self.calls: list[tuple[str, dict[str, object]]] = []
            self.events: list[dict[str, object]] = []
            self.fail_market_facts = fail_market_facts
            super().__init__(
                token="secret",
                transport=RecordingTransport(),
                throttle_seconds=0,
                progress=self.events.append,
                bootstrap_checkpoint=checkpoint,
            )

        def query_paginated(
            self,
            api_name: str,
            *,
            params: Mapping[str, object],
            fields: tuple[str, ...],
            primary_key: tuple[str, ...],
        ) -> list[dict[str, object]]:
            del fields, primary_key
            self.calls.append((api_name, dict(params)))
            if api_name == "trade_cal":
                return [
                    {
                        "exchange": params["exchange"],
                        "cal_date": "20260803",
                        "is_open": "1",
                        "pretrade_date": "20260731",
                    },
                    {
                        "exchange": params["exchange"],
                        "cal_date": "20260804",
                        "is_open": "1",
                        "pretrade_date": "20260803",
                    },
                ]
            if api_name == "stock_basic":
                if params["list_status"] != "L":
                    return []
                return [
                    {
                        "ts_code": "600000.SH",
                        "exchange": "SSE",
                        "market": "主板",
                        "list_status": "L",
                        "list_date": "20220103",
                        "delist_date": "",
                    }
                ]
            if api_name == "daily":
                return [
                    {
                        "ts_code": "600000.SH",
                        "trade_date": str(params["trade_date"]),
                        "open": "10",
                        "high": "11",
                        "low": "9",
                        "close": "10.5",
                        "pre_close": "10",
                        "change": "0.5",
                        "pct_chg": "5",
                        "vol": "100",
                        "amount": "1000",
                    }
                ]
            if api_name == "adj_factor":
                return [
                    {
                        "ts_code": "600000.SH",
                        "trade_date": str(params["trade_date"]),
                        "adj_factor": "1",
                    }
                ]
            if api_name == "stk_limit":
                if self.fail_market_facts and params["trade_date"] == "20260804":
                    raise TushareSourceError("UPSTREAM_UNAVAILABLE", source_code=50101)
                return [
                    {
                        "ts_code": "600000.SH",
                        "trade_date": str(params["trade_date"]),
                        "pre_close": "10",
                        "up_limit": "11",
                        "down_limit": "9",
                    }
                ]
            return []

    checkpoint = tmp_path / "bootstrap-checkpoint.json"
    first = CheckpointAdapter(checkpoint, fail_market_facts=True)

    with pytest.raises(TushareSourceError):
        first.collect_bootstrap_snapshot(
            start_date=date(2025, 8, 3),
            completed_through_date=date(2026, 8, 3),
        )

    assert checkpoint.is_file()
    checkpoint_payload = json.loads(checkpoint.read_text())
    assert "version" not in checkpoint_payload
    assert checkpoint_payload["source_contract_version"] == "tushare-market-v1"
    assert set(checkpoint_payload["market_sessions"]) == {"20260803"}
    assert "secret" not in checkpoint.read_text()
    assert any(
        event.get("phase") == "bootstrap_checkpoint" and event.get("status") == "saved"
        for event in first.events
    )

    resumed = CheckpointAdapter(checkpoint, fail_market_facts=False)
    archive = resumed.collect_bootstrap_snapshot(
        start_date=date(2025, 8, 3),
        completed_through_date=date(2026, 8, 3),
    )
    snapshot = archive.materialize()

    assert [row["trade_date"] for row in snapshot["adjustments"]] == [
        "20260803",
        "20260804",
    ]
    assert all(api_name not in {"trade_cal", "stock_basic"} for api_name, _ in resumed.calls)
    for api_name in ("daily", "adj_factor", "stk_limit"):
        assert [params for api, params in resumed.calls if api == api_name] == [
            {"trade_date": "20260804"}
        ]
    assert [params for api, params in resumed.calls if api == "suspend_d"] == [
        {"trade_date": "20260804", "suspend_type": "S"}
    ]
    assert resumed.events[0] == {
        "event": "collection_phase",
        "phase": "bootstrap_checkpoint",
        "status": "restored",
        "request_start": "2025-08-03",
        "request_end": "2026-08-03",
    }
    restored_progress = [
        event for event in resumed.events if event.get("event") == "collection_progress"
    ]
    assert [event["source"] for event in restored_progress] == ["checkpoint", "upstream"]
    resumed.clear_bootstrap_checkpoint()
    assert not checkpoint.exists()
    assert not checkpoint.with_name(f"{checkpoint.name}.market").exists()


def test_tushare_bootstrap_rejects_obsolete_checkpoint_format(tmp_path: Path) -> None:
    checkpoint = tmp_path / "bootstrap-checkpoint.json"
    checkpoint.write_text(
        json.dumps(
            {
                "format": "thesistrace-tushare-bootstrap-foundation",
                "request_start": "2025-08-03",
                "request_end": "2026-08-03",
                "foundation": {},
            }
        )
    )
    provider = TushareAdapter(
        token="secret",
        transport=RecordingTransport(),
        throttle_seconds=0,
        bootstrap_checkpoint=checkpoint,
    )

    with pytest.raises(TushareSourceError) as failure:
        provider.collect_bootstrap_snapshot(
            start_date=date(2025, 8, 3),
            completed_through_date=date(2026, 8, 3),
        )

    assert failure.value.reason_code == "INVALID_BOOTSTRAP_CHECKPOINT"


def test_tushare_incremental_queries_market_facts_one_session_at_a_time() -> None:
    class WindowRecordingAdapter(TushareAdapter):
        def __init__(self) -> None:
            super().__init__(
                token="secret",
                transport=RecordingTransport(),
                throttle_seconds=0,
            )
            self.calls: list[tuple[str, dict[str, object]]] = []

        def query_paginated(
            self,
            api_name: str,
            *,
            params: Mapping[str, object],
            fields: tuple[str, ...],
            primary_key: tuple[str, ...],
        ) -> list[dict[str, object]]:
            del fields, primary_key
            self.calls.append((api_name, dict(params)))
            if api_name == "trade_cal":
                return [
                    {
                        "exchange": params["exchange"],
                        "cal_date": session,
                        "is_open": "1",
                        "pretrade_date": "20260731",
                    }
                    for session in ("20260803", "20260804")
                ]
            return []

    provider = WindowRecordingAdapter()

    provider.collect_incremental_snapshot(
        last_session="2026-08-03",
        as_of=date(2026, 8, 4),
    )

    assert [params for api, params in provider.calls if api == "trade_cal"] == [
        {"exchange": "SSE", "start_date": "20260803", "end_date": "20260804"},
        {"exchange": "SZSE", "start_date": "20260803", "end_date": "20260804"},
    ]
    expected_session_requests = [
        {"trade_date": "20260803"},
        {"trade_date": "20260804"},
    ]
    for api_name in ("daily", "adj_factor", "stk_limit"):
        assert [params for api, params in provider.calls if api == api_name] == (
            expected_session_requests
        )
    assert [params for api, params in provider.calls if api == "suspend_d"] == [
        {**params, "suspend_type": "S"} for params in expected_session_requests
    ]
    assert {api_name for api_name, _params in provider.calls}.isdisjoint(
        {"index_classify", "index_member_all"}
    )


def test_tushare_provider_paginates_deduplicates_and_sorts() -> None:
    class PagingTransport:
        def __init__(self) -> None:
            self.offsets: list[int] = []

        def post(self, payload: Mapping[str, object]) -> dict[str, object]:
            params = dict(payload["params"])
            offset = int(params["offset"])
            self.offsets.append(offset)
            pages = {
                0: [["600002.SH", "20260729"], ["600001.SH", "20260729"]],
                2: [["600001.SH", "20260729"], ["600003.SH", "20260729"]],
                4: [],
            }
            return {
                "code": 0,
                "msg": "",
                "data": {
                    "fields": ["ts_code", "trade_date"],
                    "items": pages[offset],
                },
            }

    transport = PagingTransport()
    sleeps: list[float] = []
    progress: list[dict[str, object]] = []
    timestamps = iter((10.0, 12.5))
    provider = TushareAdapter(
        token="secret",
        transport=transport,
        page_size=2,
        throttle_seconds=0,
        sleeper=sleeps.append,
        progress=progress.append,
        monotonic=lambda: next(timestamps),
    )

    rows = provider.query_paginated(
        "daily",
        params={"trade_date": "20260729"},
        fields=("ts_code", "trade_date"),
        primary_key=("trade_date", "ts_code"),
    )

    assert transport.offsets == [0, 2, 4]
    assert sleeps == []
    assert progress == [
        {
            "event": "upstream_query",
            "api_name": "daily",
            "trade_date": "20260729",
            "elapsed_seconds": 2.5,
            "page_count": 3,
            "row_count": 3,
        }
    ]
    assert rows == [
        {"ts_code": "600001.SH", "trade_date": "20260729"},
        {"ts_code": "600002.SH", "trade_date": "20260729"},
        {"ts_code": "600003.SH", "trade_date": "20260729"},
    ]


def test_tushare_provider_collects_every_index_membership_page() -> None:
    class MembershipPagingTransport:
        def __init__(self) -> None:
            self.offsets: list[int] = []

        def post(self, payload: Mapping[str, object]) -> dict[str, object]:
            params = dict(payload["params"])
            offset = int(params["offset"])
            self.offsets.append(offset)
            items = (
                [[f"{index:06d}.SZ", "20200101"] for index in range(2_000)]
                if offset == 0
                else [["999999.SZ", "20200101"]]
            )
            return {
                "code": 0,
                "msg": "",
                "data": {
                    "fields": ["ts_code", "in_date"],
                    "items": items,
                },
            }

    transport = MembershipPagingTransport()
    provider = TushareAdapter(
        token="secret",
        transport=transport,
        throttle_seconds=0,
    )

    rows = provider.query_paginated(
        "index_member_all",
        params={"is_new": "Y"},
        fields=("ts_code", "in_date"),
        primary_key=("ts_code", "in_date"),
    )

    assert transport.offsets == [0, 2_000]
    assert len(rows) == 2_001


def test_tushare_provider_retries_transient_http_statuses() -> None:
    class UnavailableTransport:
        def __init__(self) -> None:
            self.calls = 0

        def post(self, payload: Mapping[str, object]) -> dict[str, object]:
            del payload
            self.calls += 1
            request = httpx.Request("POST", "https://api.tushare.pro")
            response = httpx.Response(503, request=request)
            raise httpx.HTTPStatusError(
                "unavailable",
                request=request,
                response=response,
            )

    transport = UnavailableTransport()
    provider = TushareAdapter(
        token="secret",
        transport=transport,
        throttle_seconds=0,
        max_attempts=3,
    )

    with pytest.raises(TushareSourceError) as failure:
        provider.query("daily", params={}, fields=("ts_code",))

    assert failure.value.diagnostic() == {
        "reason_code": "UPSTREAM_UNAVAILABLE",
        "source_code": 503,
        "api_name": "daily",
    }
    assert transport.calls == 3


def test_tushare_materializes_price_corrections_by_field(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    provider = RecordedProvider()
    _source, previous = build_fixture()
    frontier = str(previous["research_calendar"][-1])
    target = previous["prices"][0]
    monkeypatch.setattr(
        "thesistrace.adapters.tushare_data.normalize_tushare_increment",
        lambda _snapshot, _previous: (
            {"source": "tushare"},
            {
                "research_calendar_append": [],
                "instruments_replace": previous["instruments"],
                "prices_replace": previous["prices"],
                "trading_states_append": [],
                "price_limits_append": [],
                "base_pool_append": [],
                "liquidity_universes_append": {},
                "liquidity_universes_replace": {},
                "price_corrections": [
                    {
                        "session": target["session"],
                        "instrument_id": target["instrument_id"],
                        "field": "close_raw",
                        "value": "99.0000",
                    }
                ],
            },
        ),
    )

    batch = TushareDataSource(checkpoint_root=tmp_path / "daily-basic", provider=provider).collect(
        CollectionPlan.incremental(frontier, previous, collection_key="test-collection")
    )
    corrected = batch.canonical["prices"][0]

    assert corrected["close_raw"] == "99.0000"
    assert "field" not in corrected
    assert "value" not in corrected


@pytest.mark.parametrize(
    "field",
    ("provider_private_field", "close_adj", "session"),
)
def test_tushare_rejects_non_source_price_correction_fields(field: str) -> None:
    _source, previous = build_fixture()
    target = previous["prices"][0]
    delta = {
        "research_calendar_append": [],
        "instruments_replace": previous["instruments"],
        "prices_replace": previous["prices"],
        "trading_states_append": [],
        "price_limits_append": [],
        "base_pool_append": [],
        "liquidity_universes_append": {},
        "liquidity_universes_replace": {},
        "price_corrections": [
            {
                "session": target["session"],
                "instrument_id": target["instrument_id"],
                "field": field,
                "value": "123",
            }
        ],
    }

    with pytest.raises(DataSourceError) as failure:
        _materialize_increment(previous, delta)

    assert failure.value.category == "invalid_source_data"
    assert failure.value.detail_code == "INVALID_CANONICAL_INCREMENT"


class PacingClock:
    def __init__(self) -> None:
        self.now = 0.0

    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.now += seconds


@pytest.mark.parametrize("response_seconds", [0.1, 0.6])
def test_tushare_pacing_counts_response_time_and_preserves_results(response_seconds: float) -> None:
    clock = PacingClock()
    starts: list[float] = []

    class TimedTransport(RecordingTransport):
        def post(self, payload: Mapping[str, object]) -> dict[str, object]:
            starts.append(clock.now)
            clock.now += response_seconds
            return super().post(payload)

    provider = TushareAdapter(
        token="test-only",
        transport=TimedTransport(),
        sleeper=clock.sleep,
        monotonic=clock.monotonic,
    )
    reference = TushareAdapter(
        token="test-only", transport=RecordingTransport(), throttle_seconds=0
    )
    for index in range(181):
        api = "daily" if index % 2 == 0 else "adj_factor"
        params = {"trade_date": "20260803"}
        assert provider.query(api, params=params, fields=("ts_code",)) == reference.query(
            api, params=params, fields=("ts_code",)
        )
    assert starts[0] == 0
    assert starts[1] == pytest.approx(max(1 / 3, response_seconds))
    assert starts[-1] == pytest.approx(180 * max(1 / 3, response_seconds))
    assert starts[180] - starts[0] >= 60 - 1e-9


def test_daily_basic_source_bootstrap_refresh_and_retry_keep_observed_values(
    tmp_path: Path,
) -> None:
    class DailyProvider(RecordedProvider):
        def __init__(self):
            super().__init__()
            self.pe = "15"
            self.fail = False

        def collect_bootstrap_snapshot(self, **_kwargs):
            return normalizer_snapshot(["20260803", "20260804", "20260805"])

        def collect_incremental_snapshot(self, **_kwargs):
            return normalizer_snapshot(["20260803", "20260804", "20260805", "20260806"])

        def query_raw(self, api_name, *, params, fields):
            assert api_name == "daily_basic"
            if self.fail:
                raise AssertionError("Completed daily observations must resume without requests")
            row = dict.fromkeys(fields)
            row.update(
                ts_code="600000.SH",
                trade_date=params["trade_date"],
                pe=self.pe,
                turnover_rate="2.5",
                total_mv="123",
                close="999",
            )
            return RawSourceResponse(fields=tuple(fields), items=(tuple(row[k] for k in fields),))

    provider = DailyProvider()
    source = TushareDataSource(
        provider=provider,
        checkpoint_root=tmp_path / "data" / ".operator" / "market-source-receipts",
    )
    batch = source.collect_bootstrap(
        BootstrapCollectionPlan(
            collection_key="bootstrap:daily",
            as_of=datetime(2026, 8, 6, tzinfo=UTC),
            start_date=date(2026, 8, 3),
            completed_through_date=date(2026, 8, 5),
        )
    )
    assert len(batch.canonical["daily_basic"]) == 3
    first = batch.canonical["daily_basic"][0]
    assert first["pe"] == "15"
    assert first["turnover_rate"] == "0.025"
    assert first["total_mv"] == "1230000"
    assert first["pb"] is None
    assert batch.canonical["prices"][0]["close_raw"] != first["source_close"]
    assert batch.source_lineage["daily_basic_collection_key"] == "bootstrap:daily"
    from thesistrace.adapters.tushare_daily_basic import DailyBasicCheckpoint

    assert DailyBasicCheckpoint(
        tmp_path / "data" / ".operator" / "market-source-receipts",
        collection_key="bootstrap:daily",
    ).verify_evidence(batch.source_lineage["daily_basic_evidence"]) == (
        "2026-08-03",
        "2026-08-04",
        "2026-08-05",
    )

    from thesistrace.data.generation_store import MountedGenerationStore

    class ArchiveDailyProvider(DailyProvider):
        def collect_bootstrap_snapshot(self, **kwargs):
            snapshot = super().collect_bootstrap_snapshot(**kwargs)
            lineage, _ = normalize_tushare_snapshot(snapshot)
            names = ("daily", "adjustments", "suspensions", "price_limits")
            return TushareBootstrapArchive(
                request_start=kwargs["start_date"],
                request_end=kwargs["completed_through_date"],
                foundation={
                    key: snapshot[key]
                    for key in (
                        "calendar_sse",
                        "calendar_szse",
                        "stock_basic",
                    )
                },
                sessions=("20260803", "20260804", "20260805"),
                source_lineage=lineage,
                _load_session=lambda session: {
                    name: [row for row in snapshot[name] if row["trade_date"] == session]
                    for name in names
                },
            )

    stream = TushareDataSource(
        provider=ArchiveDailyProvider(),
        checkpoint_root=tmp_path / "data" / ".operator" / "market-source-receipts",
    ).collect_bootstrap(
        BootstrapCollectionPlan(
            collection_key="bootstrap:stream",
            as_of=datetime(2026, 8, 6, tzinfo=UTC),
            start_date=date(2026, 8, 3),
            completed_through_date=date(2026, 8, 5),
        )
    )
    assert isinstance(stream, CanonicalBootstrapStream)
    store = MountedGenerationStore(tmp_path / "data")
    prepared = datetime(2026, 8, 6, tzinfo=UTC)
    direct = store.materialize(
        batch.canonical,
        prepared_at=prepared,
        source_name="tushare",
        source_lineage=batch.source_lineage,
    )
    streamed = store.materialize_bootstrap_stream(stream, prepared_at=prepared)
    assert DailyBasicCheckpoint(
        tmp_path / "data" / ".operator" / "market-source-receipts",
        collection_key="bootstrap:stream",
    ).verify_evidence(stream.source_lineage["daily_basic_evidence"]) == (
        "2026-08-03",
        "2026-08-04",
        "2026-08-05",
    )
    assert direct.field_availability == streamed.field_availability
    assert store.open_refresh_base(direct.manifest_sha256).canonical == (
        store.open_refresh_base(streamed.manifest_sha256).canonical
    )
    assert len(store.daily_basic_source_evidence(direct.manifest_sha256)) == 1
    assert store.daily_basic_source_evidence(streamed.manifest_sha256)[0]["collection_key"] == (
        "bootstrap:stream"
    )
    store.validate_generation(direct.manifest_sha256)

    provider.pe = None
    plan = refresh_collection_plan(
        datetime(2026, 8, 6, 18, tzinfo=UTC),
        batch.canonical,
        collection_key="refresh:daily",
    )
    refreshed = source.collect(plan)
    assert len(refreshed.canonical["daily_basic"]) == 4
    assert all(row["pe"] is None for row in refreshed.canonical["daily_basic"])
    assert first["pe"] == "15"
    provider.fail = True
    resumed = TushareDataSource(
        provider=provider,
        checkpoint_root=tmp_path / "data" / ".operator" / "market-source-receipts",
    ).collect(plan)
    assert resumed.canonical == refreshed.canonical

    updated = store.materialize_refresh(
        predecessor_manifest_sha256=direct.manifest_sha256,
        replacement_canonical=refreshed.canonical,
        replace_from_session="2026-08-03",
        prepared_at=prepared,
        source_name="tushare",
        source_lineage=refreshed.source_lineage,
    )
    evidence = store.daily_basic_source_evidence(updated.manifest_sha256)
    assert [item["collection_key"] for item in evidence] == ["refresh:daily"]
    store.validate_generation(updated.manifest_sha256)
    price_lineage, price_only = normalize_tushare_snapshot(
        normalizer_snapshot(["20260803", "20260804", "20260805", "20260806"])
    )
    price_refreshed = store.materialize_refresh(
        predecessor_manifest_sha256=updated.manifest_sha256,
        replacement_canonical=price_only,
        replace_from_session="2026-08-03",
        prepared_at=prepared,
        source_name="tushare",
        source_lineage=price_lineage,
    )
    assert store.daily_basic_source_evidence(price_refreshed.manifest_sha256) == evidence
    store.validate_generation(price_refreshed.manifest_sha256)
    raw_root = tmp_path / "data" / ".operator" / "market-source-receipts"
    raw_files = tuple(raw_root.glob("*/*/*.json"))
    assert raw_files
    # Source history is retained independently of the collected Generation object inventory.
    assert not {path.stem for path in raw_files} & {item.sha256 for item in store.inventory()}
    bootstrap_checkpoint = DailyBasicCheckpoint(raw_root, collection_key="bootstrap:daily")
    (raw_root / bootstrap_checkpoint.evidence()[0]["path"]).unlink()
    store.validate_generation(updated.manifest_sha256)
    current_checkpoint = DailyBasicCheckpoint(raw_root, collection_key="refresh:daily")
    (raw_root / current_checkpoint.evidence()[0]["path"]).unlink()
    from thesistrace.data.generation_store import GenerationStoreError

    with pytest.raises(GenerationStoreError, match="source evidence"):
        store.validate_generation(updated.manifest_sha256)


@pytest.mark.parametrize("reason,category", [
    ("UPSTREAM_RATE_LIMITED", "unavailable"),
    ("MISSING_PERMISSION", "authorization"),
])
def test_daily_basic_refresh_failure_resumes_only_unfinished_dates(
    tmp_path: Path, reason: str, category: str,
) -> None:
    from thesistrace.data.daily_basic_evidence import DailyBasicCheckpoint

    class InterruptedProvider(RecordedProvider):
        def __init__(self):
            super().__init__()
            self.interrupted = True
            self.daily_requests = []
            self.price_requests = 0

        def collect_incremental_snapshot(self, **_kwargs):
            self.price_requests += 1
            return normalizer_snapshot(["20260803", "20260804", "20260805"])

        def query_raw(self, api_name, *, params, fields):
            assert api_name == "daily_basic"
            session = params["trade_date"]
            self.daily_requests.append(session)
            if self.interrupted and session == "20260804":
                raise TushareSourceError(reason, source_code=-1)
            row = dict.fromkeys(fields)
            row.update(ts_code="600000.SH", trade_date=session, pe="15")
            return RawSourceResponse(tuple(fields), (tuple(row[field] for field in fields),))

    _, previous = normalize_tushare_snapshot(normalizer_snapshot(["20260803", "20260804"]))
    original = copy.deepcopy(previous)
    plan = refresh_collection_plan(
        datetime(2026, 8, 5, 18, tzinfo=UTC), previous, collection_key="refresh:interrupted",
    )
    provider = InterruptedProvider()
    progress = []
    with pytest.raises(DataSourceError) as failed:
        TushareDataSource(
            provider=provider, checkpoint_root=tmp_path, progress=progress.append,
        ).collect(plan)
    assert failed.value.category == category
    assert provider.daily_requests == ["20260803", "20260804"]
    assert previous == original
    assert any(event["phase"] == "source_collection" and event["status"] == "completed"
               for event in progress)
    assert any(event["phase"] == "daily_basic_collection" and event["status"] == "failed"
               for event in progress)
    assert not tuple(tmp_path.glob("*/evidence/sha256/*.json"))

    assert provider.price_requests == 1
    provider = InterruptedProvider()
    provider.interrupted = False
    result = TushareDataSource(provider=provider, checkpoint_root=tmp_path).collect(plan)
    assert provider.daily_requests == ["20260804", "20260805"]
    assert provider.price_requests == 0
    assert [row["session"] for row in result.canonical["daily_basic"]] == [
        "2026-08-03", "2026-08-04", "2026-08-05",
    ]
    assert DailyBasicCheckpoint(tmp_path, collection_key=plan.collection_key).verify_evidence(
        result.source_lineage["daily_basic_evidence"],
    ) == ("2026-08-03", "2026-08-04", "2026-08-05")

    # A new operation observes both sources again, rather than reusing the prior refresh.
    new_plan = refresh_collection_plan(
        datetime(2026, 8, 5, 18, tzinfo=UTC), previous, collection_key="refresh:next",
    )
    provider.daily_requests.clear()
    TushareDataSource(provider=provider, checkpoint_root=tmp_path).collect(new_plan)
    assert provider.price_requests == 1
    assert provider.daily_requests == ["20260803", "20260804", "20260805"]
    # Damaged retained bytes must fail closed instead of silently consulting upstream.
    for path in tmp_path.glob("*/price/*/*.json"):
        path.write_text("{}")
    with pytest.raises(DataSourceError) as corrupted:
        TushareDataSource(provider=provider, checkpoint_root=tmp_path).collect(plan)
    assert corrupted.value.detail_code == "PRICE_CHECKPOINT_INVALID"
    assert provider.price_requests == 1
