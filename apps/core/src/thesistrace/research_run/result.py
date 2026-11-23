from __future__ import annotations

import copy
import json
from collections import Counter, defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal

import pyarrow as pa
import pyarrow.parquet as pq
from pyarrow import ArrowException
from pydantic import ValidationError

from thesistrace.publication import (
    JsonPayload,
    ParquetRowsPayload,
    Publication,
    PublishedRef,
    StagedPayload,
    VerifiedBundle,
)
from thesistrace.publication.serialization import (
    ParquetContractError,
    ParquetWriterContract,
    canonicalize_parquet_rows,
)
from thesistrace.research_kernel.common_observations import CommonInputObservation
from thesistrace.research_kernel.kernel_run import RunOutput
from thesistrace.research_kernel.numeric import canonical_decimal
from thesistrace.research_kernel.serialization import canonical_checksum_chain
from thesistrace.research_kernel.strategy import advance_strategy_metric_state
from thesistrace.research_kernel.terminal_state_schema import (
    LAST_DAILY_OBSERVATION_KEYS,
    METRIC_STATE_KEYS,
    TerminalStrategyStateValue,
)
from thesistrace.research_run.factor_result import (
    FACTOR_SUMMARY_PAYLOAD_NAMES,
    FactorEvidencePublication,
    factor_daily_payload,
    factor_partition_descriptors,
    read_factor_daily_page,
    read_factor_period_page,
    read_factor_summary_bundle,
)
from thesistrace.research_run.result_schema import (
    STRATEGY_METRIC_KEYS,
    FactorSummaryValue,
    StrategyDailyObservationsValue,
    StrategySummaryValue,
)
from thesistrace.strategy_evidence import (
    EVENT_MODELS,
    event_partition_descriptors,
    recorded_event_sections,
)

__all__ = (
    "LAST_DAILY_OBSERVATION_KEYS",
    "METRIC_STATE_KEYS",
    "STRATEGY_METRIC_KEYS",
)


class ResearchResultError(ValueError):
    pass


@dataclass(frozen=True)
class SemanticResultSectionRead:
    value: object
    next_after: str | None = None


RESULT_BUDGET_SESSION_BLOCK = 504
RESULT_BUDGET_BYTE_BLOCK = 1_048_576
RESULT_DAILY_PARTITION_SESSION_COUNT = 504
RESULT_DAILY_PARTITION_PREFIX = "strategy_daily_observations.part-"
RESULT_TERMINAL_POSITION_PARTITION_COUNT = 50
RESULT_TERMINAL_POSITION_PARTITION_PREFIX = "terminal_positions.part-"
FACTOR_RESULT_VALUE_NAMES = frozenset({"factor_summary"})
STRATEGY_RESULT_VALUE_NAMES = frozenset(
    {
        "strategy_summary",
        "strategy_daily_observations",
        "terminal_strategy_state",
    }
)
STRATEGY_RESULT_BASE_PAYLOAD_NAMES = frozenset(
    {
        "strategy_summary",
        "strategy_daily_observations",
        "terminal_strategy_state",
        "terminal_positions",
    }
)
STRATEGY_DAILY_OBSERVATIONS_CONTRACT = ParquetWriterContract(
    name="research-result-strategy-daily-observations",
    version=3,
    schema=pa.schema(
        [
            pa.field("session", pa.string(), nullable=False),
            pa.field("gross_nav", pa.string(), nullable=False),
            pa.field("net_nav", pa.string(), nullable=False),
            pa.field("close_risk_nav_cny", pa.string(), nullable=False),
            pa.field("net_cash", pa.string(), nullable=False),
            pa.field("transaction_cost_cny", pa.string(), nullable=False),
            pa.field("holdings_count", pa.int64(), nullable=False),
            pa.field("maximum_single_name_weight", pa.float64(), nullable=False),
            pa.field("upper_limit_buy_rejections", pa.int64(), nullable=False),
            pa.field("lower_limit_sell_rejections", pa.int64(), nullable=False),
            pa.field("suspension_rejections", pa.int64(), nullable=False),
        ]
    ),
    sort_keys=("session",),
)
TERMINAL_POSITIONS_CONTRACT = ParquetWriterContract(
    name="research-result-terminal-positions",
    version=3,
    schema=pa.schema(
        [
            pa.field("instrument_id", pa.string(), nullable=False),
            pa.field("execution_shares", pa.int64(), nullable=False),
            pa.field("adjusted_units", pa.string(), nullable=False),
            pa.field("last_adjusted_price", pa.string(), nullable=False),
            pa.field("remaining_acquisition_cost_cny", pa.string(), nullable=False),
            pa.field("holding_cycle_started_session", pa.string(), nullable=False),
            pa.field("holding_age", pa.int64(), nullable=False),
            pa.field("last_close_adjusted_price", pa.string(), nullable=True),
        ]
    ),
    sort_keys=("instrument_id",),
)
DAILY_OBSERVATION_KEYS = frozenset(
    field.name for field in STRATEGY_DAILY_OBSERVATIONS_CONTRACT.schema
)
PUBLIC_TERMINAL_STATE_KEYS = frozenset(
    {
        "session",
        "gross_cash",
        "net_cash",
        "gross_nav",
        "net_nav",
        "close_risk_nav_cny",
        "cumulative_transaction_cost",
        "research_phase",
        "decision_state",
        "contract_checksum",
        "pending_target",
    }
)


def read_strategy_reporting_bundle(
    publication: Publication, published_ref: PublishedRef, *, transaction=None,
) -> VerifiedBundle:
    """Charts, summaries and Track activation do not consume trade evidence bodies."""
    names = (publication.payload_names(published_ref) if transaction is None else
             publication.payload_names_in_transaction(transaction, published_ref))
    try:
        recorded_event_sections(names)
    except ValueError as error:
        raise ResearchResultError(str(error)) from error
    reporting = frozenset(name for name in names if name not in EVENT_MODELS and not any(
        name.startswith(f"{section}.part-") for section in EVENT_MODELS
    ))
    if transaction is None:
        return publication.read_selected(published_ref, reporting)
    return publication.read_selected_in_transaction(transaction, published_ref, reporting)


