from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from time import perf_counter

import numpy as np
import pytest

import thesistrace.research_kernel.research_chunks as research_chunks_module
import thesistrace.research_kernel.strategy as strategy_module
from thesistrace.alpha_language import alpha_language
from thesistrace.publication import JsonPayload, ParquetRowsPayload, VerifiedBundle, VerifiedPayload
from thesistrace.publication.serialization import canonical_json_bytes, parquet_bytes
from thesistrace.research_batch.private_artifact import (
    PRIVATE_ARTIFACT_SCHEMA_VERSION,
    PrivateAlphaFactorArtifactReader,
    PrivateAlphaFactorArtifactWriter,
    PrivateAlphaFactorChunk,
)
from thesistrace.research_kernel.equivalence import equivalence_bytes
from thesistrace.research_kernel.factor import (
    evaluate_factor,
    prepare_columnar_forward_labels,
)
from thesistrace.research_kernel.kernel_run import (
    RunInput,
    StrategyRunInput,
    run_columnar_chunk,
)
from thesistrace.research_kernel.numeric import NUMERIC_CONTRACT_ID
from thesistrace.research_kernel.research_chunks import (
    AlphaFactorChunkOutcome,
    AlphaFactorExecutionBinding,
    advance_factor_state,
    empty_alpha_factor_continuation,
    empty_factor_state,
    empty_research_continuation,
    empty_strategy_continuation,
    execute_alpha_factor_chunk,
    execute_research_chunk,
    execute_strategy_chunk_from_alpha_factor_outcome,
    finalize_factor_state,
    validated_research_continuation,
)
from thesistrace.research_run.result import (
    build_result_payload,
    read_result_bundle,
    result_publication_payloads,
)
from thesistrace.research_series import ExecutionPrice, InstrumentProfile, PriceLimit


def _forward_labels(research_data):
    return prepare_columnar_forward_labels(
        research_data,
        cancellation_check=lambda: None,
    )


def _label_session(session: str, offset: float) -> dict[str, object]:
    samples = [
        {
            "instrument_id": f"instrument_{index:03d}",
            "alpha": float(index),
            "label": float(index) / 100 + offset,
        }
        for index in range(40)
    ]
    return {
        "session": session,
        "signal_session": session,
        "alpha_values": [
            {"instrument_id": row["instrument_id"], "value": row["alpha"]} for row in samples
        ],
        "alpha_coverage_loss": {},
        "entry_session": session,
        "exit_session": session,
        "samples": samples,
        "resolutions": [],
        "unavailable": {},
        "unscored_label_exclusions": {},
    }


def _labels(rows: list[dict[str, object]]) -> dict[str, object]:
    return {
        "alpha_checksum": "a" * 64,
        "report_session_count": len(rows),
        "horizons": {
            str(horizon): {
                "horizon": horizon,
                "sessions": rows,
                "checksum": f"{horizon}" * 64,
            }
            for horizon in (1, 5, 20)
        },
    }


def test_factor_observations_fold_into_chunk_invariant_bounded_aggregate_state() -> None:
    rows = [
        _label_session("2026-08-03", 0.0),
        _label_session("2026-08-04", 0.1),
        _label_session("2026-08-05", -0.2),
    ]
    uninterrupted = evaluate_factor(_labels(rows))

    state = empty_factor_state()
    state = advance_factor_state(state, _labels(rows[:2]))
    state = advance_factor_state(state, _labels(rows[2:]))
    chunked = finalize_factor_state(state, alpha_checksum="a" * 64)

    for horizon in ("1", "5", "20"):
        assert (
            chunked["horizons"][horizon]["summary"] == uninterrupted["horizons"][horizon]["summary"]
        )
        assert chunked["horizons"][horizon]["coverage"] == {
            "signal_session_count": 3,
            "ic_valid_session_count": 3,
            "rank_ic_valid_session_count": 3,
            "quantile_valid_session_count": 3,
        }
    assert "daily" not in repr(state)


def test_research_continuation_requires_the_exact_frozen_kind_shape() -> None:
    factor = empty_research_continuation("factor_evaluation")
    strategy = empty_research_continuation("strategy_backtest")

    assert (
        validated_research_continuation(
            factor,
            research_kind="factor_evaluation",
        )
        == factor
    )
    assert (
        validated_research_continuation(
            strategy,
            research_kind="strategy_backtest",
        )
        == strategy
    )

    with pytest.raises(ValueError, match="continuation is invalid"):
        validated_research_continuation(
            {**factor, "strategy_state": None},
            research_kind="factor_evaluation",
        )
    with pytest.raises(ValueError, match="continuation is invalid"):
        validated_research_continuation(
            {name: value for name, value in strategy.items() if name != "strategy_checksum"},
            research_kind="strategy_backtest",
        )


@dataclass(frozen=True)
class _ColumnarFixture:
    sessions: tuple[str, ...]
    instruments: dict[str, InstrumentProfile]
    universe_members: dict[str, tuple[str, ...]]
    industries: dict[tuple[str, str], str]
    execution_prices: dict[tuple[str, str], ExecutionPrice]
    trading_states: dict[tuple[str, str], str]
    price_limits: dict[tuple[str, str], PriceLimit]
    matrices: dict[str, np.ndarray]

    @property
    def fields(self):
        return {
            field: {(session, instrument): float(matrix[item_index, session_index])
                    for session_index, session in enumerate(self.sessions)
                    for item_index, instrument in enumerate(self.instruments)}
            for field, matrix in self.matrices.items()
        }

    @property
    def historical_universe_members(self):
        return self.universe_members

    def first_trade_times(self, session, assets):
        return {}

    def snapshot(self) -> _ColumnarFixture:
        return self

    def slice_sessions(self, sessions: tuple[str, ...]) -> _ColumnarFixture:
        positions = [self.sessions.index(session) for session in sessions]
        selected = set(sessions)
        return _ColumnarFixture(
            sessions=sessions,
            instruments=self.instruments,
            universe_members={session: self.universe_members[session] for session in sessions},
            industries={key: value for key, value in self.industries.items() if key[0] in selected},
            execution_prices={
                key: value for key, value in self.execution_prices.items() if key[0] in selected
            },
            trading_states={
                key: value for key, value in self.trading_states.items() if key[0] in selected
            },
            price_limits={
                key: value for key, value in self.price_limits.items() if key[0] in selected
            },
            matrices={name: value[:, positions] for name, value in self.matrices.items()},
        )

    def numeric_field_matrices(
        self,
        field_ids: tuple[str, ...],
        instruments: tuple[str, ...],
    ) -> dict[str, np.ndarray]:
        positions = [tuple(self.instruments).index(instrument) for instrument in instruments]
        return {field_id: self.matrices[field_id][positions] for field_id in field_ids}

    def ttm_window_matrices(
        self, field_ids: tuple[str, ...], instruments: tuple[str, ...],
    ) -> dict[str, np.ndarray]:
        return {}

    def adjusted_open_matrix(self, instruments: tuple[str, ...]) -> np.ndarray:
        return np.asarray(
            [
                [
                    float(self.execution_prices[(session, instrument_id)].adjusted_open)
                    for session in self.sessions
                ]
                for instrument_id in instruments
            ],
            dtype=np.float64,
        )

    def adjusted_open_decimal_matrix(self, instruments: tuple[str, ...]) -> np.ndarray:
        return np.asarray(
            [
                [
                    Decimal(self.execution_prices[(session, instrument_id)].adjusted_open)
                    for session in self.sessions
                ]
                for instrument_id in instruments
            ],
            dtype=object,
        )


