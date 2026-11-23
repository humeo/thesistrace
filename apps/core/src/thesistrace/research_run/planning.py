from __future__ import annotations

from collections.abc import Callable
from datetime import date

from thesistrace.research_kernel.capacity import (
    CHUNK_TIME_TARGET_SECONDS,
    DEFAULT_MAX_CHUNK_SESSIONS,
    DecisionMode,
    SessionCapacityError,
    plan_session_capacity,
)
from thesistrace.research_kernel.factor_evidence import DEFAULT_FACTOR_LABELS, FactorLabels
from thesistrace.research_run.models import (
    ResearchExecutionChunk,
    ResearchExecutionPlan,
)

DEFAULT_RESEARCH_EXECUTION_MEMORY_BYTES = 1536 * 1024**2


class ResearchChunkCapacityError(SessionCapacityError):
    pass


def plan_research_chunks(
    *,
    calculation_sessions: tuple[date, ...],
    research_session_offset: int,
    formula_work: int,
    node_count: int,
    field_count: int,
    maximum_universe_cardinality: int,
    effective_lookback: int,
    execution_memory_bytes: int,
    decision_mode: DecisionMode = "factor_evaluation",
    python_program_count: int = 0,
    max_chunk_sessions: int = DEFAULT_MAX_CHUNK_SESSIONS,
    factor_labels: FactorLabels = DEFAULT_FACTOR_LABELS,
    union_cardinalities: Callable[[tuple], tuple[int, ...]] | None = None,
    collect_samples: bool = False,
) -> ResearchExecutionPlan:
    if not calculation_sessions or calculation_sessions != tuple(sorted(calculation_sessions)):
        raise ValueError("Research calculation sessions must be ordered")
    if not 0 <= research_session_offset < len(calculation_sessions):
        raise ValueError("Research Period offset is outside calculation sessions")
    if type(max_chunk_sessions) is not int or max_chunk_sessions < 1:
        raise ValueError("Research Chunk maximum must be a positive integer")
    candidate = max_chunk_sessions
    while True:
        cardinality = maximum_universe_cardinality
        if union_cardinalities is not None:
            context = max(effective_lookback, factor_labels.lookahead, 2)
            windows = tuple(
                calculation_sessions[max(0, max(start, research_session_offset) - context):
                                     start + candidate]
                for start in range(0, len(calculation_sessions), candidate)
                if start + candidate > research_session_offset
            )
            cardinality = max(cardinality, *union_cardinalities(windows))
        try:
            capacity = plan_session_capacity(
                formula_work=formula_work,
                node_count=node_count,
                field_count=field_count,
                maximum_universe_cardinality=cardinality,
                effective_lookback=effective_lookback,
                execution_memory_bytes=execution_memory_bytes,
                decision_mode=decision_mode, python_program_count=python_program_count,
                max_chunk_sessions=candidate,
                factor_labels=factor_labels,
                available_sessions=len(calculation_sessions),
            )
        except SessionCapacityError as error:
            if union_cardinalities is None or candidate == 1:
                raise ResearchChunkCapacityError(
                    str(error), required_bytes=error.required_bytes
                ) from error
            candidate = max(1, candidate // 2)
            continue
        if collect_samples:
            # Every last-chunk signal, including remaining unobservable labels, is emitted.
            # Frames spool to disk, but their cumulative encoded size is independently bounded.
            size = capacity.session_count
            total = len(calculation_sessions)
            largest_frame_set = 0
            for start in range(0, total, size):
                before = max(0, start - research_session_offset)
                end = min(start + size, total)
                after = max(0, end - research_session_offset)
                resolved = 0
                for horizon in factor_labels.holding_sessions:
                    lag = factor_labels.entry_offset_sessions + horizon
                    upper = after if end == total else max(0, after - lag)
                    resolved += upper - max(0, before - lag)
                largest_frame_set = max(largest_frame_set, resolved)
            # Daily aggregate and all its stock rows share the same acknowledgement.
            encoded = largest_frame_set * (4096 + 384 * maximum_universe_cardinality)
            if encoded > execution_memory_bytes:
                if size == 1:
                    raise ResearchChunkCapacityError(
                        "Worker capacity cannot receive the detailed factor evidence at cutoff"
                    )
                candidate = max(1, size // 2)
                continue
        if union_cardinalities is None or capacity.session_count == candidate:
            break
        candidate = capacity.session_count
    chunk_session_count = capacity.session_count

    chunks: list[ResearchExecutionChunk] = []
    for ordinal, start in enumerate(
        range(0, len(calculation_sessions), chunk_session_count),
        start=1,
    ):
        selected = calculation_sessions[start : start + chunk_session_count]
        warmup_count = max(0, min(len(selected), research_session_offset - start))
        chunks.append(
            ResearchExecutionChunk(
                ordinal=ordinal,
                first_session=selected[0],
                last_session=selected[-1],
                session_count=len(selected),
                warmup_session_count=warmup_count,
                research_session_count=len(selected) - warmup_count,
            )
        )
    return ResearchExecutionPlan(
        execution_memory_bytes=execution_memory_bytes,
        chunk_time_target_seconds=CHUNK_TIME_TARGET_SECONDS,
        chunk_session_count=chunk_session_count,
        time_target_exceeded=capacity.time_target_exceeded,
        estimated_peak_bytes=capacity.estimated_peak_bytes,
        estimated_chunk_work=capacity.estimated_work,
        maximum_universe_cardinality=cardinality,
        calculation_sessions=calculation_sessions,
        research_session_offset=research_session_offset,
        research_session_count=len(calculation_sessions) - research_session_offset,
        chunks=tuple(chunks),
    )