def result_bundle_byte_budget(
    research_period_session_count: int, *, strategy_event_count: int = 0,
    strategy_target_count: int = 0, strategy_framework_count: int = 0,
) -> int:
    if (
        isinstance(research_period_session_count, bool)
        or not isinstance(research_period_session_count, int)
        or research_period_session_count < 1
    ):
        raise ResearchResultError("Result budget requires a positive Research Period")
    blocks = (
        research_period_session_count + RESULT_BUDGET_SESSION_BLOCK - 1
    ) // RESULT_BUDGET_SESSION_BLOCK
    from thesistrace.strategy_event_wire import (
        MAX_EVENT_RECORD_BYTES,
        MAX_FRAMEWORK_RECORD_BYTES,
        MAX_TARGET_RECORD_BYTES,
    )

    if type(strategy_event_count) is not int or strategy_event_count < 0:
        raise ResearchResultError("Result budget requires a non-negative Strategy event count")
    if (type(strategy_target_count) is not int
            or not 0 <= strategy_target_count <= strategy_event_count):
        raise ResearchResultError("Result budget requires a valid Strategy target count")
    if (type(strategy_framework_count) is not int
            or not 0 <= strategy_framework_count <= strategy_event_count - strategy_target_count):
        raise ResearchResultError("Result budget requires a valid Framework event count")
    return (blocks * RESULT_BUDGET_BYTE_BLOCK
            + (strategy_event_count - strategy_target_count - strategy_framework_count)
            * MAX_EVENT_RECORD_BYTES
            + strategy_target_count * MAX_TARGET_RECORD_BYTES
            + strategy_framework_count * MAX_FRAMEWORK_RECORD_BYTES)


def enforce_result_bundle_budget(
    exact_bytes: int,
    research_period_session_count: int,
    *, strategy_event_count: int = 0, strategy_target_count: int = 0,
    strategy_framework_count: int = 0,
) -> int:
    budget = result_bundle_byte_budget(
        research_period_session_count, strategy_event_count=strategy_event_count,
        strategy_target_count=strategy_target_count,
        strategy_framework_count=strategy_framework_count,
    )
    if isinstance(exact_bytes, bool) or not isinstance(exact_bytes, int) or exact_bytes < 0:
        raise ResearchResultError("Result Bundle exact bytes are invalid")
    if exact_bytes > budget:
        raise ResearchResultError("Result Bundle exceeds session-scaled byte budget")
    return exact_bytes


def result_publication_payloads(
    result: Mapping[str, object],
    *,
    research_kind: str,
    factor_observations: Sequence[Mapping[str, object]] = (),
) -> dict[str, JsonPayload | ParquetRowsPayload | StagedPayload]:
    _validate_result_values(result, research_kind=research_kind)
    if research_kind == "factor_evaluation":
        if not factor_observations:
            raise ResearchResultError("Factor Result requires daily evidence")
        builder = FactorEvidencePublication()
        rows = [dict(row) for row in factor_observations]
        for start in range(0, len(rows), RESULT_DAILY_PARTITION_SESSION_COUNT):
            part = rows[start : start + RESULT_DAILY_PARTITION_SESSION_COUNT]
            builder.add(factor_daily_payload(part), part)
        return {
            "factor_summary": JsonPayload(copy.deepcopy(result["factor_summary"])),
            **builder.finish(summary=result["factor_summary"]),
        }
    observations = result.get("strategy_daily_observations")
    if (
        not isinstance(observations, list)
        or not observations
        or any(not isinstance(row, Mapping) for row in observations)
    ):
        raise ResearchResultError("Strategy Daily Observations are invalid")
    terminal_state, positions = _split_terminal_strategy_state(result["terminal_strategy_state"])
    payloads: dict[str, JsonPayload | ParquetRowsPayload] = {
        "strategy_summary": JsonPayload(copy.deepcopy(result["strategy_summary"])),
        "terminal_strategy_state": JsonPayload(terminal_state),
    }
    payloads.update(portfolio_table_payloads(observations, positions))
    return payloads


def portfolio_table_payloads(observations, positions):
    """Partition the published account and holdings tables with the same writer contract."""
    payloads = {}
    partitions: list[dict[str, object]] = []
    for partition_index, start in enumerate(
        range(0, len(observations), RESULT_DAILY_PARTITION_SESSION_COUNT)
    ):
        rows = observations[start : start + RESULT_DAILY_PARTITION_SESSION_COUNT]
        name = f"{RESULT_DAILY_PARTITION_PREFIX}{partition_index:06d}"
        payloads[name] = ParquetRowsPayload(
            rows=tuple(dict(row) for row in rows),
            contract=STRATEGY_DAILY_OBSERVATIONS_CONTRACT,
        )
        partitions.append(
            {
                "name": name,
                "row_count": len(rows),
                "first_session": str(rows[0]["session"]),
                "last_session": str(rows[-1]["session"]),
            }
        )
    payloads["strategy_daily_observations"] = JsonPayload(
        {
            "format": "partitioned-parquet",
            "version": 1,
            "partition_session_count": RESULT_DAILY_PARTITION_SESSION_COUNT,
            "writer_contract": STRATEGY_DAILY_OBSERVATIONS_CONTRACT.descriptor(),
            "partitions": partitions,
        }
    )
    payloads.update(_terminal_position_payloads(positions))
    return payloads


def result_publication_payloads_from_staged(
    final_values: Mapping[str, object],
    partitions: Sequence[tuple[StagedPayload, int, str, str]],
    *,
    research_kind: str,
    common_partitions: Sequence[tuple[StagedPayload, int, str, str]] = (),
) -> dict[str, JsonPayload | ParquetRowsPayload | StagedPayload]:
    if research_kind == "factor_evaluation":
        if set(final_values) != FACTOR_RESULT_VALUE_NAMES or partitions:
            raise ResearchResultError("Factor Evaluation Result values are invalid")
        try:
            FactorSummaryValue.model_validate(final_values["factor_summary"])
        except ValidationError as error:
            raise ResearchResultError("Factor Evaluation Result is invalid") from error
        return {
            "factor_summary": JsonPayload(copy.deepcopy(final_values["factor_summary"])),
            **common_input_publication_payloads(common_partitions),
        }
    if research_kind != "strategy_backtest" or set(final_values) != {
        "strategy_summary",
        "terminal_strategy_state",
    }:
        raise ResearchResultError("Final Research values are incomplete")
    try:
        StrategySummaryValue.model_validate(final_values["strategy_summary"])
        TerminalStrategyStateValue.model_validate(final_values["terminal_strategy_state"])
    except ValidationError as error:
        raise ResearchResultError("Final Research values are invalid") from error
    if not partitions:
        raise ResearchResultError("Result requires staged Strategy observations")
    terminal_state, positions = _split_terminal_strategy_state(
        final_values["terminal_strategy_state"]
    )
    payloads: dict[str, JsonPayload | ParquetRowsPayload | StagedPayload] = {
        "strategy_summary": JsonPayload(copy.deepcopy(final_values["strategy_summary"])),
        "terminal_strategy_state": JsonPayload(terminal_state),
    }
    descriptors: list[dict[str, object]] = []
    prior_session: str | None = None
    for index, (payload, row_count, first_session, last_session) in enumerate(partitions):
        if (
            row_count < 1
            or row_count > RESULT_DAILY_PARTITION_SESSION_COUNT
            or first_session > last_session
            or (prior_session is not None and first_session <= prior_session)
            or payload.media_type != "application/vnd.apache.parquet"
            or payload.serialization
            != {
                "format": "canonical-parquet",
                "writer_contract": STRATEGY_DAILY_OBSERVATIONS_CONTRACT.descriptor(),
            }
        ):
            raise ResearchResultError("Staged Strategy observation partition is invalid")
        name = f"{RESULT_DAILY_PARTITION_PREFIX}{index:06d}"
        payloads[name] = payload
        descriptors.append(
            {
                "name": name,
                "row_count": row_count,
                "first_session": first_session,
                "last_session": last_session,
            }
        )
        prior_session = last_session
    payloads["strategy_daily_observations"] = JsonPayload(
        {
            "format": "partitioned-parquet",
            "version": 1,
            "partition_session_count": RESULT_DAILY_PARTITION_SESSION_COUNT,
            "writer_contract": STRATEGY_DAILY_OBSERVATIONS_CONTRACT.descriptor(),
            "partitions": descriptors,
        }
    )
    payloads.update(_terminal_position_payloads(positions))
    payloads.update(common_input_publication_payloads(common_partitions))
    return payloads


