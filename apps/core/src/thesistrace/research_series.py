from __future__ import annotations

import math
from collections.abc import Callable, Mapping
from copy import deepcopy
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Protocol, TypeVar, runtime_checkable

import numpy as np

type Coordinate = tuple[str, str]
type NumericValue = Decimal | int | float | str
SeriesValue = TypeVar("SeriesValue")

# Shared allowance for retained immutable history projections: Data owns the
# cache, while the storage-independent capacity planner reserves this budget.
HISTORY_PROJECTION_CACHE_BYTES = 32 * 1024**2


class OpenTimeUnverifiable(RuntimeError):
    """The selected data cannot establish whether a pending order could have traded."""


def ttm_window_column(field_id: str) -> str:
    return f"ttm_window_end:{field_id}"


def decimal_to_binary64(value: Decimal) -> float:
    if not isinstance(value, Decimal) or not value.is_finite():
        raise ValueError("decimal value must be finite")
    converted = float(value)
    if not math.isfinite(converted):
        raise ValueError("decimal does not fit binary64")
    return 0.0 if converted == 0.0 else converted


@dataclass(frozen=True)
class InstrumentProfile:
    board: str
    listed_to: str
    listed_from: str = ""


@dataclass(frozen=True)
class ExecutionPrice:
    raw_open: str
    adjusted_open: str


@dataclass(frozen=True)
class PriceLimit:
    upper: str
    lower: str


@dataclass(frozen=True)
class AlignedResearchData:
    """Storage-independent Series resolved by Data for one calculation slice."""

    sessions: tuple[str, ...]
    instruments: dict[str, InstrumentProfile]
    fields: dict[str, dict[Coordinate, NumericValue]]
    universe_members: dict[str, tuple[str, ...]]
    historical_universe_members: dict[str, tuple[str, ...]]
    industries: dict[Coordinate, str]
    execution_prices: dict[Coordinate, ExecutionPrice]
    trading_states: dict[Coordinate, str]
    price_limits: dict[Coordinate, PriceLimit]
    ttm_windows: dict[str, dict[Coordinate, str]] = field(default_factory=dict)

    close_execution_prices: dict[Coordinate, ExecutionPrice] = field(default_factory=dict)

    first_trades: dict[Coordinate, str] = field(default_factory=dict)

    first_trade_loader: Callable | None = field(default=None, repr=False, compare=False)

    def first_trade_times(self, session, assets):
        if self.first_trade_loader is not None:
            return self.first_trade_loader(session, assets)
        return {asset: self.first_trades[(session, asset)] for asset in assets
                if (session, asset) in self.first_trades}

    def snapshot(self) -> AlignedResearchData:
        return deepcopy(self)


@runtime_checkable
class ColumnarResearchSeries(Protocol):
    sessions: tuple[str, ...]
    instruments: Mapping[str, InstrumentProfile]
    universe_members: Mapping[str, tuple[str, ...]]
    historical_universe_members: Mapping[str, tuple[str, ...]]
    industries: Mapping[Coordinate, str]
    execution_prices: Mapping[Coordinate, ExecutionPrice]
    trading_states: Mapping[Coordinate, str]
    price_limits: Mapping[Coordinate, PriceLimit]

    def first_trade_times(self, session, assets): ...

    def snapshot(self) -> ColumnarResearchSeries: ...

    def slice_sessions(self, sessions: tuple[str, ...]) -> ColumnarResearchSeries: ...

    def numeric_field_matrices(
        self,
        field_ids: tuple[str, ...],
        instruments: tuple[str, ...],
    ) -> Mapping[str, np.ndarray]: ...

    def ttm_window_matrices(
        self, field_ids: tuple[str, ...], instruments: tuple[str, ...],
    ) -> Mapping[str, np.ndarray]: ...

    def adjusted_open_matrix(self, instruments: tuple[str, ...]) -> np.ndarray: ...

    def adjusted_open_decimal_matrix(self, instruments: tuple[str, ...]) -> np.ndarray: ...


def research_sessions(data: AlignedResearchData | ColumnarResearchSeries) -> list[str]:
    return list(data.sessions)


def slice_research_sessions(
    data: AlignedResearchData | ColumnarResearchSeries,
    sessions: list[str] | tuple[str, ...],
) -> AlignedResearchData | ColumnarResearchSeries:
    selected_sessions = tuple(str(session) for session in sessions)
    if not selected_sessions or selected_sessions != tuple(sorted(set(selected_sessions))):
        raise ValueError("Aligned Research Sessions are invalid")
    if any(session not in data.sessions for session in selected_sessions):
        raise ValueError("Aligned Research Sessions are outside the input slice")
    if isinstance(data, ColumnarResearchSeries):
        return data.slice_sessions(selected_sessions)
    selected = set(selected_sessions)

    def selected_coordinates(
        values: dict[Coordinate, SeriesValue],
    ) -> dict[Coordinate, SeriesValue]:
        return {
            coordinate: value for coordinate, value in values.items() if coordinate[0] in selected
        }

    return AlignedResearchData(
        sessions=selected_sessions,
        first_trade_loader=data.first_trade_loader,
        first_trades={k: v for k, v in data.first_trades.items() if k[0] in selected},
        instruments=deepcopy(data.instruments),
        fields={
            field_id: {
                coordinate: value
                for coordinate, value in values.items()
                if coordinate[0] in selected
            }
            for field_id, values in data.fields.items()
        },
        universe_members={
            session: tuple(data.universe_members[session]) for session in selected_sessions
        },
        historical_universe_members={
            session: tuple(data.historical_universe_members[session])
            for session in selected_sessions
        },
        industries={
            coordinate: value for coordinate, value in selected_coordinates(data.industries).items()
        },
        execution_prices=selected_coordinates(data.execution_prices),
        close_execution_prices=selected_coordinates(data.close_execution_prices),
        trading_states={
            coordinate: str(value)
            for coordinate, value in selected_coordinates(data.trading_states).items()
        },
        price_limits=selected_coordinates(data.price_limits),
        ttm_windows={key: selected_coordinates(values) for key, values in data.ttm_windows.items()},
    )


def research_data_identity(data: AlignedResearchData) -> dict[str, object]:
    """Return a deterministic storage-independent identity projection."""
    return {
        "sessions": list(data.sessions),
        "instruments": {
            instrument_id: {"board": value.board, "listed_to": value.listed_to}
            for instrument_id, value in sorted(data.instruments.items())
        },
        "fields": {
            field_id: [
                [session, instrument_id, str(value)]
                for (session, instrument_id), value in sorted(values.items())
            ]
            for field_id, values in sorted(data.fields.items())
        },
        **({"ttm_windows": {
            field_id: [[session, instrument, end] for (session, instrument), end
                       in sorted(values.items())]
            for field_id, values in sorted(data.ttm_windows.items())
        }} if data.ttm_windows else {}),
        "universe_members": {
            session: list(values) for session, values in sorted(data.universe_members.items())
        },
        "historical_universe_members": {
            session: list(values)
            for session, values in sorted(data.historical_universe_members.items())
        },
        "industries": [
            [session, instrument_id, value]
            for (session, instrument_id), value in sorted(data.industries.items())
        ],
        "execution_prices": [
            [session, instrument_id, value.raw_open, value.adjusted_open]
            for (session, instrument_id), value in sorted(data.execution_prices.items())
        ],
        "trading_states": [
            [session, instrument_id, value]
            for (session, instrument_id), value in sorted(data.trading_states.items())
        ],
        "price_limits": [
            [session, instrument_id, value.upper, value.lower]
            for (session, instrument_id), value in sorted(data.price_limits.items())
        ],
    }