def _minimal_alpha_factor_case(
    *,
    session_count: int = 30,
    formula: str = "rank(close)",
) -> tuple[_ColumnarFixture, RunInput]:
    sessions = tuple(f"s{index:02d}" for index in range(session_count))
    instrument_ids = tuple(f"equity:{index:03d}.SH" for index in range(40))
    instruments = {
        instrument_id: InstrumentProfile(board="main", listed_to="")
        for instrument_id in instrument_ids
    }
    execution_prices = {
        (session, instrument_id): ExecutionPrice(
            raw_open=str(10 + instrument_index + session_index / 10),
            adjusted_open=str(10 + instrument_index + session_index / 10),
        )
        for session_index, session in enumerate(sessions)
        for instrument_index, instrument_id in enumerate(instrument_ids)
    }
    fixture = _ColumnarFixture(
        sessions=sessions,
        instruments=instruments,
        universe_members={session: instrument_ids for session in sessions},
        industries={
            (session, instrument_id): f"industry:{instrument_index % 5}"
            for session in sessions
            for instrument_index, instrument_id in enumerate(instrument_ids)
        },
        execution_prices=execution_prices,
        trading_states={},
        price_limits={
            coordinate: PriceLimit(upper="100000", lower="0.01") for coordinate in execution_prices
        },
        matrices={
            "price.close.adjusted": np.asarray(
                [
                    [
                        10 + instrument_index + session_index / 10
                        for session_index in range(len(sessions))
                    ]
                    for instrument_index in range(len(instrument_ids))
                ],
                dtype=np.float64,
            )
        },
    )
    compiled = alpha_language.compile(formula)
    run_input = RunInput(
        research_data=fixture,
        alpha_expression=compiled.expression,
        field_bindings={
            field_id: identifier
            for identifier, field_id in compiled.field_ids_by_identifier.items()
        },
        effective_lookback=compiled.effective_lookback,
        universe="top300",
        neutralization="industry",
        research_kind="factor_evaluation",
        strategy=None,
        research_start_session=sessions[0],
        research_end_session=sessions[-1],
    )
    return fixture, run_input


def _alpha_factor_binding(
    run_input: RunInput,
    *,
    data_generation_id: str = "e" * 64,
    kernel_semantic_version: str = "kernel-v5",
) -> AlphaFactorExecutionBinding:
    return AlphaFactorExecutionBinding.from_run_input(
        run_input,
        data_generation_id=data_generation_id,
        numeric_execution_contract=NUMERIC_CONTRACT_ID,
        semantic_versions={
            "factor": "factor-v1",
            "strategy": "strategy-v2",
            "kernel": kernel_semantic_version,
        },
    )


def _strategy_input(
    factor_input: RunInput,
    *,
    holdings_count: int,
    selection_interval: int,
) -> RunInput:
    return RunInput(
        research_data=factor_input.research_data_snapshot(),
        alpha_expression=factor_input.alpha_expression_snapshot(),
        field_bindings=factor_input.field_bindings_snapshot(),
        effective_lookback=factor_input.alpha_execution_plan().effective_lookback,
        universe=factor_input.universe,
        neutralization=factor_input.neutralization,
        research_kind="strategy_backtest",
        strategy=StrategyRunInput(
            holdings_count=holdings_count,
            selection_interval=selection_interval,
            initial_cash_cny="10000000",
            commission_rate_all_in="0.0003",
            commission_min_cny="5",
            stamp_duty_sell_rate="0.0005",
            transfer_fee_rate="0.00001", slippage_bps="0",
        ),
        research_start_session=factor_input.research_start_session,
        research_end_session=factor_input.research_end_session,
    )


def test_strategy_chunk_has_no_factor_work_or_state(monkeypatch: pytest.MonkeyPatch) -> None:
    fixture, factor_input = _minimal_alpha_factor_case()
    strategy_input = _strategy_input(factor_input, holdings_count=5, selection_interval=5)

    def forbidden_labels(*args, **kwargs):
        raise AssertionError("Strategy chunks must not evaluate future returns")

    monkeypatch.setattr(
        research_chunks_module, "prepared_forward_factor_days_by_horizon", forbidden_labels,
    )
    result = execute_research_chunk(
        run_input=strategy_input,
        binding=_alpha_factor_binding(strategy_input),
        research_data=fixture,
        forward_labels=None,
        research_sessions=fixture.sessions,
        final_chunk=True,
        continuation=empty_research_continuation("strategy_backtest"),
        cancellation_check=lambda: None,
    )
    assert "factor_state" not in result.continuation
    assert "factor_summary" not in result.final_values
    assert result.final_values["terminal_strategy_state"]["session"] == fixture.sessions[-1]
    assert all("remaining_horizons" not in row for row in result.continuation["pending_alpha"])


def test_alpha_factor_chunk_outcome_is_bound_immutable_and_chunk_equivalent() -> None:
    fixture, factor_input = _minimal_alpha_factor_case()
    binding = _alpha_factor_binding(factor_input)
    research_sessions = fixture.sessions

    uninterrupted = execute_alpha_factor_chunk(
        run_input=factor_input,
        binding=binding,
        research_data=fixture,
        forward_labels=_forward_labels(fixture),
        research_sessions=research_sessions,
        final_chunk=True,
        continuation=empty_alpha_factor_continuation(),
        cancellation_check=lambda: None,
    )
    first = execute_alpha_factor_chunk(
        run_input=factor_input,
        binding=binding,
        research_data=(first_data := fixture.slice_sessions(research_sessions[:15])),
        forward_labels=_forward_labels(first_data),
        research_sessions=research_sessions[:15],
        final_chunk=False,
        continuation=empty_alpha_factor_continuation(),
        cancellation_check=lambda: None,
    )
    second = execute_alpha_factor_chunk(
        run_input=factor_input,
        binding=binding,
        research_data=fixture,
        forward_labels=_forward_labels(fixture),
        research_sessions=research_sessions[15:],
        final_chunk=True,
        continuation=first.continuation_snapshot(),
        cancellation_check=lambda: None,
    )

    combined_daily = sorted(
        [*first.factor_daily_observations_snapshot(), *second.factor_daily_observations_snapshot()],
        key=lambda row: (row["horizon"], row["session"]),
    )
    assert combined_daily == uninterrupted.factor_daily_observations_snapshot()
    assert len(combined_daily) == len(research_sessions) * 3
    restored = AlphaFactorChunkOutcome.from_compact_for_reuse(
        second.compact_for_reuse(), binding=binding,
    )
    assert (
        restored.factor_daily_observations_snapshot() == second.factor_daily_observations_snapshot()
    )
    exposed_daily = second.factor_daily_observations_snapshot()
    exposed_daily.clear()
    assert second.factor_daily_observations_snapshot()
    assert second.factor_summary_snapshot() == uninterrupted.factor_summary_snapshot()
    assert second.binding_snapshot() == binding.value_snapshot()
    assert second.binding_snapshot()["label_horizons"] == [1, 5, 20]
    assert second.binding_checksum == binding.checksum
    assert second.continuation_snapshot()["binding_checksum"] == binding.checksum
    assert second.completed_research_session_count == len(research_sessions)
    assert first.factor_summary_snapshot() is None

    exposed_matrix = second.alpha_matrix_snapshot()
    exposed_continuation = second.continuation_snapshot()
    exposed_matrix["sessions"] = []
    exposed_continuation["completed_research_session_count"] = 0
    assert second.alpha_matrix_snapshot()["sessions"]
    assert second.completed_research_session_count == len(research_sessions)

    strategy_input = RunInput(
        research_data=fixture,
        alpha_expression=factor_input.alpha_expression_snapshot(),
        field_bindings=factor_input.field_bindings_snapshot(),
        effective_lookback=factor_input.alpha_execution_plan().effective_lookback,
        universe=factor_input.universe,
        neutralization=factor_input.neutralization,
        research_kind="strategy_backtest",
        strategy=StrategyRunInput(
            holdings_count=5,
            selection_interval=5,
            initial_cash_cny="10000000",
            commission_rate_all_in="0.0003",
            commission_min_cny="5",
            stamp_duty_sell_rate="0.0005",
            transfer_fee_rate="0.00001", slippage_bps="0",
        ),
        research_start_session=research_sessions[0],
        research_end_session=research_sessions[-1],
    )
    assert _alpha_factor_binding(strategy_input).checksum != binding.checksum
    assert _alpha_factor_binding(strategy_input).value_snapshot()["label_horizons"] == []