def read_result_bundle(
    bundle: VerifiedBundle,
    *,
    research_kind: str,
) -> dict[str, object]:
    if bundle.kind != "research.result":
        raise ResearchResultError("Result Bundle kind is invalid")
    if research_kind == "factor_evaluation":
        try:
            parts = factor_partition_descriptors(bundle)
            expected = FACTOR_SUMMARY_PAYLOAD_NAMES | {part["name"] for part in parts}
            if set(bundle.payloads) != expected | _common_payload_names(bundle):
                raise ValueError("Factor Result evidence inventory is incomplete")
            result = {"factor_summary": read_factor_summary_bundle(bundle)}
        except ValueError as error:
            raise ResearchResultError("Factor Result evidence is invalid") from error
        if "common_input_observations" in bundle.payloads:
            result["common_input_observations"] = _read_common_result_observations(bundle)
        return result
    if research_kind != "strategy_backtest" or not STRATEGY_RESULT_VALUE_NAMES <= set(
        bundle.payloads
    ):
        raise ResearchResultError("Strategy Backtest Result is incomplete")
    result = {
        "strategy_summary": _read_json_value(bundle, "strategy_summary"),
        "strategy_daily_observations": _read_daily_observations(bundle),
        "terminal_strategy_state": {
            **_read_terminal_strategy_state(bundle),
            "positions": _read_terminal_positions(bundle),
        },
    }
    _require_exact_strategy_payload_names(bundle)
    _validate_result_values(result, research_kind=research_kind)
    if "common_input_observations" in bundle.payloads:
        result["common_input_observations"] = _read_common_result_observations(bundle)
    return result


def read_semantic_result_section(
    publication: Publication,
    published_ref: PublishedRef,
    *,
    research_kind: str,
    section: str,
    granularity: str | None = None,
    horizon: int | None = None,
    start_session: str | None = None,
    end_session: str | None = None,
    has_common_inputs: bool = False,
    after: str | None = None,
    limit: int = 20,
) -> SemanticResultSectionRead:
    if section == "factor_periods":
        if research_kind != "factor_evaluation":
            raise ResearchResultError("Factor periods require Factor Evaluation")
        try:
            items, next_after = read_factor_period_page(
                publication, published_ref, horizon=horizon, granularity=granularity,
                after=after, limit=limit,
            )
        except ValueError as error:
            raise ResearchResultError("Factor period statistics are invalid") from error
        return SemanticResultSectionRead(value=items, next_after=next_after)
    if section == "factor_observations":
        if research_kind != "factor_evaluation":
            raise ResearchResultError("Factor observations require Factor Evaluation")
        try:
            items, next_after = read_factor_daily_page(
                publication, published_ref, horizon=horizon,
                start_session=start_session, end_session=end_session, after=after, limit=limit,
            )
        except ValueError as error:
            raise ResearchResultError("Factor observations are invalid") from error
        return SemanticResultSectionRead(value=items, next_after=next_after)
    if section == "common_input_observations":
        if not has_common_inputs:
            return SemanticResultSectionRead(value=[])
        return read_common_input_observation_page(
            publication, published_ref, after=after, limit=limit
        )
    if section == "provenance":
        bundle = publication.read_selected(published_ref, frozenset())
        _require_result_bundle_identity(bundle)
        return SemanticResultSectionRead(value=bundle.provenance)
    if section == "factor":
        if research_kind != "factor_evaluation":
            raise ResearchResultError("Factor Result section requires Factor Evaluation")
        bundle = publication.read_selected(published_ref, FACTOR_SUMMARY_PAYLOAD_NAMES)
        try:
            return SemanticResultSectionRead(value=read_factor_summary_bundle(bundle))
        except ValueError as error:
            raise ResearchResultError("Factor Result section is invalid") from error
    if research_kind != "strategy_backtest":
        raise ResearchResultError("Strategy Result section requires Strategy Backtest")
    if section == "strategy_summary":
        bundle = publication.read_selected(published_ref, frozenset({"strategy_summary"}))
        _require_result_bundle_identity(bundle)
        value = _read_json_value(bundle, "strategy_summary")
        try:
            validated = StrategySummaryValue.model_validate(value)
        except ValidationError as error:
            raise ResearchResultError("Strategy Summary section is invalid") from error
        return SemanticResultSectionRead(value=validated.model_dump(mode="json"))
    if section == "terminal_strategy_state":
        bundle = publication.read_selected(
            published_ref,
            frozenset({"terminal_strategy_state"}),
        )
        _require_result_bundle_identity(bundle)
        terminal_state = _read_terminal_strategy_state(bundle)
        return SemanticResultSectionRead(
            value={name: terminal_state[name] for name in PUBLIC_TERMINAL_STATE_KEYS}
        )
    if section == "strategy_observations":
        descriptor_bundle = publication.read_selected(
            published_ref,
            frozenset({"strategy_daily_observations"}),
        )
        _require_result_bundle_identity(descriptor_bundle)
        descriptor = _daily_observations_descriptor(descriptor_bundle)
        names = plan_bounded_result_partition_names(
            descriptor["partitions"],
            after=after,
            limit=limit,
            first_key="first_session",
            last_key="last_session",
        )
        page_bundle = publication.read_selected(
            published_ref,
            frozenset(names),
        )
        _require_result_bundle_identity(page_bundle)
        rows = _read_selected_daily_observations(page_bundle, descriptor, names)
        remaining = [row for row in rows if after is None or str(row["session"]) > after]
        selected = remaining[:limit]
        return SemanticResultSectionRead(
            value=selected,
            next_after=(str(selected[-1]["session"]) if len(remaining) > limit else None),
        )
    if section == "terminal_positions":
        descriptor_bundle = publication.read_selected(
            published_ref,
            frozenset({"terminal_positions"}),
        )
        _require_result_bundle_identity(descriptor_bundle)
        descriptor = _terminal_positions_descriptor(descriptor_bundle)
        names = plan_bounded_result_partition_names(
            descriptor["partitions"],
            after=after,
            limit=limit,
            first_key="first_instrument_id",
            last_key="last_instrument_id",
        )
        if names:
            page_bundle = publication.read_selected(published_ref, frozenset(names))
            _require_result_bundle_identity(page_bundle)
            rows = _read_selected_terminal_positions(page_bundle, descriptor, names)
        else:
            rows = []
        remaining = [row for row in rows if after is None or str(row["instrument_id"]) > after]
        selected = remaining[:limit]
        return SemanticResultSectionRead(
            value=selected,
            next_after=(str(selected[-1]["instrument_id"]) if len(remaining) > limit else None),
        )
    raise ResearchResultError("ResearchRun Result section is unsupported")


