"""Verify settlement quantities against the original publication after fill retention."""

from collections import Counter
from hashlib import sha256
from threading import Event

from thesistrace.daily_track.execution import (
    SupervisedTrackingExecutor,
    TrackingExecutionError,
    TrackingExecutionRequest,
)
from thesistrace.data.generation_store import GenerationStoreError
from thesistrace.publication.serialization import parquet_bytes
from thesistrace.research_run.execution import (
    ResearchExecutionError,
    ResearchExecutionRequest,
    SupervisedResearchExecutor,
)
from thesistrace.research_run.models import ImmutableRunInput
from thesistrace.strategy_evidence import _event_parts, strategy_event_payload


def experiment_segments(settings, original, run_id):
    immutable = ImmutableRunInput.model_validate(original)
    executor = SupervisedResearchExecutor(
        settings.data_mount, execution_memory_bytes=settings.research_execution_memory_bytes
    )
    execution = executor.execute(
        ResearchExecutionRequest(
            run_id, "verify_fills", immutable.data_admission.generation_manifest_sha256, immutable
        ),
        emit=lambda _: None,
        cancel_requested=lambda: False,
    )
    try:
        while True:
            chunk = execution.chunk
            if chunk["strategy_events"]:
                yield chunk["strategy_events"], chunk["holding_sessions"]
            if chunk["final"]:
                break
            execution.advance(cancel_requested=lambda: False)
        execution.acknowledge(cancel_requested=lambda: False)
    finally:
        execution.close()


def tracking_segments(settings, track, item, predecessor, previous_date, sessions):
    executor = SupervisedTrackingExecutor(
        settings.data_mount,
        execution_memory_bytes=settings.tracking_execution_memory_bytes,
    )
    execution = executor.execute(
        TrackingExecutionRequest(
            track_id=track["id"],
            attempt_id="verify_fills",
            data_generation_id=item["data_generation_id"],
            data_through_session=item["provenance"]["data_through_session"],
            origin=track["origin"],
            predecessor=predecessor,
            predecessor_manifest_sha256=item["predecessor_manifest_sha256"],
            continuation=None,
            current_session=previous_date,
            target_sessions=tuple(sessions),
            watchdog_grace_seconds=5,
        ),
        emit=lambda _: None,
        authority_lost=Event(),
        stop_requested=lambda: False,
    )
    try:
        yield execution.result.strategy_events, sessions
        execution.acknowledge(stop_requested=lambda: False)
    finally:
        execution.close()


def verified_buys(tx, ref, last, segments):
    # 0017 only published a child after checking it had exactly one fill with the same
    # session, asset, side and share count. Its signed rows prove that much even when
    # replay precision changes a monetary field in the corresponding fill partition.
    expected = [
        r["object_sha256"]
        for r in tx.execute(
            "SELECT logical_name,object_sha256 FROM publication.manifest_objects "
            "WHERE manifest_sha256=%s AND starts_with(logical_name, 'strategy_child_orders.part-') "
            "UNION ALL "
            "SELECT logical_name,object_sha256 FROM publication.expired_payloads "
            "WHERE manifest_sha256=%s AND starts_with(logical_name, 'strategy_child_orders.part-') "
            "ORDER BY 1",
            (ref.manifest_sha256, ref.manifest_sha256),
        )
    ]
    return _verified_buy_quantities(expected, last, segments)


def _verified_buy_quantities(expected, last, segments):
    bought = Counter()
    index = 0
    try:
        for events, sessions in segments:
            for section, rows in _event_parts(events, sessions):
                if section != "strategy_child_orders":
                    continue
                part = strategy_event_payload(section, rows)
                digest = sha256(parquet_bytes(part.rows, part.contract)).hexdigest()
                if index >= len(expected) or digest != expected[index]:
                    return None
                index += 1
                for row in rows:
                    if row["session"] == last and row["side"] == "buy":
                        bought[row["instrument_id"]] += row["quantity"]
        return dict(bought) if index == len(expected) else None
    except (
        GenerationStoreError,
        ResearchExecutionError,
        TrackingExecutionError,
        ValueError,
        OSError,
    ):
        return None
    finally:
        segments.close()