def test_alpha_factor_chunk_rejects_contract_mismatch_and_non_finite_state() -> None:
    fixture, run_input = _minimal_alpha_factor_case()
    binding = _alpha_factor_binding(run_input)
    outcome = execute_alpha_factor_chunk(
        run_input=run_input,
        binding=binding,
        research_data=fixture,
        forward_labels=_forward_labels(fixture),
        research_sessions=fixture.sessions,
        final_chunk=True,
        continuation=empty_alpha_factor_continuation(),
        cancellation_check=lambda: None,
    )

    with pytest.raises(ValueError, match="binding does not match"):
        outcome.require_binding(_alpha_factor_binding(run_input, data_generation_id="f" * 64))

    changed = alpha_language.compile("-close")
    changed_input = RunInput(
        research_data=fixture,
        alpha_expression=changed.expression,
        field_bindings={
            field_id: identifier for identifier, field_id in changed.field_ids_by_identifier.items()
        },
        effective_lookback=changed.effective_lookback,
        universe=run_input.universe,
        neutralization=run_input.neutralization,
        research_kind="factor_evaluation",
        strategy=None,
        research_start_session=fixture.sessions[0],
        research_end_session=fixture.sessions[-1],
    )
    with pytest.raises(ValueError, match="binding does not match"):
        execute_alpha_factor_chunk(
            run_input=changed_input,
            binding=binding,
            research_data=fixture,
            forward_labels=_forward_labels(fixture),
            research_sessions=fixture.sessions,
            final_chunk=True,
            continuation=empty_alpha_factor_continuation(),
            cancellation_check=lambda: None,
        )

    invalid = empty_alpha_factor_continuation()
    invalid["factor_state"]["horizons"]["1"]["statistics"]["ic"]["fsum_partials"] = [float("inf")]
    with pytest.raises(ValueError, match="Alpha-and-Factor continuation is invalid"):
        execute_alpha_factor_chunk(
            run_input=run_input,
            binding=binding,
            research_data=fixture,
            forward_labels=_forward_labels(fixture),
            research_sessions=fixture.sessions,
            final_chunk=True,
            continuation=invalid,
            cancellation_check=lambda: None,
        )

    invalid_research = empty_research_continuation("factor_evaluation")
    invalid_research["factor_state"]["horizons"]["1"]["statistics"]["ic"]["fsum_partials"] = [
        float("inf")
    ]
    with pytest.raises(ValueError, match="Research Chunk continuation is invalid"):
        execute_research_chunk(
            run_input=run_input,
            binding=binding,
            research_data=fixture,
            forward_labels=_forward_labels(fixture),
            research_sessions=fixture.sessions,
            final_chunk=True,
            continuation=invalid_research,
            cancellation_check=lambda: None,
        )


def test_alpha_factor_continuation_cannot_resume_under_another_binding() -> None:
    fixture, run_input = _minimal_alpha_factor_case()
    first_binding = _alpha_factor_binding(run_input)
    first = execute_alpha_factor_chunk(
        run_input=run_input,
        binding=first_binding,
        research_data=(first_data := fixture.slice_sessions(fixture.sessions[:15])),
        forward_labels=_forward_labels(first_data),
        research_sessions=fixture.sessions[:15],
        final_chunk=False,
        continuation=empty_alpha_factor_continuation(),
        cancellation_check=lambda: None,
    )

    with pytest.raises(
        ValueError,
        match="continuation binding does not match execution",
    ):
        execute_alpha_factor_chunk(
            run_input=run_input,
            binding=_alpha_factor_binding(run_input, data_generation_id="f" * 64),
            research_data=fixture,
            forward_labels=_forward_labels(fixture),
            research_sessions=fixture.sessions[15:],
            final_chunk=True,
            continuation=first.continuation_snapshot(),
            cancellation_check=lambda: None,
        )