def _require_result_bundle_identity(bundle: VerifiedBundle) -> None:
    if bundle.kind != "research.result":
        raise ResearchResultError("Result Bundle kind is invalid")


def _split_terminal_strategy_state(
    value: object,
) -> tuple[dict[str, object], list[dict[str, object]]]:
    if not isinstance(value, Mapping):
        raise ResearchResultError("Terminal Strategy State is invalid")
    try:
        validated = TerminalStrategyStateValue.model_validate(value)
    except ValidationError as error:
        raise ResearchResultError("Terminal Strategy State is invalid") from error
    terminal = copy.deepcopy(dict(value))
    terminal.pop("positions")
    positions = sorted(
        (position.model_dump(mode="json") for position in validated.positions),
        key=lambda item: str(item["instrument_id"]),
    )
    instrument_ids = [str(item["instrument_id"]) for item in positions]
    if len(instrument_ids) != len(set(instrument_ids)):
        raise ResearchResultError("Terminal Strategy positions contain duplicates")
    return terminal, positions


def _terminal_position_payloads(
    positions: list[dict[str, object]],
) -> dict[str, JsonPayload | ParquetRowsPayload]:
    payloads: dict[str, JsonPayload | ParquetRowsPayload] = {}
    partitions: list[dict[str, object]] = []
    for partition_index, start in enumerate(
        range(0, len(positions), RESULT_TERMINAL_POSITION_PARTITION_COUNT)
    ):
        rows = positions[start : start + RESULT_TERMINAL_POSITION_PARTITION_COUNT]
        name = f"{RESULT_TERMINAL_POSITION_PARTITION_PREFIX}{partition_index:06d}"
        payloads[name] = ParquetRowsPayload(
            rows=tuple(rows),
            contract=TERMINAL_POSITIONS_CONTRACT,
        )
        partitions.append(
            {
                "name": name,
                "row_count": len(rows),
                "first_instrument_id": str(rows[0]["instrument_id"]),
                "last_instrument_id": str(rows[-1]["instrument_id"]),
            }
        )
    payloads["terminal_positions"] = JsonPayload(
        {
            "format": "partitioned-parquet",
            "version": 1,
            "partition_position_count": RESULT_TERMINAL_POSITION_PARTITION_COUNT,
            "writer_contract": TERMINAL_POSITIONS_CONTRACT.descriptor(),
            "partitions": partitions,
        }
    )
    return payloads


def build_result_payload(
    output: RunOutput,
    *,
    research_kind: str,
) -> dict[str, object]:
    """Project transient Kernel output into the bounded durable Result contract."""
    artifacts = output.artifacts_snapshot()
    if research_kind == "factor_evaluation":
        factor = _mapping(artifacts, "factor_evaluation")
        return {"factor_summary": _factor_summary(factor)}
    if research_kind != "strategy_backtest":
        raise ResearchResultError("Strategy Backtest Result inputs are incomplete")
    strategy = _mapping(artifacts, "strategy_backtest")
    daily = _rows(strategy, "daily")
    if not daily:
        raise ResearchResultError("Result requires a positive Research Period")
    return {
        "strategy_summary": _strategy_summary(strategy),
        "strategy_daily_observations": _strategy_daily_observations(strategy),
        "terminal_strategy_state": _terminal_strategy_state(strategy),
    }


def _factor_summary(factor: Mapping[str, object]) -> dict[str, object]:
    horizons = factor.get("horizons")
    if not isinstance(horizons, Mapping) or not horizons:
        raise ResearchResultError("Factor result must contain measured horizons")
    projected: dict[str, object] = {}
    for horizon in horizons:
        value = horizons[horizon]
        if not isinstance(value, Mapping) or not isinstance(value.get("summary"), Mapping):
            raise ResearchResultError(f"Factor horizon {horizon} is incomplete")
        daily = value.get("daily")
        if not isinstance(daily, list):
            raise ResearchResultError(f"Factor horizon {horizon} has no observations")
        summary = copy.deepcopy(dict(value["summary"]))
        ic = summary.get("ic")
        rank_ic = summary.get("rank_ic")
        if not isinstance(ic, Mapping) or not isinstance(rank_ic, Mapping):
            raise ResearchResultError(f"Factor horizon {horizon} summary is invalid")
        projected[horizon] = {
            "horizon": int(value["horizon"]),
            "alpha_checksum": str(value["alpha_checksum"]),
            "label_checksum": canonical_checksum_chain(
                {
                    "session": str(observation["session"]),
                    "sample_count": int(observation["sample_count"]),
                }
                for observation in daily
                if isinstance(observation, Mapping)
            ),
            "source_checksum": canonical_checksum_chain(daily),
            "summary": summary,
            "coverage": {
                "signal_session_count": len(daily),
                "ic_valid_session_count": int(ic["valid_session_count"]),
                "rank_ic_valid_session_count": int(rank_ic["valid_session_count"]),
                "quantile_valid_session_count": sum(
                    isinstance(observation, Mapping) and observation.get("quantile_reason") is None
                    for observation in daily
                ),
            },
        }
    return {"horizons": projected}


def _strategy_summary(
    strategy: Mapping[str, object],
) -> dict[str, object]:
    metrics = strategy.get("metrics")
    if not isinstance(metrics, Mapping):
        raise ResearchResultError("Strategy result has no metrics")
    projected = copy.deepcopy(dict(metrics))
    _remove_nested(projected, "maximum_drawdown", "series")
    _remove_nested(projected, "turnover", "events")
    _remove_nested(projected, "holdings_count", "daily")
    _remove_nested(projected, "maximum_single_name_weight", "daily")
    _remove_nested(projected, "cash_ratio", "daily")
    daily = _rows(strategy, "daily")
    entry_session = next(
        (str(row["session"]) for row in daily if row.get("rebalance") is True),
        None,
    )
    return {
        "alpha_checksum": strategy["alpha_checksum"],
        "entry_session": entry_session,
        "initial_cash_cny": str(strategy["initial_cash_cny"]),
        "source_checksum": canonical_checksum_chain(_strategy_daily_observations(strategy)),
        "metrics": projected,
    }


def _strategy_daily_observations(
    strategy: Mapping[str, object],
) -> list[dict[str, object]]:
    daily = _rows(strategy, "daily")
    rejections = _rows(strategy, "rejections")
    rejection_counts: dict[str, Counter[str]] = defaultdict(Counter)
    for rejection in rejections:
        rejection_counts[str(rejection["session"])][str(rejection["reason"])] += 1

    prior_cost = Decimal(0)
    observations: list[dict[str, object]] = []
    for row in daily:
        cumulative_cost = Decimal(str(row["cumulative_transaction_cost"]))
        session_cost = cumulative_cost - prior_cost
        prior_cost = cumulative_cost
        counts = rejection_counts[str(row["session"])]
        observations.append(
            {
                "session": str(row["session"]),
                "gross_nav": str(row["gross_nav"]),
                "net_nav": str(row["net_nav"]),
                "close_risk_nav_cny": str(row["close_risk_nav_cny"]),
                "net_cash": str(row["net_cash"]),
                "transaction_cost_cny": canonical_decimal(session_cost),
                "holdings_count": int(row["holdings_count"]),
                "maximum_single_name_weight": float(row["maximum_single_name_weight"]),
                "upper_limit_buy_rejections": counts["upper_limit_buy"],
                "lower_limit_sell_rejections": counts["lower_limit_sell"],
                "suspension_rejections": counts["suspension"],
            }
        )
    return observations


def _terminal_strategy_state(
    strategy: Mapping[str, object],
) -> dict[str, object]:
    daily = _rows(strategy, "daily")
    terminal = daily[-1]
    positions = _rows(strategy, "positions")
    turnover = strategy.get("metrics")
    rejections = _rows(strategy, "rejections")
    if not isinstance(turnover, Mapping):
        raise ResearchResultError("Strategy metric continuation is missing")
    turnover_value = turnover.get("turnover")
    if not isinstance(turnover_value, Mapping) or not isinstance(
        turnover_value.get("events"), list
    ):
        raise ResearchResultError("Strategy turnover continuation is missing")
    pending_target = copy.deepcopy(strategy["pending_target"])
    return {
        "session": str(terminal["session"]),
        "gross_cash": str(terminal["gross_cash"]),
        "net_cash": str(terminal["net_cash"]),
        "gross_nav": str(terminal["gross_nav"]),
        "net_nav": str(terminal["net_nav"]),
        "close_risk_nav_cny": str(terminal["close_risk_nav_cny"]),
        "cumulative_transaction_cost": str(terminal["cumulative_transaction_cost"]),
        "positions": [copy.deepcopy(dict(position)) for position in positions],
        "research_phase": {
            "origin_session": str(daily[0]["session"]),
            "report_session_count": len(daily),
        },
        "decision_state": copy.deepcopy(strategy["decision_state"]),
        "contract_checksum": strategy["contract_checksum"],
        "pending_target": pending_target,
        "last_daily_observation": copy.deepcopy(dict(terminal)),
        "metric_state": advance_strategy_metric_state(
            None,
            initial_cash=Decimal(str(strategy["initial_cash_cny"])),
            daily=[dict(item) for item in daily],
            turnover_events=[dict(item) for item in turnover_value["events"]],
            cumulative_cost=Decimal(str(terminal["cumulative_transaction_cost"])),
            rejections=[dict(item) for item in rejections],
        ),
    }


def _mapping(source: Mapping[str, object], name: str) -> Mapping[str, object]:
    value = source.get(name)
    if not isinstance(value, Mapping):
        raise ResearchResultError(f"Kernel output is missing {name}")
    return value


def _rows(source: Mapping[str, object], name: str) -> list[Mapping[str, object]]:
    value = source.get(name)
    if not isinstance(value, list) or any(not isinstance(item, Mapping) for item in value):
        raise ResearchResultError(f"Kernel output has invalid {name}")
    return value


def _remove_nested(value: dict[str, object], parent: str, child: str) -> None:
    nested = value.get(parent)
    if isinstance(nested, dict):
        nested.pop(child, None)


def _read_json_value(bundle: VerifiedBundle, name: str) -> object:
    payload = bundle.payloads[name]
    if payload.media_type != "application/json" or payload.serialization != {
        "format": "canonical-json",
        "version": 1,
    }:
        raise ResearchResultError(f"Result value {name} has an invalid encoding")
    try:
        return json.loads(payload.content)
    except (TypeError, ValueError) as error:
        raise ResearchResultError(f"Result value {name} is invalid JSON") from error


def _read_daily_observations(bundle: VerifiedBundle) -> list[dict[str, object]]:
    descriptor = _daily_observations_descriptor(bundle)
    names = tuple(str(value["name"]) for value in descriptor["partitions"])
    return _read_selected_daily_observations(bundle, descriptor, names)


def _daily_observations_descriptor(bundle: VerifiedBundle) -> Mapping[str, object]:
    descriptor = _read_json_value(bundle, "strategy_daily_observations")
    if not isinstance(descriptor, Mapping) or set(descriptor) != {
        "format",
        "version",
        "partition_session_count",
        "writer_contract",
        "partitions",
    }:
        raise ResearchResultError("Strategy Daily Observations descriptor is invalid")
    if descriptor != {
        **descriptor,
        "format": "partitioned-parquet",
        "version": 1,
        "partition_session_count": RESULT_DAILY_PARTITION_SESSION_COUNT,
        "writer_contract": STRATEGY_DAILY_OBSERVATIONS_CONTRACT.descriptor(),
    }:
        raise ResearchResultError("Strategy Daily Observations descriptor is invalid")
    partitions = descriptor.get("partitions")
    if not isinstance(partitions, list) or not partitions:
        raise ResearchResultError("Strategy Daily Observations partitions are invalid")
    prior_session: str | None = None
    for index, value in enumerate(partitions):
        if not isinstance(value, Mapping) or set(value) != {
            "name",
            "row_count",
            "first_session",
            "last_session",
        }:
            raise ResearchResultError("Strategy Daily Observations partition is invalid")
        expected_name = f"{RESULT_DAILY_PARTITION_PREFIX}{index:06d}"
        first = value.get("first_session")
        last = value.get("last_session")
        row_count = value.get("row_count")
        if (
            value.get("name") != expected_name
            or not isinstance(first, str)
            or not isinstance(last, str)
            or not isinstance(row_count, int)
            or isinstance(row_count, bool)
            or row_count < 1
            or row_count > RESULT_DAILY_PARTITION_SESSION_COUNT
            or first > last
            or (prior_session is not None and first <= prior_session)
        ):
            raise ResearchResultError("Strategy Daily Observations partition is invalid")
        prior_session = last
    return descriptor