def test_alpha_factor_outcome_rejects_factor_summary_contract_drift(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fixture, run_input = _minimal_alpha_factor_case()
    original_finalize = research_chunks_module.finalize_factor_state

    def invalid_finalize(
        state: Mapping[str, object],
        *,
        alpha_checksum: str,
    ) -> dict[str, object]:
        summary = original_finalize(state, alpha_checksum=alpha_checksum)
        summary["horizons"]["5"]["alpha_checksum"] = "f" * 64
        return summary

    monkeypatch.setattr(
        research_chunks_module,
        "finalize_factor_state",
        invalid_finalize,
    )
    with pytest.raises(ValueError, match="Factor Summary is invalid"):
        execute_alpha_factor_chunk(
            run_input=run_input,
            binding=_alpha_factor_binding(run_input),
            research_data=fixture,
            forward_labels=_forward_labels(fixture),
            research_sessions=fixture.sessions,
            final_chunk=True,
            continuation=empty_alpha_factor_continuation(),
            cancellation_check=lambda: None,
        )


def test_alpha_factor_outcome_hot_path_has_a_performance_regression_gate(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fixture, run_input = _minimal_alpha_factor_case()
    original_serialize = research_chunks_module.canonical_json_bytes
    research_continuation_serializations = 0

    def reject_full_matrix_serialization(value: object) -> bytes:
        nonlocal research_continuation_serializations
        if isinstance(value, Mapping) and value.get("schema_version") == (
            "research-chunk-continuation-v4"
        ):
            research_continuation_serializations += 1
        if isinstance(value, Mapping) and set(value) == {
            "expression",
            "effective_lookback",
            "neutralization",
            "sessions",
            "checksum",
        }:
            raise AssertionError("Alpha Matrix was serialized on the in-process hot path")
        return original_serialize(value)

    monkeypatch.setattr(
        research_chunks_module,
        "canonical_json_bytes",
        reject_full_matrix_serialization,
    )
    started = perf_counter()
    execute_research_chunk(
        run_input=run_input,
        binding=_alpha_factor_binding(run_input),
        research_data=fixture,
        forward_labels=_forward_labels(fixture),
        research_sessions=fixture.sessions,
        final_chunk=True,
        continuation=empty_research_continuation("factor_evaluation"),
        cancellation_check=lambda: None,
    )
    assert perf_counter() - started < 1.0
    assert research_continuation_serializations == 1


def test_one_alpha_factor_outcome_produces_independent_strategy_outcomes() -> None:
    fixture, factor_input = _minimal_alpha_factor_case()
    factor_input = _strategy_input(factor_input, holdings_count=5, selection_interval=5)
    binding = _alpha_factor_binding(factor_input)
    shared = execute_alpha_factor_chunk(
        run_input=factor_input,
        binding=binding,
        research_data=fixture,
        forward_labels=None,
        research_sessions=fixture.sessions,
        final_chunk=True,
        continuation=empty_alpha_factor_continuation("strategy_backtest"),
        cancellation_check=lambda: None,
    )
    continuation_before = shared.continuation_snapshot()

    concentrated = execute_strategy_chunk_from_alpha_factor_outcome(
        run_input=_strategy_input(
            factor_input,
            holdings_count=3,
            selection_interval=2,
        ),
        binding=binding,
        alpha_factor_outcome=shared,
        research_data=fixture,
        final_chunk=True,
        continuation=empty_strategy_continuation(),
        cancellation_check=lambda: None,
    )
    diversified = execute_strategy_chunk_from_alpha_factor_outcome(
        run_input=_strategy_input(
            factor_input,
            holdings_count=12,
            selection_interval=7,
        ),
        binding=binding,
        alpha_factor_outcome=shared,
        research_data=fixture,
        final_chunk=True,
        continuation=empty_strategy_continuation(),
        cancellation_check=lambda: None,
    )

    assert shared.factor_summary_snapshot() is None
    assert shared.continuation_snapshot() == continuation_before
    assert "factor_summary" not in concentrated.final_values_snapshot()
    assert "factor_summary" not in diversified.final_values_snapshot()
    assert (
        concentrated.final_values_snapshot()["strategy_summary"]
        != (diversified.final_values_snapshot()["strategy_summary"])
    )
    assert concentrated.daily_observations_snapshot() != (diversified.daily_observations_snapshot())
    with pytest.raises(ValueError, match="does not match Strategy input"):
        concentrated.require_strategy_input(
            _strategy_input(
                factor_input,
                holdings_count=12,
                selection_interval=7,
            )
        )

    exposed = concentrated.final_values_snapshot()
    exposed["strategy_summary"]["metrics"] = {}
    assert concentrated.final_values_snapshot()["strategy_summary"]["metrics"]


def test_alpha_factor_outcome_compact_reuse_is_exact_and_binding_scoped() -> None:
    fixture, factor_input = _minimal_alpha_factor_case()
    binding = _alpha_factor_binding(factor_input)
    shared = execute_alpha_factor_chunk(
        run_input=factor_input,
        binding=binding,
        research_data=fixture,
        forward_labels=_forward_labels(fixture),
        research_sessions=fixture.sessions,
        final_chunk=True,
        continuation=empty_alpha_factor_continuation(),
        cancellation_check=lambda: None,
    )

    restored = AlphaFactorChunkOutcome.from_compact_for_reuse(
        shared.compact_for_reuse(),
        binding=binding,
    )

    assert restored.binding_snapshot() == shared.binding_snapshot()
    assert restored.continuation_snapshot() == shared.continuation_snapshot()
    assert restored.alpha_matrix_snapshot() == shared.alpha_matrix_snapshot()
    assert restored.factor_summary_snapshot() == shared.factor_summary_snapshot()
    with pytest.raises(ValueError, match="compact outcome is invalid"):
        AlphaFactorChunkOutcome.from_compact_for_reuse(
            shared.compact_for_reuse(),
            binding=_alpha_factor_binding(
                factor_input,
                data_generation_id="f" * 64,
            ),
        )


def test_private_alpha_factor_artifact_is_streamed_complete_and_batch_scoped(
    tmp_path: Path,
) -> None:
    fixture, factor_input = _minimal_alpha_factor_case()
    binding = _alpha_factor_binding(factor_input)
    shared = execute_alpha_factor_chunk(
        run_input=factor_input,
        binding=binding,
        research_data=fixture,
        forward_labels=_forward_labels(fixture),
        research_sessions=fixture.sessions,
        final_chunk=True,
        continuation=empty_alpha_factor_continuation(),
        cancellation_check=lambda: None,
    )
    path = tmp_path / "shared.alpha-factor"
    payload = shared.compact_for_reuse()
    writer = PrivateAlphaFactorArtifactWriter(
        path,
        batch_id="batch_private_artifact",
        binding=binding,
        maximum_chunk_payload_bytes=len(payload),
    )
    writer.append(
        PrivateAlphaFactorChunk(
            first_session=fixture.sessions[0],
            last_session=fixture.sessions[-1],
            outcome_payload=payload,
            completed_research_sessions=shared.completed_research_session_count,
            final=True,
        )
    )
    metadata = writer.complete(final_alpha_continuation=shared.continuation_snapshot())

    restored_binding = AlphaFactorExecutionBinding.from_value_snapshot(binding.value_snapshot())
    with PrivateAlphaFactorArtifactReader(
        path,
        expected_batch_id="batch_private_artifact",
        expected_binding=restored_binding,
        maximum_chunk_payload_bytes=len(payload),
    ) as reader:
        chunks = tuple(reader)
        final_continuation = reader.final_alpha_continuation

    assert PRIVATE_ARTIFACT_SCHEMA_VERSION == "research-batch-private-alpha-factor-v2"
    assert not path.with_name(f"{path.name}.partial").exists()
    assert metadata.sha256 == hashlib.sha256(path.read_bytes()).hexdigest()
    assert metadata.byte_size == path.stat().st_size
    assert chunks[0].outcome_payload == payload
    assert final_continuation == shared.continuation_snapshot()
    with pytest.raises(ValueError, match="artifact is invalid"):
        with PrivateAlphaFactorArtifactReader(
            path,
            expected_batch_id="batch_other",
            expected_binding=restored_binding,
            maximum_chunk_payload_bytes=len(payload),
        ) as wrong_batch:
            tuple(wrong_batch)
    corrupt = bytearray(path.read_bytes())
    corrupt[-2] = ord("0") if corrupt[-2] != ord("0") else ord("1")
    corrupt_path = tmp_path / "corrupt.alpha-factor"
    corrupt_path.write_bytes(corrupt)
    with pytest.raises(ValueError, match="artifact is invalid"):
        with PrivateAlphaFactorArtifactReader(
            corrupt_path,
            expected_batch_id="batch_private_artifact",
            expected_binding=restored_binding,
            maximum_chunk_payload_bytes=len(payload),
        ) as corrupt_reader:
            tuple(corrupt_reader)
    truncated_path = tmp_path / "truncated.alpha-factor"
    truncated_path.write_bytes(path.read_bytes()[:-1])
    with pytest.raises(ValueError, match="artifact is invalid"):
        with PrivateAlphaFactorArtifactReader(
            truncated_path,
            expected_batch_id="batch_private_artifact",
            expected_binding=restored_binding,
            maximum_chunk_payload_bytes=len(payload),
        ) as truncated_reader:
            tuple(truncated_reader)
    with pytest.raises(ValueError, match="artifact is invalid"):
        with PrivateAlphaFactorArtifactReader(
            path,
            expected_batch_id="batch_private_artifact",
            expected_binding=_alpha_factor_binding(
                factor_input,
                data_generation_id="f" * 64,
            ),
            maximum_chunk_payload_bytes=len(payload),
        ) as wrong_binding:
            tuple(wrong_binding)
    with pytest.raises(ValueError, match="artifact is invalid"):
        with PrivateAlphaFactorArtifactReader(
            path,
            expected_batch_id="batch_private_artifact",
            expected_binding=restored_binding,
            maximum_chunk_payload_bytes=len(payload) - 1,
        ) as oversized_frame:
            tuple(oversized_frame)


def test_strategy_consumer_rejects_incompatible_shared_outcome_binding() -> None:
    fixture, factor_input = _minimal_alpha_factor_case()
    factor_input = _strategy_input(factor_input, holdings_count=5, selection_interval=5)
    binding = _alpha_factor_binding(factor_input)
    shared = execute_alpha_factor_chunk(
        run_input=factor_input,
        binding=binding,
        research_data=fixture,
        forward_labels=None,
        research_sessions=fixture.sessions,
        final_chunk=True,
        continuation=empty_alpha_factor_continuation("strategy_backtest"),
        cancellation_check=lambda: None,
    )
    strategy_input = _strategy_input(
        factor_input,
        holdings_count=5,
        selection_interval=5,
    )

    with pytest.raises(ValueError, match="binding does not match expected contract"):
        execute_strategy_chunk_from_alpha_factor_outcome(
            run_input=strategy_input,
            binding=_alpha_factor_binding(
                factor_input,
                data_generation_id="f" * 64,
            ),
            alpha_factor_outcome=shared,
            research_data=fixture,
            final_chunk=True,
            continuation=empty_strategy_continuation(),
            cancellation_check=lambda: None,
        )

    with pytest.raises(ValueError, match="binding does not match expected contract"):
        execute_strategy_chunk_from_alpha_factor_outcome(
            run_input=strategy_input,
            binding=_alpha_factor_binding(
                factor_input,
                kernel_semantic_version="kernel-drift",
            ),
            alpha_factor_outcome=shared,
            research_data=fixture,
            final_chunk=True,
            continuation=empty_strategy_continuation(),
            cancellation_check=lambda: None,
        )

    with pytest.raises(
        ArithmeticError,
        match="Numeric Execution Contract does not match this runtime",
    ):
        AlphaFactorExecutionBinding.from_run_input(
            factor_input,
            data_generation_id="e" * 64,
            numeric_execution_contract="numeric-drift",
            semantic_versions={"kernel": "kernel-v5"},
        )

    changed = alpha_language.compile("-close")
    changed_input = RunInput(
        research_data=fixture,
        alpha_expression=changed.expression,
        field_bindings={
            field_id: identifier for identifier, field_id in changed.field_ids_by_identifier.items()
        },
        effective_lookback=changed.effective_lookback,
        universe=factor_input.universe,
        neutralization=factor_input.neutralization,
        research_kind="strategy_backtest",
        strategy=strategy_input.strategy,
        research_start_session=fixture.sessions[0],
        research_end_session=fixture.sessions[-1],
    )
    with pytest.raises(ValueError, match="binding does not match Research input"):
        execute_strategy_chunk_from_alpha_factor_outcome(
            run_input=changed_input,
            binding=binding,
            alpha_factor_outcome=shared,
            research_data=fixture,
            final_chunk=True,
            continuation=empty_strategy_continuation(),
            cancellation_check=lambda: None,
        )

    first_strategy = execute_strategy_chunk_from_alpha_factor_outcome(
        run_input=strategy_input,
        binding=binding,
        alpha_factor_outcome=shared,
        research_data=fixture,
        final_chunk=False,
        continuation=empty_strategy_continuation(),
        cancellation_check=lambda: None,
    )
    strategy_continuation = first_strategy.continuation_snapshot()
    with pytest.raises(
        ValueError,
        match="Strategy continuation does not match execution input",
    ):
        execute_strategy_chunk_from_alpha_factor_outcome(
            run_input=_strategy_input(
                factor_input,
                holdings_count=12,
                selection_interval=7,
            ),
            binding=binding,
            alpha_factor_outcome=shared,
            research_data=fixture,
            final_chunk=True,
            continuation=strategy_continuation,
            cancellation_check=lambda: None,
        )

    next_binding = _alpha_factor_binding(
        factor_input,
        data_generation_id="f" * 64,
    )
    next_shared = execute_alpha_factor_chunk(
        run_input=factor_input,
        binding=next_binding,
        research_data=fixture,
        forward_labels=None,
        research_sessions=fixture.sessions,
        final_chunk=True,
        continuation=empty_alpha_factor_continuation("strategy_backtest"),
        cancellation_check=lambda: None,
    )
    with pytest.raises(
        ValueError,
        match="Strategy continuation does not match execution input",
    ):
        execute_strategy_chunk_from_alpha_factor_outcome(
            run_input=strategy_input,
            binding=next_binding,
            alpha_factor_outcome=next_shared,
            research_data=fixture,
            final_chunk=True,
            continuation=strategy_continuation,
            cancellation_check=lambda: None,
        )

    malformed = first_strategy.continuation_snapshot()
    malformed["strategy_state"]["metric_state"]["last_session"] = "wrong-session"
    with pytest.raises(ValueError, match="Strategy continuation is invalid"):
        execute_strategy_chunk_from_alpha_factor_outcome(
            run_input=strategy_input,
            binding=binding,
            alpha_factor_outcome=shared,
            research_data=fixture,
            final_chunk=True,
            continuation=malformed,
            cancellation_check=lambda: None,
        )

    for invalid_close_nav in (None, "NaN", "not-a-number"):
        malformed = first_strategy.continuation_snapshot()
        daily = malformed["strategy_state"]["daily"][0]
        if invalid_close_nav is None:
            del daily["close_risk_nav_cny"]
        else:
            daily["close_risk_nav_cny"] = invalid_close_nav
        with pytest.raises(ValueError, match="Strategy continuation is invalid"):
            execute_strategy_chunk_from_alpha_factor_outcome(
                run_input=strategy_input, binding=binding, alpha_factor_outcome=shared,
                research_data=fixture, final_chunk=True, continuation=malformed,
                cancellation_check=lambda: None,
            )


def test_repeated_strategy_consumption_has_a_shared_stage_performance_gate(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fixture, factor_input = _minimal_alpha_factor_case(session_count=80)
    factor_input = _strategy_input(factor_input, holdings_count=5, selection_interval=5)
    binding = _alpha_factor_binding(factor_input)
    shared = execute_alpha_factor_chunk(
        run_input=factor_input,
        binding=binding,
        research_data=fixture,
        forward_labels=None,
        research_sessions=fixture.sessions,
        final_chunk=True,
        continuation=empty_alpha_factor_continuation("strategy_backtest"),
        cancellation_check=lambda: None,
    )
    original_serialize = research_chunks_module.canonical_json_bytes
    original_strategy_serialize = strategy_module.canonical_json_bytes
    strategy_serialization_sizes: list[int] = []

    def reject_shared_recalculation(*args: object, **kwargs: object) -> object:
        raise AssertionError("Strategy consumer recomputed the shared Alpha/Factor stage")

    def reject_shared_serialization(value: object) -> bytes:
        if isinstance(value, Mapping) and (
            set(value)
            == {
                "expression",
                "effective_lookback",
                "neutralization",
                "sessions",
                "checksum",
            }
            or set(value) == {"horizons"}
        ):
            raise AssertionError("Strategy consumer serialized a shared calculation payload")
        return original_serialize(value)

    def record_strategy_serialization(value: object) -> bytes:
        encoded = original_strategy_serialize(value)
        if isinstance(value, Mapping) and "daily" in value:
            strategy_serialization_sizes.append(len(encoded))
        if isinstance(value, Mapping) and set(value) == {"session", "values"}:
            # Only the selected decision may be encoded, never the shared cross-section.
            assert len(value["values"]) <= holdings_count
        return encoded

    monkeypatch.setattr(
        research_chunks_module,
        "evaluate_columnar_alpha_sessions",
        reject_shared_recalculation,
    )
    monkeypatch.setattr(
        research_chunks_module,
        "prepared_forward_factor_days_by_horizon",
        reject_shared_recalculation,
    )
    monkeypatch.setattr(
        research_chunks_module,
        "canonical_json_bytes",
        reject_shared_serialization,
    )
    monkeypatch.setattr(
        strategy_module,
        "canonical_json_bytes",
        record_strategy_serialization,
    )
    started = perf_counter()
    for holdings_count, selection_interval in ((3, 2), (12, 7)):
        execute_strategy_chunk_from_alpha_factor_outcome(
            run_input=_strategy_input(
                factor_input,
                holdings_count=holdings_count,
                selection_interval=selection_interval,
            ),
            binding=binding,
            alpha_factor_outcome=shared,
            research_data=fixture,
            final_chunk=True,
            continuation=empty_strategy_continuation(),
            cancellation_check=lambda: None,
        )
    assert perf_counter() - started < 1.0
    assert len(strategy_serialization_sizes) == 2
    assert all(size > 10_000 for size in strategy_serialization_sizes)


@pytest.mark.parametrize("formula", [
    "rank(ts_mean(close, 5)) + rank(revenue)",
    "if_else(close > ts_mean(close, 5) and not (revenue < 1000), rank(close), rank(revenue))",
])
@pytest.mark.parametrize("exposure", [0.0, 0.7, 1.0])
def test_chunked_composite_research_is_canonically_equal_across_real_boundaries(
    formula, exposure,
) -> None:
    sessions = tuple(f"s{index:02d}" for index in range(80))
    instruments = tuple(f"equity:{index:03d}.SH" for index in range(40))
    profiles = {
        instrument: InstrumentProfile(board="main", listed_to="") for instrument in instruments
    }
    prices = {
        (session, instrument): ExecutionPrice(
            raw_open=str(10 + instrument_index + session_index / 10),
            adjusted_open=str(10 + instrument_index + session_index / 10),
        )
        for session_index, session in enumerate(sessions)
        for instrument_index, instrument in enumerate(instruments)
    }
    close = np.asarray(
        [
            [10 + instrument_index + session_index / 10 for session_index in range(80)]
            for instrument_index in range(40)
        ],
        dtype=np.float64,
    )
    revenue = np.asarray(
        [
            [
                1000 + instrument_index * 7 + (session_index // 20) * 13
                for session_index in range(80)
            ]
            for instrument_index in range(40)
        ],
        dtype=np.float64,
    )
    for instrument_index in range(40):
        for session_index in range(80):
            # Close is also the account valuation input: missing historical
            # signal observations precede any actual holdings in this fixture.
            if session_index < 20 and (instrument_index * 3 + session_index) % 29 == 0:
                close[instrument_index, session_index] = np.nan
            if (instrument_index + session_index * 2) % 31 == 0:
                revenue[instrument_index, session_index] = np.nan
    fixture = _ColumnarFixture(
        sessions=sessions,
        instruments=profiles,
        universe_members={
            session: (
                instruments[5:]
                if session_index % 3 == 0
                else instruments[:-5]
                if session_index % 3 == 1
                else instruments
            )
            for session_index, session in enumerate(sessions)
        },
        industries={
            (session, instrument): f"industry:{instrument_index % 5}"
            for session in sessions
            for instrument_index, instrument in enumerate(instruments)
        },
        execution_prices=prices,
        trading_states={},
        price_limits={
            coordinate: PriceLimit(upper="100000", lower="0.01") for coordinate in prices
        },
        matrices={
            "price.close.adjusted": close,
            "financial.income.total_revenue.latest_fy": revenue,
        },
    )
    compiled = alpha_language.compile(formula)
    run_input = RunInput(
        research_data=fixture,
        alpha_expression=compiled.expression,
        field_bindings={
            field_id: identifier
            for identifier, field_id in compiled.field_ids_by_identifier.items()
        },
        effective_lookback=compiled.effective_lookback,
        universe="top300",
        neutralization="industry",
        research_kind="strategy_backtest",
        strategy=StrategyRunInput(
            holdings_count=5,
            selection_interval=5,
            initial_cash_cny="100000",
            exposure_expression_json=canonical_json_bytes({"kind": "number", "value": exposure}),
            commission_rate_all_in="0.0003",
            commission_min_cny="5",
            stamp_duty_sell_rate="0.0005",
            transfer_fee_rate="0.00001", slippage_bps="0",
        ),
        research_start_session=sessions[20],
        research_end_session=sessions[-1],
    )
    research_sessions = sessions[20:]

    uninterrupted = execute_research_chunk(
        run_input=run_input,
        binding=_alpha_factor_binding(run_input),
        research_data=fixture,
        forward_labels=_forward_labels(fixture),
        research_sessions=research_sessions,
        final_chunk=True,
        continuation=empty_research_continuation("strategy_backtest"),
        cancellation_check=lambda: None,
    )
    legacy = build_result_payload(
        run_columnar_chunk(run_input, cancellation_check=lambda: None),
        research_kind="strategy_backtest",

    )
    for boundaries in (
        ((20, 40), (40, 60), (60, 80)),
        ((20, 63), (63, 80)),
        ((20, 64), (64, 80)),
    ):
        continuation = empty_research_continuation("strategy_backtest")
        chunk_results = []
        for ordinal, (start, end) in enumerate(boundaries, start=1):
            calculation = execute_research_chunk(
                run_input=run_input,
                binding=_alpha_factor_binding(run_input),
                research_data=(
                    chunk_data := fixture.slice_sessions(sessions[max(0, start - 21) : end])
                ),
                forward_labels=_forward_labels(chunk_data),
                research_sessions=sessions[start:end],
                final_chunk=ordinal == len(boundaries),
                continuation=continuation,
                cancellation_check=lambda: None,
            )
            chunk_results.append(calculation)
            continuation = calculation.continuation

        final = chunk_results[-1]
        assembled_observations = [
            observation
            for calculation in chunk_results
            for observation in calculation.strategy_daily_observations
        ]
        assert equivalence_bytes(final.final_values) == equivalence_bytes(
            uninterrupted.final_values
        )
        assert equivalence_bytes(assembled_observations) == equivalence_bytes(
            list(uninterrupted.strategy_daily_observations)
        )
        assert final.continuation["alpha_checksum"] == uninterrupted.continuation["alpha_checksum"]
        assert "alpha_checksum_state" not in final.continuation
        assert final.continuation["schema_version"] == "research-chunk-continuation-v4"
        chunked_result = _read_staged_chunk_result(
            final.final_values,
            [list(calculation.strategy_daily_observations) for calculation in chunk_results],
        )
        assert equivalence_bytes(chunked_result) == equivalence_bytes(legacy)
        strategy_state = final.continuation["strategy_state"]
        assert len(strategy_state["daily"]) == 1
        assert "factor_state" not in final.continuation

    factor_run_input = RunInput(
        research_data=fixture,
        alpha_expression=compiled.expression,
        field_bindings={
            field_id: identifier
            for identifier, field_id in compiled.field_ids_by_identifier.items()
        },
        effective_lookback=compiled.effective_lookback,
        universe="top300",
        neutralization="industry",
        research_kind="factor_evaluation",
        strategy=None,
        research_start_session=sessions[20],
        research_end_session=sessions[-1],
    )
    factor_reference = build_result_payload(
        run_columnar_chunk(factor_run_input, cancellation_check=lambda: None),
        research_kind="factor_evaluation",
    )
    factor_uninterrupted = execute_research_chunk(
        run_input=factor_run_input,
        binding=_alpha_factor_binding(factor_run_input),
        research_data=fixture,
        forward_labels=_forward_labels(fixture),
        research_sessions=research_sessions,
        final_chunk=True,
        continuation=empty_research_continuation("factor_evaluation"),
        cancellation_check=lambda: None,
    )
    for boundaries in (
        ((20, 40), (40, 60), (60, 80)),
        ((20, 63), (63, 80)),
        ((20, 64), (64, 80)),
    ):
        factor_continuation = empty_research_continuation("factor_evaluation")
        factor_results = []
        for ordinal, (start, end) in enumerate(boundaries, start=1):
            calculation = execute_research_chunk(
                run_input=factor_run_input,
                binding=_alpha_factor_binding(factor_run_input),
                research_data=(
                    chunk_data := fixture.slice_sessions(sessions[max(0, start - 21) : end])
                ),
                forward_labels=_forward_labels(chunk_data),
                research_sessions=sessions[start:end],
                final_chunk=ordinal == len(boundaries),
                continuation=factor_continuation,
                cancellation_check=lambda: None,
            )
            factor_results.append(calculation)
            factor_continuation = json.loads(canonical_json_bytes(calculation.continuation))

        factor_final = factor_results[-1]
        assert all(result.phase_seconds["strategy"] == 0.0 for result in factor_results)
        assert all(not result.strategy_daily_observations for result in factor_results)
        assert "strategy_state" not in factor_final.continuation
        assert "strategy_checksum" not in factor_final.continuation
        assert set(factor_final.final_values or {}) == {"factor_summary"}
        assert equivalence_bytes(
            (factor_final.final_values or {})["factor_summary"]
        ) == equivalence_bytes(factor_uninterrupted.final_values["factor_summary"])
        assert "factor_summary" not in uninterrupted.final_values
        for horizon in ("1", "5", "20"):
            chunked_horizon = (factor_final.final_values or {})["factor_summary"]["horizons"][
                horizon
            ]
            reference_horizon = factor_reference["factor_summary"]["horizons"][horizon]
            assert chunked_horizon["coverage"] == reference_horizon["coverage"]
            assert chunked_horizon["alpha_checksum"] == reference_horizon["alpha_checksum"]
            assert chunked_horizon["label_checksum"] == reference_horizon["label_checksum"]
            assert chunked_horizon["source_checksum"] == reference_horizon["source_checksum"]


def _read_staged_chunk_result(
    final_values: dict[str, object] | None,
    observation_partitions: list[list[dict[str, object]]],
) -> dict[str, object]:
    assert final_values is not None
    logical_result = {
        **final_values,
        "strategy_daily_observations": [
            row for partition in observation_partitions for row in partition
        ],
    }
    encoded = result_publication_payloads(
        logical_result,
        research_kind="strategy_backtest",
    )
    payloads: dict[str, VerifiedPayload] = {}
    for name, payload in encoded.items():
        if isinstance(payload, JsonPayload):
            payloads[name] = VerifiedPayload(
                media_type="application/json",
                content=canonical_json_bytes(payload.value),
                serialization={"format": "canonical-json", "version": 1},
            )
        else:
            assert isinstance(payload, ParquetRowsPayload)
            payloads[name] = VerifiedPayload(
                media_type="application/vnd.apache.parquet",
                content=parquet_bytes(payload.rows, payload.contract),
                serialization={
                    "format": "canonical-parquet",
                    "writer_contract": payload.contract.descriptor(),
                },
            )
    return read_result_bundle(
        VerifiedBundle(
            kind="research.result",
            manifest_sha256="f" * 64,
            provenance={},
            payloads=payloads,
        ),
        research_kind="strategy_backtest",
    )


def test_common_input_observations_survive_chunk_compression_and_reuse():
    fixture, run_input = _minimal_alpha_factor_case(formula="rank(close) * universe_return()")
    binding = _alpha_factor_binding(run_input)
    outcome = execute_alpha_factor_chunk(
        run_input=run_input, binding=binding, research_data=fixture,
        forward_labels=_forward_labels(fixture), research_sessions=fixture.sessions,
        final_chunk=True, continuation=empty_alpha_factor_continuation(),
        cancellation_check=lambda: None,
    )
    observations = outcome.alpha_matrix_snapshot()["sessions"][1]["common_inputs"]
    assert len(observations) == 1
    assert observations[0]["identifier"] == "universe_return"
    assert observations[0]["member_count"] == 40
    assert observations[0]["valid_count"] == 40
    assert observations[0]["exclusions"] == {}
    restored = AlphaFactorChunkOutcome.from_compact_for_reuse(
        outcome.compact_for_reuse(), binding=binding,
    )
    assert restored.alpha_matrix_snapshot() == outcome.alpha_matrix_snapshot()


def test_research_chunks_emit_common_statistics_only_for_new_sessions():
    fixture, run_input = _minimal_alpha_factor_case(formula="rank(close) * universe_return()")
    binding = _alpha_factor_binding(run_input)
    state = empty_research_continuation("factor_evaluation")
    for sessions in (fixture.sessions[:15], fixture.sessions[15:]):
        result = execute_research_chunk(
            run_input=run_input, binding=binding, research_data=fixture,
            forward_labels=_forward_labels(fixture), research_sessions=sessions,
            final_chunk=sessions[-1] == fixture.sessions[-1], continuation=state,
            cancellation_check=lambda: None,
        )
        state = result.continuation
        assert result.holding_observations == ()  # Factor never collects Strategy holdings.
        assert tuple(row["session"] for row in result.common_input_sessions) == sessions
        assert all("values" not in row for row in result.common_input_sessions)
        assert all(
            row["common_inputs"][0]["member_count"] == 40
            for row in result.common_input_sessions
        )


@pytest.mark.parametrize('source', ['rank(close)', 'rank(close) * universe_return()'])
def test_shared_signal_artifact_keeps_strategy_exposure_evidence_private(source):
    fixture, factor_input = _minimal_alpha_factor_case(formula=source)
    sessions = fixture.sessions[1:]

    def strategy_input(exposure):
        compiled = alpha_language.compile(exposure, context='exposure')
        return RunInput(
            research_data=fixture,
            alpha_expression=factor_input.alpha_expression_snapshot(),
            field_bindings=factor_input.field_bindings_snapshot(),
            effective_lookback=max(compiled.effective_lookback, factor_input.effective_lookback),
            universe=factor_input.universe, neutralization='none',
            research_kind='strategy_backtest',
            strategy=StrategyRunInput(
                holdings_count=5, selection_interval=5, initial_cash_cny='100000',
                exposure_expression_json=canonical_json_bytes(compiled.expression),
                commission_rate_all_in='0.0003', commission_min_cny='5',
                stamp_duty_sell_rate='0.0005', transfer_fee_rate='0.00001', slippage_bps="0",
            ),
            research_start_session=sessions[0], research_end_session=sessions[-1],
        )

    baseline = strategy_input('1')
    dynamic = strategy_input('if_else(universe_return() > 0, 0.3, 0)')
    binding = _alpha_factor_binding(baseline)
    assert binding.checksum == _alpha_factor_binding(dynamic).checksum
    shared = execute_alpha_factor_chunk(
        run_input=baseline, binding=binding, research_data=fixture, forward_labels=None,
        research_sessions=sessions, final_chunk=True,
        continuation=empty_alpha_factor_continuation('strategy_backtest'),
        cancellation_check=lambda: None,
    )
    before = shared.compact_for_reuse()
    for run_input in (dynamic, baseline):
        outcome = execute_strategy_chunk_from_alpha_factor_outcome(
            run_input=run_input, binding=binding, alpha_factor_outcome=shared,
            research_data=fixture, final_chunk=True,
            continuation=empty_strategy_continuation(), cancellation_check=lambda: None,
        )
        holding_observations = outcome.holding_observations_snapshot()
        assert tuple(row['session'] for row in holding_observations) == sessions
        assert all(len(row['positions']) <= 5 for row in holding_observations)
        assert 'holding_observations' not in outcome.continuation_snapshot()['strategy_state']
        assert 'holding_observations' not in outcome.final_values_snapshot()
        expected_common = run_input is dynamic or 'universe_return' in source
        assert bool(outcome.common_input_sessions) == expected_common
        if expected_common:
            assert tuple(row['session'] for row in outcome.common_input_sessions) == sessions
            assert all(len(row['common_inputs']) == 1 for row in outcome.common_input_sessions)
        assert shared.compact_for_reuse() == before


def test_factor_daily_coverage_uses_observed_price_and_history_losses():
    from thesistrace.research_kernel.alpha import evaluate_columnar_alpha_sessions
    from thesistrace.research_kernel.factor_evidence import FactorLabels

    fixture, run_input = _minimal_alpha_factor_case(formula="rank(pct_change(close, 20))")
    close = fixture.matrices["price.close.adjusted"]
    for asset in list(fixture.instruments)[:6]:
        fixture.instruments[asset] = InstrumentProfile("main", "", fixture.sessions[1])
    close[:6, 0] = np.nan
    close[6:10, 20] = np.nan
    close[12:, 21] = np.nan
    matrix = evaluate_columnar_alpha_sessions(
        fixture, compiled_alpha=run_input.compiled_alpha_snapshot(), neutralization="none",
        cancellation_check=lambda: None, collect_score_losses=True,
    )
    first, second = matrix["sessions"][20:22]
    assert first["coverage_loss"] == {"insufficient_history": 6, "missing_price": 4}
    assert second["coverage_loss"] == {"missing_price": 28}
    labels = prepare_columnar_forward_labels(
        fixture.slice_sessions(fixture.sessions[:27]),
        rules=FactorLabels(holding_sessions=(5,)), cancellation_check=lambda: None,
    )
    days = labels.factor_days_by_horizon(
        matrix, signal_sessions_by_horizon={5: fixture.sessions[20:22]},
        cancellation_check=lambda: None,
    )["5"]
    assert [(d["alpha_candidate_count"], d["alpha_sample_count"], d["sample_count"])
            for d in days] == [(40, 30, 30), (40, 12, 0)]
    assert days[1]["unscored_label_exclusions"] == {"right_censored_by_research_period_end": 28}

def test_momentum_missing_lag_is_the_same_on_every_worker_slice():
    from thesistrace.research_kernel.alpha import evaluate_columnar_alpha_sessions

    data, inp = _minimal_alpha_factor_case(formula="rank(pct_change(close, 20))")
    data.matrices["price.close.adjusted"][0, 6:8] = np.nan
    for source in (data, data.slice_sessions(data.sessions[6:])):
        observed = evaluate_columnar_alpha_sessions(
            source, compiled_alpha=inp.compiled_alpha_snapshot(), neutralization="none",
            cancellation_check=lambda: None, collect_score_losses=True,
        )
        row = next(r for r in observed["sessions"] if r["session"] == "s27")
        assert row["coverage_loss"] == {"missing_price": 1}
        assert row["score_loss_by_asset"] == {"equity:000.SH": "missing_price"}


def test_unreferenced_midwindow_quote_does_not_explain_division_by_zero():
    from thesistrace.research_kernel.alpha import evaluate_columnar_alpha_sessions

    data, inp = _minimal_alpha_factor_case(formula="1 / pct_change(close, 20)")
    prices = data.matrices["price.close.adjusted"]
    prices[:, :] = 100
    for middle in (100, np.nan):
        prices[0, 7] = middle
        matrix = evaluate_columnar_alpha_sessions(
            data, compiled_alpha=inp.compiled_alpha_snapshot(), neutralization="none",
            cancellation_check=lambda: None, collect_score_losses=True,
        )
        losses = matrix["sessions"][20]["score_loss_by_asset"]
        assert losses["equity:000.SH"] == "missing_expression"


@pytest.mark.parametrize(("formula", "missing_day", "warmup"), [
    ("abs(close)", 3, False),
    ("lag(close, 1)", 4, True),
    ("ts_mean(close, 3)", 5, True),
])
def test_strict_price_functions_report_required_missing_input(formula, missing_day, warmup):
    from thesistrace.research_kernel.alpha import evaluate_columnar_alpha_sessions

    data, inp = _minimal_alpha_factor_case(formula=formula)
    asset = "equity:000.SH"
    data.matrices["price.close.adjusted"][0, 3] = np.nan
    rows = evaluate_columnar_alpha_sessions(
        data, compiled_alpha=inp.compiled_alpha_snapshot(), neutralization="none",
        cancellation_check=lambda: None, collect_score_losses=True,
    )["sessions"]
    assert rows[missing_day]["score_loss_by_asset"][asset] == "missing_price"
    if warmup:
        assert rows[0]["score_loss_by_asset"][asset] == "insufficient_history"