def portfolio_observations(publication, ref, start, end):
    """Read at most one preceding partition to establish the first daily return."""
    descriptor = _daily_observations_descriptor(
        publication.read_selected(ref, frozenset({"strategy_daily_observations"}))
    )
    parts = descriptor["partitions"]
    for index, part in enumerate(parts):
        if end and part["first_session"] > end:
            return
        if start and index + 1 < len(parts) and parts[index + 1]["last_session"] < start:
            continue
        names = [part["name"]]
        bundle = publication.read_selected(ref, frozenset(names))
        yield from _read_selected_daily_observations(bundle, descriptor, names)


def _read_selected_daily_observations(
    bundle: VerifiedBundle,
    descriptor: Mapping[str, object],
    names: Sequence[str],
) -> list[dict[str, object]]:
    expected_serialization = {
        "format": "canonical-parquet",
        "writer_contract": STRATEGY_DAILY_OBSERVATIONS_CONTRACT.descriptor(),
    }
    selected_names = set(names)
    rows: list[dict[str, object]] = []
    for value in descriptor["partitions"]:
        expected_name = str(value["name"])
        if expected_name not in selected_names:
            continue
        payload = bundle.payloads.get(expected_name)
        if (
            payload is None
            or payload.media_type != "application/vnd.apache.parquet"
            or payload.serialization != expected_serialization
        ):
            raise ResearchResultError("Strategy Daily Observations have an invalid encoding")
        try:
            table = pq.read_table(pa.BufferReader(payload.content))
            if table.schema != STRATEGY_DAILY_OBSERVATIONS_CONTRACT.schema:
                raise ResearchResultError("Strategy Daily Observations schema is invalid")
            partition_rows = canonicalize_parquet_rows(
                table.to_pylist(),
                STRATEGY_DAILY_OBSERVATIONS_CONTRACT,
            )
        except (ArrowException, ParquetContractError, TypeError, ValueError) as error:
            raise ResearchResultError("Strategy Daily Observations are invalid") from error
        if (
            not partition_rows
            or value.get("row_count") != len(partition_rows)
            or value.get("first_session") != partition_rows[0]["session"]
            or value.get("last_session") != partition_rows[-1]["session"]
            or len(partition_rows) > RESULT_DAILY_PARTITION_SESSION_COUNT
        ):
            raise ResearchResultError("Strategy Daily Observations partition is invalid")
        rows.extend(partition_rows)
    return rows


def _read_terminal_strategy_state(bundle: VerifiedBundle) -> dict[str, object]:
    value = _read_json_value(bundle, "terminal_strategy_state")
    if not isinstance(value, Mapping) or "positions" in value:
        raise ResearchResultError("Terminal Strategy State payload is invalid")
    try:
        TerminalStrategyStateValue.model_validate({**value, "positions": []})
    except ValidationError as error:
        raise ResearchResultError("Terminal Strategy State payload is invalid") from error
    return copy.deepcopy(dict(value))


def _read_terminal_positions(bundle: VerifiedBundle) -> list[dict[str, object]]:
    descriptor = _terminal_positions_descriptor(bundle)
    names = tuple(str(value["name"]) for value in descriptor["partitions"])
    return _read_selected_terminal_positions(bundle, descriptor, names)


def _read_selected_terminal_positions(
    bundle: VerifiedBundle,
    descriptor: Mapping[str, object],
    names: Sequence[str],
) -> list[dict[str, object]]:
    rows: list[dict[str, object]] = []
    selected_names = set(names)
    expected_serialization = {
        "format": "canonical-parquet",
        "writer_contract": TERMINAL_POSITIONS_CONTRACT.descriptor(),
    }
    for value in descriptor["partitions"]:
        expected_name = str(value["name"])
        if expected_name not in selected_names:
            continue
        payload = bundle.payloads.get(expected_name)
        if (
            payload is None
            or payload.media_type != "application/vnd.apache.parquet"
            or payload.serialization != expected_serialization
        ):
            raise ResearchResultError("Terminal Strategy positions have an invalid encoding")
        try:
            table = pq.read_table(pa.BufferReader(payload.content))
            if table.schema != TERMINAL_POSITIONS_CONTRACT.schema:
                raise ResearchResultError("Terminal Strategy positions schema is invalid")
            partition_rows = canonicalize_parquet_rows(
                table.to_pylist(),
                TERMINAL_POSITIONS_CONTRACT,
            )
        except (ArrowException, ParquetContractError, TypeError, ValueError) as error:
            raise ResearchResultError("Terminal Strategy positions are invalid") from error
        if (
            not partition_rows
            or value.get("row_count") != len(partition_rows)
            or value.get("first_instrument_id") != partition_rows[0]["instrument_id"]
            or value.get("last_instrument_id") != partition_rows[-1]["instrument_id"]
            or len(partition_rows) > RESULT_TERMINAL_POSITION_PARTITION_COUNT
        ):
            raise ResearchResultError("Terminal Strategy position partition is invalid")
        rows.extend(partition_rows)
    return rows


def _terminal_positions_descriptor(bundle: VerifiedBundle) -> Mapping[str, object]:
    descriptor = _read_json_value(bundle, "terminal_positions")
    if not isinstance(descriptor, Mapping) or set(descriptor) != {
        "format",
        "version",
        "partition_position_count",
        "writer_contract",
        "partitions",
    }:
        raise ResearchResultError("Terminal Strategy positions descriptor is invalid")
    if descriptor != {
        **descriptor,
        "format": "partitioned-parquet",
        "version": 1,
        "partition_position_count": RESULT_TERMINAL_POSITION_PARTITION_COUNT,
        "writer_contract": TERMINAL_POSITIONS_CONTRACT.descriptor(),
    }:
        raise ResearchResultError("Terminal Strategy positions descriptor is invalid")
    partitions = descriptor.get("partitions")
    if not isinstance(partitions, list):
        raise ResearchResultError("Terminal Strategy position partitions are invalid")
    prior_last: str | None = None
    for index, value in enumerate(partitions):
        if not isinstance(value, Mapping) or set(value) != {
            "name",
            "row_count",
            "first_instrument_id",
            "last_instrument_id",
        }:
            raise ResearchResultError("Terminal Strategy position partition is invalid")
        expected_name = f"{RESULT_TERMINAL_POSITION_PARTITION_PREFIX}{index:06d}"
        first = value.get("first_instrument_id")
        last = value.get("last_instrument_id")
        row_count = value.get("row_count")
        if (
            value.get("name") != expected_name
            or not isinstance(first, str)
            or not isinstance(last, str)
            or not isinstance(row_count, int)
            or isinstance(row_count, bool)
            or row_count < 1
            or row_count > RESULT_TERMINAL_POSITION_PARTITION_COUNT
            or first > last
            or (prior_last is not None and first <= prior_last)
        ):
            raise ResearchResultError("Terminal Strategy position partition is invalid")
        prior_last = last
    return descriptor


def plan_bounded_result_partition_names(
    partitions: object,
    *,
    after: str | None,
    limit: int,
    first_key: str,
    last_key: str,
) -> tuple[str, ...]:
    if not isinstance(partitions, list):
        raise ResearchResultError("Result collection partitions are invalid")
    selected: list[str] = []
    available_rows = 0
    for value in partitions:
        if not isinstance(value, Mapping):
            raise ResearchResultError("Result collection partition is invalid")
        if after is not None and str(value[last_key]) <= after:
            continue
        selected.append(str(value["name"]))
        row_count = int(value["row_count"])
        if after is None or str(value[first_key]) > after:
            available_rows += row_count
        if available_rows >= limit + 1:
            break
    return tuple(selected)


def _require_exact_strategy_payload_names(bundle: VerifiedBundle) -> None:
    observation_descriptor = _read_json_value(bundle, "strategy_daily_observations")
    position_descriptor = _terminal_positions_descriptor(bundle)
    if not isinstance(observation_descriptor, Mapping):
        raise ResearchResultError("Strategy Daily Observations descriptor is invalid")
    observation_partitions = observation_descriptor.get("partitions")
    if not isinstance(observation_partitions, list):
        raise ResearchResultError("Strategy Daily Observations partitions are invalid")
    expected = set(STRATEGY_RESULT_BASE_PAYLOAD_NAMES) | _common_payload_names(bundle)
    if "research_report" in bundle.payloads:
        expected.add("research_report")
    try:
        sections = recorded_event_sections(set(bundle.payloads))
    except ValueError as error:
        raise ResearchResultError(str(error)) from error
    for section in sections:
        expected.add(section)
        expected.update(part["name"] for part in event_partition_descriptors(bundle, section))
    expected.update(str(item["name"]) for item in observation_partitions)
    expected.update(str(item["name"]) for item in position_descriptor["partitions"])
    if set(bundle.payloads) != expected:
        raise ResearchResultError("Result Bundle contains an unexpected physical payload")


def _validate_result_values(result: Mapping[str, object], *, research_kind: str) -> None:
    if research_kind == "factor_evaluation":
        if set(result) != FACTOR_RESULT_VALUE_NAMES:
            raise ResearchResultError("Factor Evaluation Result must contain only Factor Summary")
        try:
            FactorSummaryValue.model_validate(result["factor_summary"])
        except ValidationError as error:
            raise ResearchResultError(
                "Result does not match its durable schema: invalid durable type"
            ) from error
        return
    if research_kind != "strategy_backtest" or set(result) != STRATEGY_RESULT_VALUE_NAMES:
        raise ResearchResultError("Strategy Backtest Result must contain three durable values")
    try:
        StrategySummaryValue.model_validate(result["strategy_summary"])
        StrategyDailyObservationsValue.model_validate(result["strategy_daily_observations"])
        TerminalStrategyStateValue.model_validate(result["terminal_strategy_state"])
    except ValidationError as error:
        raise ResearchResultError(
            "Result does not match its durable schema: invalid durable type"
        ) from error


_COMMON_EXCLUSION_REASONS = (
    "insufficient_history",
    "invalid_current_close",
    "invalid_previous_close",
    "non_finite_return",
)
COMMON_INPUT_OBSERVATIONS_CONTRACT = ParquetWriterContract(
    name="research-result-common-input-observations",
    version=1,
    schema=pa.schema(
        [
            pa.field("session", pa.string(), nullable=False),
            pa.field("identifier", pa.string(), nullable=False),
            pa.field("industry_code", pa.string(), nullable=False),
            pa.field("value", pa.float64(), nullable=True),
            pa.field("member_count", pa.int64(), nullable=False),
            pa.field("valid_count", pa.int64(), nullable=False),
            *(pa.field(reason, pa.int64(), nullable=False) for reason in _COMMON_EXCLUSION_REASONS),
        ]
    ),
    sort_keys=("session", "identifier", "industry_code"),
)


def common_input_observation_payload(rows: Sequence[Mapping[str, object]]) -> ParquetRowsPayload:
    result = []
    identities = set()
    for row in rows:
        try:
            value = CommonInputObservation.model_validate(row)
        except ValidationError as error:
            raise ResearchResultError("Common observation evidence is invalid") from error
        identity = (value.session, value.identifier, value.industry_code)
        if identity in identities:
            raise ResearchResultError("Common observation identity is duplicated")
        identities.add(identity)
        result.append(
            {
                **value.model_dump(mode="json", exclude={"exclusions"}),
                # Empty code is the physical encoding of the whole research Universe.
                "industry_code": value.industry_code or "",
                **{reason: value.exclusions.get(reason, 0) for reason in _COMMON_EXCLUSION_REASONS},
            }
        )
    return ParquetRowsPayload(rows=tuple(result), contract=COMMON_INPUT_OBSERVATIONS_CONTRACT)


def read_common_input_observation_partition(data: bytes) -> list[dict[str, object]]:
    try:
        table = pq.read_table(pa.BufferReader(data))
    except ArrowException as error:
        raise ResearchResultError("Common observation partition is unreadable") from error
    if not table.schema.equals(COMMON_INPUT_OBSERVATIONS_CONTRACT.schema, check_metadata=False):
        raise ResearchResultError("Common observation partition schema is invalid")
    if any(table[field.name].null_count for field in table.schema if not field.nullable):
        raise ResearchResultError("Common observation partition has missing required values")
    result = []
    prior_identity: tuple[str, str, str] | None = None
    for row in table.to_pylist():
        row["industry_code"] = row["industry_code"] or None
        exclusions = {reason: row.pop(reason) for reason in _COMMON_EXCLUSION_REASONS}
        try:
            value = CommonInputObservation.model_validate(
                {
                    **row,
                    "exclusions": {reason: count for reason, count in exclusions.items() if count},
                }
            )
        except ValidationError as error:
            raise ResearchResultError("Common observation partition evidence is invalid") from error
        identity = (value.session, value.identifier, value.industry_code or "")
        if prior_identity is not None and identity <= prior_identity:
            raise ResearchResultError("Common observation partition order is invalid")
        prior_identity = identity
        result.append(value.model_dump(mode="json"))
    return result


def validate_common_chunk_observations(
    rows: Sequence[Mapping[str, object]],
    *,
    expressions: tuple[Mapping[str, object], ...],
    sessions: tuple[str, ...],
) -> None:
    from thesistrace.research_kernel.common_inputs import common_input_references

    if sessions != tuple(sorted(set(sessions))):
        raise ResearchResultError("Common observation Sessions are invalid")
    common_input_observation_payload(rows)
    expected = {
        (session, identifier, code)
        for session in sessions
        for identifier, code in common_input_references(*expressions)
    }
    actual = {(row["session"], row["identifier"], row["industry_code"]) for row in rows}
    if actual != expected:
        raise ResearchResultError("Common observations do not cover the frozen inputs and Sessions")


COMMON_INPUT_PARTITION_PREFIX = "common_input_observations.part-"


def common_input_publication_payloads(
    partitions: Sequence[tuple[StagedPayload, int, str, str]],
) -> dict[str, JsonPayload | StagedPayload]:
    if not partitions:
        return {}
    payloads: dict[str, JsonPayload | StagedPayload] = {}
    descriptors = []
    prior: str | None = None
    for index, (payload, count, first, last) in enumerate(partitions):
        if (
            type(count) is not int
            or count < 1
            or first > last
            or (prior is not None and first <= prior)
            or payload.media_type != "application/vnd.apache.parquet"
            or payload.serialization
            != {
                "format": "canonical-parquet",
                "writer_contract": COMMON_INPUT_OBSERVATIONS_CONTRACT.descriptor(),
            }
        ):
            raise ResearchResultError("Staged common observation partition is invalid")
        name = f"{COMMON_INPUT_PARTITION_PREFIX}{index:06d}"
        payloads[name] = payload
        descriptors.append(
            {"name": name, "row_count": count, "first_session": first, "last_session": last}
        )
        prior = last
    payloads["common_input_observations"] = JsonPayload(
        {
            "format": "partitioned-parquet",
            "writer_contract": COMMON_INPUT_OBSERVATIONS_CONTRACT.descriptor(),
            "partitions": descriptors,
        }
    )
    return payloads


def _common_partition_descriptors(bundle: VerifiedBundle) -> list[dict[str, object]]:
    if "common_input_observations" not in bundle.payloads:
        return []
    descriptor = _read_json_value(bundle, "common_input_observations")
    if (
        not isinstance(descriptor, dict)
        or set(descriptor) != {"format", "writer_contract", "partitions"}
        or descriptor["format"] != "partitioned-parquet"
        or descriptor["writer_contract"] != COMMON_INPUT_OBSERVATIONS_CONTRACT.descriptor()
        or not isinstance(descriptor["partitions"], list)
        or not descriptor["partitions"]
    ):
        raise ResearchResultError("Common observation descriptor is invalid")
    prior = None
    for index, part in enumerate(descriptor["partitions"]):
        if (
            not isinstance(part, dict)
            or set(part) != {"name", "row_count", "first_session", "last_session"}
            or part["name"] != f"{COMMON_INPUT_PARTITION_PREFIX}{index:06d}"
            or type(part["row_count"]) is not int
            or part["row_count"] < 1
            or not isinstance(part["first_session"], str)
            or not isinstance(part["last_session"], str)
            or part["first_session"] > part["last_session"]
            or (prior is not None and part["first_session"] <= prior)
        ):
            raise ResearchResultError("Common observation partition descriptor is invalid")
        prior = part["last_session"]
    return descriptor["partitions"]


def _common_payload_names(bundle: VerifiedBundle) -> set[str]:
    parts = _common_partition_descriptors(bundle)
    return {"common_input_observations", *(part["name"] for part in parts)} if parts else set()


def _read_common_result_observations(bundle: VerifiedBundle) -> list[dict[str, object]]:
    return _read_common_observation_partitions(bundle, _common_partition_descriptors(bundle))


def _read_common_observation_partitions(
    bundle: VerifiedBundle, parts: Sequence[Mapping[str, object]]
) -> list[dict[str, object]]:
    result = []
    for part in parts:
        payload = bundle.payloads.get(part["name"])
        if (
            payload is None
            or payload.media_type != "application/vnd.apache.parquet"
            or payload.serialization
            != {
                "format": "canonical-parquet",
                "writer_contract": COMMON_INPUT_OBSERVATIONS_CONTRACT.descriptor(),
            }
        ):
            raise ResearchResultError("Common observation partition encoding is invalid")
        rows = read_common_input_observation_partition(payload.content)
        if (
            len(rows) != part["row_count"]
            or not rows
            or rows[0]["session"] != part["first_session"]
            or rows[-1]["session"] != part["last_session"]
        ):
            raise ResearchResultError("Common observation partition bounds are invalid")
        result.extend(rows)
    return result


def read_common_input_observation_page(
    publication: Publication,
    published_ref: PublishedRef,
    *,
    after: str | None = None,
    limit: int = 20,
) -> SemanticResultSectionRead:
    """Read a row page without dropping metrics sharing the cursor's Session."""
    if type(limit) is not int or limit < 1:
        raise ResearchResultError("Common observation page limit must be positive")
    boundary = None if after is None else tuple(after.split("|"))
    if boundary is not None and (len(boundary) != 3 or not boundary[0] or not boundary[1]):
        raise ResearchResultError("Common observation cursor is invalid")
    descriptor_bundle = publication.read_selected(
        published_ref, frozenset({"common_input_observations"})
    )
    _require_result_bundle_identity(descriptor_bundle)
    parts = _common_partition_descriptors(descriptor_bundle)
    remaining: list[dict[str, object]] = []
    for part in parts:
        if boundary is not None and str(part["last_session"]) < boundary[0]:
            continue
        bundle = publication.read_selected(published_ref, frozenset({str(part["name"])}))
        _require_result_bundle_identity(bundle)
        rows = _read_common_observation_partitions(bundle, [part])
        remaining.extend(
            row for row in rows if boundary is None or _common_observation_order(row) > boundary
        )
        if len(remaining) > limit:
            break
    selected = remaining[:limit]
    return SemanticResultSectionRead(
        value=selected,
        next_after=(
            "|".join(_common_observation_order(selected[-1])) if len(remaining) > limit else None
        ),
    )


def _common_observation_order(row: Mapping[str, object]) -> tuple[str, str, str]:
    return str(row["session"]), str(row["identifier"]), str(row["industry_code"] or "")
