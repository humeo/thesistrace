from __future__ import annotations

import fcntl
import hashlib
import json
import math
import os
from base64 import urlsafe_b64encode
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from threading import Event, Thread
from uuid import UUID, uuid4

from cryptography.fernet import Fernet, InvalidToken
from psycopg import OperationalError
from psycopg.types.json import Jsonb
from psycopg_pool import PoolTimeout

from thesistrace._paging import fit_page
from thesistrace._postgres import PostgresDatabase, PostgresTransaction
from thesistrace.data import DatasetLifecycle
from thesistrace.data.lifecycle import lock_data_lifecycle
from thesistrace.publication import (
    Publication,
    PublicationNotFoundError,
    PublicationUnavailableError,
    PublicationVerificationError,
    PublishedRef,
    StagedPayload,
)
from thesistrace.publication.serialization import canonical_json_bytes
from thesistrace.publication.service import lock_publication_mutation
from thesistrace.research_batch.execution import (
    ExecutionEvent,
    ResearchBatchChildLost,
    ResearchBatchExecutionItem,
    ResearchBatchExecutionRequest,
    SupervisedResearchBatchExecution,
    SupervisedResearchBatchExecutor,
    item_failure_error,
)
from thesistrace.research_batch.models import (
    FactorEvaluationBatchAdmissionCommand,
    FactorEvaluationBatchProgress,
    IndependentStrategyBatchAdmissionCommand,
    IndependentStrategyBatchProgress,
    ResearchBatchAdmissionAccepted,
    ResearchBatchAdmissionCommand,
    ResearchBatchAdmissionIssue,
    ResearchBatchAdmissionOutcome,
    ResearchBatchAdmissionRejectedOutcome,
    ResearchBatchAttemptSummary,
    ResearchBatchCancelCommand,
    ResearchBatchCancelOutcome,
    ResearchBatchDetail,
    ResearchBatchDiagnostic,
    ResearchBatchExecutionTiming,
    ResearchBatchItemSummary,
    ResearchBatchList,
    ResearchBatchLiveProgress,
    ResearchBatchPollingDetail,
    ResearchBatchScope,
    ResearchBatchStorageScope,
    ResearchBatchSummary,
    StrategySweepBatchAdmissionCommand,
    StrategySweepBatchProgress,
    research_batch_polling_detail,
    research_batch_retry_after_seconds,
)
from thesistrace.research_batch.planning import (
    ResearchBatchCapacityError,
    rechunk_research_execution_plan,
    validate_research_batch_capacity,
)
from thesistrace.research_batch.private_artifact import (
    PRIVATE_ARTIFACT_MEDIA_TYPE,
    PRIVATE_ARTIFACT_PUBLICATION_KIND,
    PRIVATE_ARTIFACT_SCHEMA_VERSION,
    PRIVATE_ARTIFACT_SERIALIZATION,
    validate_private_alpha_factor_artifact,
)
from thesistrace.research_folder import BATCH_RESEARCH_FOLDER_ID
from thesistrace.research_kernel.research_chunks import AlphaFactorExecutionBinding
from thesistrace.research_kernel.strategy_program_runtime import (
    StrategyProgramFailure,
    StrategyValidationUnavailable,
)
from thesistrace.research_run.evidence import ResultEvidence
from thesistrace.research_run.execution import ResearchExecutionResourceExhausted
from thesistrace.research_run.models import (
    DirectStrategyAdmissionCommand,
    FactorEvaluationAdmissionCommand,
    ResearchRunAdmissionCommand,
    StrategyBacktestAdmissionCommand,
)
from thesistrace.research_run.result import (
    RESULT_DAILY_PARTITION_SESSION_COUNT,
    STRATEGY_DAILY_OBSERVATIONS_CONTRACT,
)
from thesistrace.research_run.service import (
    SEMANTIC_VERSIONS,
    PreparedResearchRunAdmission,
    ResearchRunAdmissionRejected,
    ResearchRunExecutionClaim,
    ResearchRunService,
)
from thesistrace.researcher.quota import QuotaPolicyUnavailable
from thesistrace.researcher.scheduling import record_execution_opportunity

BATCH_ADMISSION_RETENTION_SECONDS = 15 * 60
BATCH_ATTEMPT_LEASE_SECONDS = 15 * 60
BATCH_ATTEMPT_HEARTBEAT_SECONDS = 30
MAX_TASK_ATTEMPTS = 3
FACTOR_TASK_INFRASTRUCTURE_FAILURE = "InfrastructureUnavailable"
FACTOR_TASK_WORKER_LOST_FAILURE = "WorkerLost"
FACTOR_TASK_RESOURCE_EXHAUSTED_FAILURE = "ResourceExhausted"
FACTOR_TASK_PERMANENT_FAILURE = "PermanentExecutionFailure"
FACTOR_TASK_INFRASTRUCTURE_PUBLIC_REASON = (
    "Research execution could not complete after automatic retries."
)
FACTOR_TASK_PERMANENT_PUBLIC_REASON = "Research execution failed."


def preserve_deleted_run_history(
    transaction: PostgresTransaction,
    researcher_id: UUID,
    run_id: str,
) -> None:
    item = transaction.execute(
        """
        SELECT outcome, run_deleted_at
        FROM research_batches.items
        WHERE researcher_id = %s AND research_run_id = %s
        FOR UPDATE
        """,
        (researcher_id, run_id),
    ).fetchone()
    if item is None:
        return
    if item["outcome"] is None:
        raise RuntimeError("Batch child Run cannot be deleted before its final outcome")
    if item["run_deleted_at"] is not None:
        raise RuntimeError("Batch child Run deletion history is already recorded")
    transaction.execute(
        """
        UPDATE research_batches.items
        SET run_deleted_at = now()
        WHERE researcher_id = %s AND research_run_id = %s
        """,
        (researcher_id, run_id),
    )


def _confirm_child_exited(value: str) -> bool:
    path = Path(value)
    if not path.is_absolute() or path.parent.name != ".batch-attempts":
        raise RuntimeError("Research Batch child control path is invalid")
    path.parent.mkdir(parents=True, exist_ok=True)
    control = path.open("a+")
    try:
        try:
            fcntl.flock(control.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return False
        path.unlink(missing_ok=True)
        return True
    finally:
        control.close()


def _starting_guard_path(child_control_path: str) -> Path:
    path = Path(child_control_path)
    if not path.is_absolute() or path.parent.name != ".batch-attempts":
        raise RuntimeError("Research Batch child control path is invalid")
    return path.with_name(f"{path.name}.starting")


class _StartingGuard:
    def __init__(self, child_control_path: str) -> None:
        self._path = _starting_guard_path(child_control_path)
        self._path.parent.mkdir(parents=True, exist_ok=True)
        self._file = self._path.open("a+")
        fcntl.flock(self._file.fileno(), fcntl.LOCK_EX)

    def release(self) -> None:
        if self._file.closed:
            return
        fcntl.flock(self._file.fileno(), fcntl.LOCK_UN)
        self._file.close()
        self._path.unlink(missing_ok=True)

    def __del__(self) -> None:
        try:
            self.release()
        except Exception:
            pass


def _confirm_starting_child_exited(child_control_path: str) -> bool:
    guard_path = _starting_guard_path(child_control_path)
    guard = guard_path.open("a+")
    try:
        try:
            fcntl.flock(guard.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return False
        guard_path.unlink(missing_ok=True)
    finally:
        guard.close()
    return _confirm_child_exited(child_control_path)


@dataclass(frozen=True)
class _ResearchBatchClaim:
    researcher_id: UUID
    batch_id: str
    batch_kind: str
    admitted_at: datetime
    attempt_id: str
    fence: int
    generation_pin_id: str
    data_generation_id: str
    items: tuple[tuple[int, str, ResearchRunExecutionClaim], ...]
    child_control_path: str
    starting_guard: _StartingGuard
    occupied_slots: int
    opportunity_sequence: int
    queue_wait_seconds: float


def _batch_failure_event(
    event: str,
    claim: _ResearchBatchClaim,
    error: Exception,
    *,
    failure_code: str,
) -> dict[str, object]:
    return {
        "event": event,
        "level": "ERROR",
        "resource_type": "ResearchBatch",
        "resource_id": claim.batch_id,
        "attempt_id": claim.attempt_id,
        "failure_code": failure_code,
        "exception_type": type(error).__name__,
    }


@dataclass(frozen=True)
class _TaskFailurePolicy:
    attempt_reason: str
    public_reason: str
    retryable: bool


class ResearchBatchAdmissionConflict(RuntimeError):
    pass


class ResearchBatchCancelConflict(RuntimeError):
    code = "BATCH_NOT_CANCELLABLE"


class ResearchBatchCancelIdempotencyConflict(ResearchBatchCancelConflict):
    code = "BATCH_CANCEL_REQUEST_CONFLICT"


class ResearchBatchCancelStateConflict(ResearchBatchCancelConflict):
    pass


class ResearchBatchTemporarilyUnavailable(RuntimeError):
    pass


class ResearchBatchInvalidCursor(ValueError):
    pass


class ResearchBatchPrivateArtifactRejected(RuntimeError):
    pass


class ResearchBatchAdmissionRejected(ValueError):
    def __init__(self, issues: list[ResearchBatchAdmissionIssue]) -> None:
        super().__init__("Research Batch admission rejected")
        self.issues = issues


class ResearchBatchService:
    def __init__(
        self,
        database: PostgresDatabase,
        *,
        research_runs: ResearchRunService,
        dataset_lifecycle: DatasetLifecycle,
        publication: Publication,
        attempt_control_directory: Path,
        execution: SupervisedResearchBatchExecutor | None = None,
        retention_seconds: float = BATCH_ADMISSION_RETENTION_SECONDS,
        lease_seconds: float = BATCH_ATTEMPT_LEASE_SECONDS,
        heartbeat_seconds: float = BATCH_ATTEMPT_HEARTBEAT_SECONDS,
    ) -> None:
        if retention_seconds <= 0 or lease_seconds <= 0 or heartbeat_seconds <= 0:
            raise ValueError("Research Batch lease durations must be positive")
        self._database = database
        self._research_runs = research_runs
        self._dataset_lifecycle = dataset_lifecycle
        self._publication = publication
        self._attempt_control_directory = attempt_control_directory.resolve()
        self._execution = execution
        self._retention_seconds = retention_seconds
        self._lease_seconds = lease_seconds
        self._heartbeat_seconds = heartbeat_seconds

    @property
    def execution_memory_bytes(self) -> int:
        return self._research_runs.execution_memory_bytes

    def process_next(
        self,
        *,
        on_claim: Callable[[str, str, Mapping[str, object]], None] | None = None,
        on_execution_event: ExecutionEvent | None = None,
    ) -> bool:
        if self._execution is None:
            raise RuntimeError("Research Batch execution is not configured")
        cancelling = self._reconcile_cancelling_batch()
        if cancelling:
            return True
        claim = self._claim_next()
        if claim is None:
            return False
        external_emit = on_execution_event or (lambda _event: None)
        claim_announced = False

        def emit(event: dict[str, object]) -> None:
            nonlocal claim_announced
            if event.get("event") == "research_batch_execution_child_exited":
                try:
                    self._record_live_execution_event(claim, event)
                except (OperationalError, PoolTimeout) as error:
                    external_emit(
                        _batch_failure_event(
                            "research_batch_child_exit_persistence_failed",
                            claim,
                            error,
                            failure_code="BATCH_CHILD_EXIT_PERSISTENCE_FAILED",
                        )
                    )
            else:
                self._record_live_execution_event(claim, event)
            if event.get("event") == "research_batch_execution_child_started":
                claim.starting_guard.release()
            if (
                event.get("event") == "research_batch_execution_child_started"
                and on_claim is not None
                and not claim_announced
            ):
                on_claim(
                    claim.batch_id,
                    claim.attempt_id,
                    {
                        "batch_kind": claim.batch_kind,
                        "claim_order": {
                            "admitted_at": claim.admitted_at.isoformat(),
                            "batch_id": claim.batch_id,
                            "pool": "batch-research",
                            "occupied_slots": claim.occupied_slots,
                            "opportunity_sequence": claim.opportunity_sequence,
                            "queue_wait_seconds": claim.queue_wait_seconds,
                        },
                        "owner_kind": "research_batch_attempt",
                        "owner_id": claim.attempt_id,
                        "item_count": len(claim.items),
                    },
                )
                claim_announced = True
            external_emit(event)

        evidence = {
            ordinal: ResultEvidence(run_claim.immutable_input)
            for ordinal, _key, run_claim in claim.items
        }
        execution: SupervisedResearchBatchExecution | None = None
        private_artifact_path: Path | None = None
        try:
            with self._maintain_claim(claim, emit), self._publication.staging():
                reuse_private_artifact = False
                if claim.batch_kind == "independent_strategies":
                    private_artifact_path = self._private_artifact_path(claim.attempt_id)
                if claim.batch_kind == "strategy_sweep":
                    private_artifact_path = self._private_artifact_path(claim.attempt_id)
                    reuse_private_artifact = self._materialize_private_artifact(
                        claim,
                        private_artifact_path,
                    )
                execution = self._execution.execute(
                    ResearchBatchExecutionRequest(
                        batch_kind=claim.batch_kind,
                        batch_id=claim.batch_id,
                        attempt_id=claim.attempt_id,
                        data_generation_id=claim.data_generation_id,
                        items=tuple(
                            ResearchBatchExecutionItem(
                                ordinal=ordinal,
                                item_key=item_key,
                                run_id=run_claim.run_id,
                                immutable_input=run_claim.immutable_input,
                            )
                            for ordinal, item_key, run_claim in claim.items
                        ),
                        private_artifact_path=private_artifact_path,
                        reuse_private_artifact=reuse_private_artifact,
                    ),
                    emit=emit,
                    cancel_requested=lambda: self._cancellation_is_pending(claim),
                )
                if execution.message.get("status") != "batch_prepared":
                    raise RuntimeError("Research Batch child did not prepare shared data")
                execution.advance("acknowledge_preparation")
                if claim.batch_kind == "strategy_sweep":
                    if execution.message.get("status") != "shared_alpha_factor_started":
                        raise RuntimeError(
                            "Strategy Sweep child did not start its shared prerequisite"
                        )
                    execution.advance("acknowledge_progress")
                    shared = execution.message
                    while shared.get("status") == "shared_alpha_factor_chunk_succeeded":
                        execution.advance("acknowledge_progress")
                        shared = execution.message
                    if shared.get("status") == "shared_alpha_factor_failed":
                        diagnostic = _message_diagnostic(shared)
                        self._fail_running_items(
                            claim,
                            item_failure_error(shared),
                            diagnostic=diagnostic,
                        )
                        self._fail_shared_alpha_factor(claim)
                        execution.advance("acknowledge_shared")
                    elif shared.get("status") == "shared_alpha_factor_succeeded":
                        self._acknowledge_private_artifact(
                            claim,
                            shared,
                            reused=reuse_private_artifact,
                        )
                        execution.advance("acknowledge_shared")
                    else:
                        raise RuntimeError(
                            "Strategy Sweep child did not complete its shared prerequisite"
                        )
                claims_by_ordinal = {
                    ordinal: (item_key, run_claim) for ordinal, item_key, run_claim in claim.items
                }
                while execution.message.get("status") != "batch_succeeded":
                    message = execution.message
                    self._validate_claim(claim)
                    ordinal = int(message.get("item_ordinal", 0))
                    selected = claims_by_ordinal.get(ordinal)
                    if selected is None:
                        raise RuntimeError("Factor Batch child returned an unknown item")
                    item_key, run_claim = selected
                    if (
                        message.get("item_key") != item_key
                        or message.get("run_id") != run_claim.run_id
                    ):
                        raise RuntimeError("Factor Batch child item identity is invalid")
                    if message.get("status") == "item_started":
                        execution.advance("acknowledge_progress")
                        continue
                    if message.get("status") in {
                        "item_factor_evidence_succeeded",
                        "item_common_input_chunk_succeeded",
                        "item_strategy_chunk_succeeded",
                    }:
                        if message.get("strategy_partition") is not None:
                            self._stage_strategy_partition(claim, message, evidence[ordinal])
                        evidence[ordinal].append_batch_chunk(
                            message, self._publication,
                            staging_authority=lambda: self._authorize_claim_staging(claim),
                        )
                        execution.advance("acknowledge_progress")
                        continue
                    if message.get("status") == "item_failed":
                        diagnostic = _message_diagnostic(message)

                        def complete_failed_item(
                            transaction: PostgresTransaction,
                            outcome: str,
                            reason: str | None,
                            *,
                            item_ordinal: int = ordinal,
                            item_diagnostic: ResearchBatchDiagnostic = diagnostic,
                        ) -> None:
                            self._complete_item_in_transaction(
                                transaction,
                                claim,
                                item_ordinal,
                                outcome,
                                reason,
                                item_diagnostic,
                            )

                        self._research_runs.fail_batch_owned_item(
                            run_claim,
                            item_failure_error(message),
                            authorize_batch=lambda transaction: (
                                self._authorize_claim_in_transaction(transaction, claim)
                            ),
                            complete_batch_item=complete_failed_item,
                        )
                        execution.advance("acknowledge_item")
                        continue
                    if message.get("status") == "item_succeeded":
                        if claim.batch_kind not in {"strategy_sweep", "independent_strategies"}:
                            raise RuntimeError("Research Batch item response Kind is invalid")
                        chunk = message.get("chunk")
                        if not isinstance(chunk, Mapping):
                            raise RuntimeError("Strategy Sweep child task is invalid")
                        evidence[ordinal].bind_strategy_partitions(self._strategy_partitions(
                            claim, item_ordinal=ordinal,
                        ))
                        self._research_runs.complete_batch_owned_strategy_item(
                            run_claim,
                            chunk,
                            evidence=evidence[ordinal],
                            authorize_batch=lambda transaction: (
                                self._authorize_claim_in_transaction(transaction, claim)
                            ),
                            complete_batch_item=(
                                lambda transaction, outcome, reason, ordinal=ordinal: (
                                    self._complete_item_in_transaction(
                                        transaction,
                                        claim,
                                        ordinal,
                                        outcome,
                                        reason,
                                        None,
                                    )
                                )
                            ),
                        )
                        execution.advance("acknowledge_item")
                        continue
                    if message.get("status") != "item_chunk_succeeded":
                        raise RuntimeError("Research Batch child response is invalid")
                    chunk = message.get("chunk")
                    if not isinstance(chunk, Mapping):
                        raise RuntimeError("Factor Batch child Chunk is invalid")
                    if chunk.get("final") is True:
                        self._research_runs.complete_batch_owned_factor_item(
                            run_claim,
                            chunk,
                            evidence=evidence[ordinal],
                            authorize_batch=lambda transaction: (
                                self._authorize_claim_in_transaction(transaction, claim)
                            ),
                            complete_batch_item=(
                                lambda transaction, outcome, reason, ordinal=ordinal: (
                                    self._complete_item_in_transaction(
                                        transaction,
                                        claim,
                                        ordinal,
                                        outcome,
                                        reason,
                                        None,
                                    )
                                )
                            ),
                        )
                        command = "acknowledge_item"
                    else:
                        command = "acknowledge_chunk"
                    execution.advance(command)
                self._validate_claim(claim)
                execution.acknowledge()
                self._finish_successful_attempt(claim)
        except Exception as error:
            claim.starting_guard.release()
            if execution is not None:
                execution.close()
            try:
                cancelled = self._finish_cancelling_claim(claim)
                starting_closed = False
                if cancelled:
                    pass
                elif starting_closed := self._finish_interrupted_starting_claim(claim, error):
                    pass
                elif claim.batch_kind == "factor_evaluation":
                    self._finish_interrupted_factor_attempt(claim, error)
                else:
                    self._finish_interrupted_strategy_attempt(claim, error)
            except Exception as cleanup_error:
                external_emit(
                    _batch_failure_event(
                        "research_batch_cleanup_failed",
                        claim,
                        cleanup_error,
                        failure_code="BATCH_CLEANUP_FAILED",
                    ),
                )
            else:
                if (
                    cancelled
                    or starting_closed
                    or claim.batch_kind
                    in {
                        "factor_evaluation",
                        "strategy_sweep",
                        "independent_strategies",
                    }
                ):
                    external_emit(
                        _batch_failure_event(
                            "research_batch_recovery_scheduled",
                            claim,
                            error,
                            failure_code="BATCH_RECOVERY_SCHEDULED",
                        )
                    )
            external_emit(
                _batch_failure_event(
                    "research_batch_execution_failed",
                    claim,
                    error,
                    failure_code="BATCH_EXECUTION_FAILED",
                )
            )
        finally:
            claim.starting_guard.release()
            if execution is not None:
                execution.close()
            self._cleanup_attempt_scratch(claim.attempt_id)
        return True

    def reconcile_attempt_files(self) -> int:
        cutoff = datetime.now(UTC) - timedelta(seconds=self._lease_seconds * 2)
        removed = 0
        self._attempt_control_directory.mkdir(parents=True, exist_ok=True)
        paths_by_attempt: dict[str, list[Path]] = {}
        for path in self._attempt_control_directory.glob("batch_attempt_*.alpha-factor.artifact*"):
            attempt_id = path.name.split(".alpha-factor.artifact", 1)[0]
            paths_by_attempt.setdefault(attempt_id, []).append(path)
        for path in self._attempt_control_directory.glob(
            "batch_attempt_*.strategy-partitions.jsonl"
        ):
            attempt_id = path.name.removesuffix(".strategy-partitions.jsonl")
            paths_by_attempt.setdefault(attempt_id, []).append(path)
        for attempt_id, paths in sorted(paths_by_attempt.items()):
            if any(datetime.fromtimestamp(path.stat().st_mtime, UTC) > cutoff for path in paths):
                continue
            with self._database.transaction() as transaction:
                lock_publication_mutation(transaction)
                active = transaction.execute(
                    """
                    SELECT 1
                    FROM research_batches.starting_claims
                    WHERE id = %s AND lease_expires_at > clock_timestamp()
                    UNION ALL
                    SELECT 1
                    FROM research_batches.attempts
                    WHERE id = %s AND status = 'running' AND lease_expires_at > clock_timestamp()
                    LIMIT 1
                    """,
                    (attempt_id, attempt_id),
                ).fetchone()
                if active is not None:
                    continue
                removed += sum(path.exists() for path in paths)
                self._cleanup_attempt_scratch(attempt_id)
        return removed

    def admit(
        self,
        researcher_id: UUID,
        command: ResearchBatchAdmissionCommand,
    ) -> ResearchBatchDetail:
        outcome = self.admit_with_outcome(researcher_id, command)
        if isinstance(outcome, ResearchBatchAdmissionRejectedOutcome):
            raise ResearchBatchAdmissionRejected(outcome.issues)
        return outcome.batch

    def admit_with_outcome(
        self,
        researcher_id: UUID,
        command: ResearchBatchAdmissionCommand,
    ) -> ResearchBatchAdmissionOutcome:
        try:
            try:
                return self._admit_with_outcome(researcher_id, command)
            except ResearchBatchAdmissionRejected as error:
                return self._record_admission_rejection(
                    researcher_id,
                    command,
                    error.issues,
                )
            except ResearchRunAdmissionRejected as error:
                return self._record_admission_rejection(
                    researcher_id,
                    command,
                    [
                        ResearchBatchAdmissionIssue(
                            code=issue.code, field=issue.field, message=issue.message
                        )
                        for issue in error.issues
                    ],
                )
        except (
            OperationalError,
            PoolTimeout,
            PublicationUnavailableError,
            QuotaPolicyUnavailable,
            StrategyValidationUnavailable,
        ) as error:
            raise ResearchBatchTemporarilyUnavailable(
                "Research Batch admission is temporarily unavailable"
            ) from error

    def _admit_with_outcome(
        self,
        researcher_id: UUID,
        command: ResearchBatchAdmissionCommand,
    ) -> ResearchBatchAdmissionOutcome:
        fingerprint = _admission_fingerprint(command)
        replay = self.admission_receipt(researcher_id, command.request_id, fingerprint)
        if replay is not None:
            return replay

        _validate_unique_item_keys(command)
        dataset = self._research_runs.current_admission_dataset()
        child_commands = _child_commands(command)
        prepared: list[PreparedResearchRunAdmission] = []
        issues: list[ResearchBatchAdmissionIssue] = []
        with self._research_runs.program_validation_scope([child for _, child in child_commands]):
            for ordinal, (item_key, child_command) in enumerate(child_commands, start=1):
                try:
                    child = self._research_runs.prepare_child_admission(
                        researcher_id,
                        child_command,
                        dataset=dataset,
                    )
                except ResearchRunAdmissionRejected as error:
                    issues.extend(_child_issues(command, ordinal, item_key, error))
                else:
                    prepared.append(child)
        if issues:
            raise ResearchBatchAdmissionRejected(_deduplicated_issues(issues))
        _validate_duplicate_computation(command, prepared)
        return self.admit_prepared(
            researcher_id,
            command,
            fingerprint,
            dataset,
            [key for key, _ in child_commands],
            prepared,
        )

    def admit_prepared(
        self, researcher_id, command, fingerprint, dataset, keys, prepared, *, research_scope=None
    ):
        assert dataset is not None
        try:
            capacity = validate_research_batch_capacity(
                command.batch_kind,
                prepared,
                research_calendar=dataset.research_sessions,
                universe_member_union_cardinalities=(dataset.universe_member_union_cardinalities),
            )
        except ResearchBatchCapacityError as error:
            raise ResearchBatchAdmissionRejected(
                [
                    ResearchBatchAdmissionIssue(
                        code="RESEARCH_BATCH_EXCEEDS_WORKER_CAPACITY",
                        field="universe",
                        message=str(error),
                    )
                ]
            ) from error
        prepared = [
            replace(
                child,
                immutable_input=child.immutable_input.model_copy(
                    update={
                        "execution_plan": rechunk_research_execution_plan(
                            child.immutable_input.execution_plan,
                            chunk_session_count=capacity.session_count,
                        )
                    }
                ),
            )
            for child in prepared
        ]

        batch_id = f"batch_{uuid4().hex[:20]}"
        grants = sorted(
            {
                tuple(group)
                for item in prepared
                if item.immutable_input.research_plan is not None
                for group in item.immutable_input.research_plan.source_grants
            }
        )
        scope = _scope(prepared).model_copy(
            update={"research_scope": research_scope, "source_grants": [list(g) for g in grants]}
        )
        with self._database.transaction() as transaction:
            _lock_admission(transaction, researcher_id, command.request_id)
            receipt = _receipt(transaction, researcher_id, command.request_id)
            if receipt is not None:
                return _admission_outcome(
                    transaction,
                    receipt,
                    researcher_id=researcher_id,
                    fingerprint=fingerprint,
                    research_runs=self._research_runs,
                    replayed=True,
                )
            folder = transaction.execute(
                """
                SELECT id
                FROM research_folders.folders
                WHERE researcher_id = %s AND id = %s
                FOR KEY SHARE
                """,
                (researcher_id, BATCH_RESEARCH_FOLDER_ID),
            ).fetchone()
            if folder is None:
                raise RuntimeError("Batch Research Folder is unavailable")
            batch_row = transaction.execute(
                """
                INSERT INTO research_batches.batches (
                    researcher_id, id, batch_kind, status, scope
                ) VALUES (%s, %s, %s, 'queued', %s)
                RETURNING id, batch_kind, status, scope, created_at
                """,
                (
                    researcher_id,
                    batch_id,
                    command.batch_kind,
                    Jsonb(scope.model_dump(mode="json")),
                ),
            ).fetchone()
            assert batch_row is not None
            for ordinal, (item_key, child) in enumerate(
                zip(keys, prepared, strict=True),
                start=1,
            ):
                self._research_runs.admit_prepared_child_in_transaction(
                    transaction,
                    child,
                    execution_owner="research_batch",
                    retain_generation=False,
                )
                transaction.execute(
                    """
                    INSERT INTO research_batches.items (
                        researcher_id, batch_id, ordinal, item_key,
                        research_run_id, dependency_role
                    ) VALUES (%s, %s, %s, %s, %s, %s)
                    """,
                    (
                        researcher_id,
                        batch_id,
                        ordinal,
                        item_key,
                        child.run_id,
                        "factor" if command.batch_kind == "factor_evaluation" else "strategy",
                    ),
                )
            transaction.execute(
                """
                INSERT INTO research_batches.progress (
                    batch_id, completed_items, total_items,
                    shared_alpha_factor_status
                ) VALUES (%s, 0, %s, %s)
                """,
                (
                    batch_id,
                    len(prepared),
                    "pending" if command.batch_kind == "strategy_sweep" else None,
                ),
            )
            self._dataset_lifecycle.retain_generation_in_transaction(
                transaction,
                retention_id=f"research-batch:{batch_id}",
                generation_manifest_sha256=scope.data_generation_id,
                lease_seconds=self._retention_seconds,
            )
            outcome = _detail_in_transaction(
                transaction,
                researcher_id,
                batch_id,
                research_runs=self._research_runs,
            )
            transaction.execute(
                """
                INSERT INTO research_batches.admission_receipts (
                    researcher_id, request_id, request_fingerprint, batch_id, outcome
                ) VALUES (%s, %s, %s, %s, %s)
                """,
                (
                    researcher_id,
                    command.request_id,
                    fingerprint,
                    batch_id,
                    Jsonb({"outcome": "accepted"}),
                ),
            )
        return ResearchBatchAdmissionAccepted(
            batch=outcome,
            replayed=False,
            retry_after_seconds=research_batch_retry_after_seconds(outcome.status),
        )

    def list(
        self,
        researcher_id: UUID,
        *,
        cursor: str | None,
        limit: int,
        active_only: bool = False,
    ) -> ResearchBatchList:
        if isinstance(limit, bool) or not 1 <= limit <= 50:
            raise ValueError("List limit must be between 1 and 50")
        try:
            return self._list(researcher_id, cursor=cursor, limit=limit, active_only=active_only)
        except (OperationalError, PoolTimeout) as error:
            raise ResearchBatchTemporarilyUnavailable(
                "Research Batch listing is temporarily unavailable"
            ) from error

    def _list(
        self,
        researcher_id: UUID,
        *,
        cursor: str | None,
        limit: int,
        active_only: bool,
    ) -> ResearchBatchList:
        with self._database.transaction() as transaction:
            secret = _cursor_secret(transaction)
            cursor_created_at, cursor_id = _decode_cursor(
                cursor,
                secret=secret,
                researcher_id=researcher_id,
            )
            rows = transaction.execute(
                """
                SELECT batch.id, batch.batch_kind, batch.status, batch.scope,
                       batch.created_at, progress.completed_items,
                       progress.total_items,
                       progress.shared_alpha_factor_status,
                       timing.execution_started_at,
                       timing.execution_finished_at,
                       CURRENT_TIMESTAMP AS execution_observed_at
                FROM research_batches.batches AS batch
                JOIN research_batches.progress AS progress
                  ON progress.batch_id = batch.id
                LEFT JOIN LATERAL (
                    SELECT min(attempt.started_at) AS execution_started_at,
                           max(attempt.finished_at) AS execution_finished_at
                    FROM research_batches.attempts AS attempt
                    WHERE attempt.batch_id = batch.id
                ) AS timing ON true
                WHERE batch.researcher_id = %s
                  AND (NOT %s OR batch.status IN ('queued', 'running', 'cancelling'))
                  AND (
                    %s::timestamptz IS NULL
                    OR batch.created_at < %s::timestamptz
                    OR (
                        batch.created_at = %s::timestamptz
                        AND batch.id > %s::text
                    )
                )
                ORDER BY batch.created_at DESC, batch.id
                LIMIT %s::integer
                """,
                (
                    researcher_id,
                    active_only,
                    cursor_created_at,
                    cursor_created_at,
                    cursor_created_at,
                    cursor_id,
                    limit + 1,
                ),
            ).fetchall()
            summaries = [_summary_from_row(row) for row in rows[:limit]]
        return fit_page(
            summaries,
            lambda kept: ResearchBatchList(
                items=kept,
                next_cursor=(
                    _encode_cursor(kept[-1], secret=secret, researcher_id=researcher_id)
                    if kept and len(rows) > len(kept)
                    else None
                ),
            ),
        )

    def get(self, researcher_id: UUID, batch_id: str) -> ResearchBatchDetail | None:
        try:
            return self._get(researcher_id, batch_id)
        except (OperationalError, PoolTimeout) as error:
            raise ResearchBatchTemporarilyUnavailable(
                "Research Batch lookup is temporarily unavailable"
            ) from error

    def _get(
        self,
        researcher_id: UUID,
        batch_id: str,
    ) -> ResearchBatchDetail | None:
        with self._database.transaction() as transaction:
            exists = transaction.execute(
                """
                SELECT id
                FROM research_batches.batches
                WHERE researcher_id = %s AND id = %s
                """,
                (researcher_id, batch_id),
            ).fetchone()
            if exists is None:
                return None
            return _detail_in_transaction(
                transaction,
                researcher_id,
                batch_id,
                research_runs=self._research_runs,
            )

    def get_polling_detail(
        self,
        researcher_id: UUID,
        batch_id: str,
    ) -> ResearchBatchPollingDetail | None:
        detail = self.get(researcher_id, batch_id)
        if detail is None:
            return None
        return research_batch_polling_detail(detail)

    def cancel(
        self,
        researcher_id: UUID,
        batch_id: str,
        command: ResearchBatchCancelCommand,
    ) -> ResearchBatchDetail | None:
        outcome = self.cancel_with_outcome(researcher_id, batch_id, command)
        return None if outcome is None else outcome.batch

    def cancel_with_outcome(
        self,
        researcher_id: UUID,
        batch_id: str,
        command: ResearchBatchCancelCommand,
    ) -> ResearchBatchCancelOutcome | None:
        try:
            return self._cancel_with_outcome(researcher_id, batch_id, command)
        except (OperationalError, PoolTimeout, PublicationUnavailableError) as error:
            raise ResearchBatchTemporarilyUnavailable(
                "Research Batch cancellation is temporarily unavailable"
            ) from error

    def _cancel_with_outcome(
        self,
        researcher_id: UUID,
        batch_id: str,
        command: ResearchBatchCancelCommand,
    ) -> ResearchBatchCancelOutcome | None:
        fingerprint = _cancel_fingerprint(batch_id)
        with self._database.transaction() as transaction:
            owned = transaction.execute(
                """
                SELECT 1
                FROM research_batches.batches
                WHERE researcher_id = %s AND id = %s
                """,
                (researcher_id, batch_id),
            ).fetchone()
            if owned is None:
                return None
            transaction.execute(
                "SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))",
                (f"research_batches.request:{researcher_id}:{command.request_id}",),
            ).fetchone()
            receipt = transaction.execute(
                """
                SELECT request_fingerprint, batch_id, outcome
                FROM research_batches.cancel_receipts
                WHERE researcher_id = %s AND request_id = %s
                """,
                (researcher_id, command.request_id),
            ).fetchone()
            if receipt is not None:
                if receipt["request_fingerprint"] != fingerprint or receipt["batch_id"] != batch_id:
                    raise ResearchBatchCancelIdempotencyConflict(
                        "Research Batch Cancel request_id conflicts"
                    )
                replayed_batch = ResearchBatchDetail.model_validate(receipt["outcome"])
                return ResearchBatchCancelOutcome(
                    batch=replayed_batch,
                    replayed=True,
                    retry_after_seconds=research_batch_retry_after_seconds(replayed_batch.status),
                )

            lock_publication_mutation(transaction)
            batch = transaction.execute(
                """
                SELECT id, status, execution_fence
                FROM research_batches.batches
                WHERE researcher_id = %s AND id = %s
                FOR UPDATE
                """,
                (researcher_id, batch_id),
            ).fetchone()
            if batch is None:
                return None
            batch_status = str(batch["status"])
            if batch_status == "queued":
                transaction.execute(
                    """
                    UPDATE research_batches.batches
                    SET execution_fence = execution_fence + 1, updated_at = now()
                    WHERE id = %s AND status = 'queued'
                    """,
                    (batch_id,),
                )
                self._finish_cancelled_batch_in_transaction(transaction, batch_id)
            elif batch_status == "running":
                updated = transaction.execute(
                    """
                    UPDATE research_batches.batches
                    SET status = 'cancelling', execution_fence = execution_fence + 1,
                        updated_at = now()
                    WHERE id = %s AND status = 'running'
                      AND execution_fence = %s
                    """,
                    (batch_id, batch["execution_fence"]),
                )
                if updated.rowcount != 1:
                    raise RuntimeError("Research Batch cancellation was fenced")
            else:
                raise ResearchBatchCancelStateConflict(
                    "Research Batch state does not allow cancellation"
                )
            outcome = _detail_in_transaction(
                transaction,
                researcher_id,
                batch_id,
                research_runs=self._research_runs,
            )
            transaction.execute(
                """
                INSERT INTO research_batches.cancel_receipts (
                    researcher_id, request_id, request_fingerprint, batch_id, outcome
                ) VALUES (%s, %s, %s, %s, %s)
                """,
                (
                    researcher_id,
                    command.request_id,
                    fingerprint,
                    batch_id,
                    Jsonb(outcome.model_dump(mode="json")),
                ),
            )
            return ResearchBatchCancelOutcome(
                batch=outcome,
                replayed=False,
                retry_after_seconds=research_batch_retry_after_seconds(outcome.status),
            )

    def _cancellation_is_pending(self, claim: _ResearchBatchClaim) -> bool:
        with self._database.transaction() as transaction:
            row = transaction.execute(
                """
                SELECT status, execution_fence
                FROM research_batches.batches
                WHERE id = %s
                """,
                (claim.batch_id,),
            ).fetchone()
        return row == {
            "status": "cancelling",
            "execution_fence": claim.fence + 1,
        }

    def _finish_cancelling_claim(self, claim: _ResearchBatchClaim) -> bool:
        with self._database.transaction() as transaction:
            lock_publication_mutation(transaction)
            batch = transaction.execute(
                """
                SELECT status, execution_fence
                FROM research_batches.batches
                WHERE id = %s
                FOR UPDATE
                """,
                (claim.batch_id,),
            ).fetchone()
            if batch != {
                "status": "cancelling",
                "execution_fence": claim.fence + 1,
            }:
                return False
            child = transaction.execute(
                """
                SELECT child_control_path, 'active' AS claim_phase
                FROM research_batches.attempts
                WHERE id = %s AND batch_id = %s AND fence = %s
                  AND status = 'running'
                UNION ALL
                SELECT child_control_path, 'starting' AS claim_phase
                FROM research_batches.starting_claims
                WHERE id = %s AND batch_id = %s AND fence = %s
                """,
                (
                    claim.attempt_id,
                    claim.batch_id,
                    claim.fence,
                    claim.attempt_id,
                    claim.batch_id,
                    claim.fence,
                ),
            ).fetchone()
            child_exited = (
                _confirm_starting_child_exited(str(child["child_control_path"]))
                if child is not None and child["claim_phase"] == "starting"
                else child is not None and _confirm_child_exited(str(child["child_control_path"]))
            )
            if not child_exited:
                raise RuntimeError("Cancelled Research Batch child exit is not confirmed")
            self._finish_cancelled_batch_in_transaction(transaction, claim.batch_id)
        return True

    def _reconcile_cancelling_batch(self) -> bool | None:
        with self._database.transaction() as transaction:
            lock_publication_mutation(transaction)
            batch = transaction.execute(
                """
                SELECT id
                FROM research_batches.batches
                WHERE status = 'cancelling'
                ORDER BY created_at, id
                FOR UPDATE SKIP LOCKED
                LIMIT 1
                """
            ).fetchone()
            if batch is None:
                return None
            batch_id = str(batch["id"])
            child = transaction.execute(
                """
                SELECT child_control_path, 'active' AS claim_phase
                FROM research_batches.attempts
                WHERE batch_id = %s AND status = 'running'
                UNION ALL
                SELECT child_control_path, 'starting' AS claim_phase
                FROM research_batches.starting_claims
                WHERE batch_id = %s
                """,
                (batch_id, batch_id),
            ).fetchone()
            if child is not None:
                child_exited = (
                    _confirm_starting_child_exited(str(child["child_control_path"]))
                    if child["claim_phase"] == "starting"
                    else _confirm_child_exited(str(child["child_control_path"]))
                )
                if not child_exited:
                    return False
            self._finish_cancelled_batch_in_transaction(transaction, batch_id)
        return True

    def _finish_cancelled_batch_in_transaction(
        self,
        transaction: PostgresTransaction,
        batch_id: str,
    ) -> None:
        batch = transaction.execute(
            """
            SELECT researcher_id, status
            FROM research_batches.batches
            WHERE id = %s
            FOR UPDATE
            """,
            (batch_id,),
        ).fetchone()
        if batch is None or batch["status"] not in {"queued", "cancelling"}:
            raise RuntimeError("Research Batch cannot finish cancellation")
        incomplete = transaction.execute(
            """
            SELECT ordinal, research_run_id
            FROM research_batches.items
            WHERE batch_id = %s AND outcome IS NULL
            ORDER BY ordinal
            FOR UPDATE
            """,
            (batch_id,),
        ).fetchall()
        run_ids = [str(item["research_run_id"]) for item in incomplete]
        self._research_runs.cancel_incomplete_batch_owned_executions_in_transaction(
            transaction,
            batch["researcher_id"],
            run_ids,
        )
        if incomplete:
            transaction.execute(
                """
                UPDATE research_batches.items
                SET outcome = 'cancelled', diagnostic = NULL
                WHERE batch_id = %s AND outcome IS NULL
                """,
                (batch_id,),
            )
        transaction.execute(
            """
            UPDATE research_batches.task_attempts
            SET status = 'cancelled', finished_at = now(),
                failure_reason = NULL, failure_diagnostic = NULL
            WHERE batch_id = %s AND status = 'running'
            """,
            (batch_id,),
        )
        attempt = transaction.execute(
            """
            SELECT id, generation_pin_id
            FROM research_batches.attempts
            WHERE batch_id = %s AND status = 'running'
            ORDER BY ordinal DESC
            LIMIT 1
            FOR UPDATE
            """,
            (batch_id,),
        ).fetchone()
        starting = transaction.execute(
            """
            SELECT id, generation_pin_id
            FROM research_batches.starting_claims
            WHERE batch_id = %s
            FOR UPDATE
            """,
            (batch_id,),
        ).fetchone()
        if attempt is not None and starting is not None:
            raise RuntimeError("Research Batch has overlapping cancellation claims")
        if attempt is not None:
            updated_attempt = transaction.execute(
                """
                UPDATE research_batches.attempts
                SET status = 'cancelled', heartbeat_at = now(), lease_expires_at = now(),
                    finished_at = now(), failure_reason = NULL,
                    failure_diagnostic = NULL,
                    current_task_role = NULL, current_item_key = NULL,
                    current_phase = NULL, completed_research_sessions = NULL,
                    total_research_sessions = NULL, task_started_at = NULL,
                    live_progress_updated_at = NULL,
                    child_exited_at = coalesce(child_exited_at, now()),
                    child_exit_code = coalesce(child_exit_code, -1),
                    child_acknowledged = coalesce(child_acknowledged, false)
                WHERE id = %s AND batch_id = %s AND status = 'running'
                """,
                (attempt["id"], batch_id),
            )
            if updated_attempt.rowcount != 1:
                raise RuntimeError("Research Batch cancelled Attempt was fenced")
            self._dataset_lifecycle.release_pin_in_transaction(
                transaction,
                str(attempt["generation_pin_id"]),
                owner_id=str(attempt["id"]),
            )
        elif starting is not None:
            transaction.execute(
                "DELETE FROM research_batches.starting_claims WHERE id = %s",
                (starting["id"],),
            )
            self._dataset_lifecycle.release_pin_in_transaction(
                transaction,
                str(starting["generation_pin_id"]),
                owner_id=str(starting["id"]),
            )
        self._release_private_artifact_in_transaction(transaction, batch_id)
        self._dataset_lifecycle.release_retention_in_transaction(
            transaction,
            retention_id=f"research-batch:{batch_id}",
        )
        counts = transaction.execute(
            """
            SELECT count(*) FILTER (
                       WHERE outcome = ANY(ARRAY['succeeded'::text, 'failed'::text])
                   ) AS completed
            FROM research_batches.items
            WHERE batch_id = %s
            """,
            (batch_id,),
        ).fetchone()
        assert counts is not None
        transaction.execute(
            """
            UPDATE research_batches.progress
            SET completed_items = %s,
                shared_alpha_factor_status = CASE
                    WHEN shared_alpha_factor_status IN ('pending', 'running')
                    THEN 'cancelled'
                    ELSE shared_alpha_factor_status
                END,
                updated_at = now()
            WHERE batch_id = %s
            """,
            (int(counts["completed"]), batch_id),
        )
        updated_batch = transaction.execute(
            """
            UPDATE research_batches.batches
            SET status = 'cancelled', updated_at = now()
            WHERE id = %s AND status = ANY(ARRAY['queued'::text, 'cancelling'::text])
            """,
            (batch_id,),
        )
        if updated_batch.rowcount != 1:
            raise RuntimeError("Research Batch terminal cancellation was fenced")
        attempt_ids = transaction.execute(
            "SELECT id FROM research_batches.attempts WHERE batch_id = %s",
            (batch_id,),
        ).fetchall()
        for row in attempt_ids:
            self._cleanup_attempt_scratch(str(row["id"]))

    def _claim_next(self) -> _ResearchBatchClaim | None:
        with self._database.transaction() as transaction:
            lock_publication_mutation(transaction)
            transaction.execute(
                "SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))",
                ("research_batches.claim_fifo",),
            ).fetchone()
            deferred_batch_ids: list[str] = []
            while True:
                row = transaction.execute(
                    """
                    SELECT batch.researcher_id, batch.id, batch.batch_kind, batch.created_at,
                           batch.execution_fence, batch.scope, batch.status,
                           coalesce(occupied.slots, 0) AS occupied_slots,
                           greatest(0, extract(epoch FROM statement_timestamp() - batch.created_at))
                               AS queue_wait_seconds,
                           expired.id AS expired_attempt_id,
                           expired.fence AS expired_attempt_fence,
                           expired.generation_pin_id AS expired_generation_pin_id,
                           expired.child_control_path AS expired_child_control_path,
                           starting.id AS expired_starting_id,
                           starting.ordinal AS expired_starting_ordinal,
                           starting.fence AS expired_starting_fence,
                           starting.generation_pin_id AS expired_starting_pin_id,
                           starting.child_control_path AS expired_starting_control_path
                    FROM research_batches.batches AS batch
                    LEFT JOIN LATERAL (
                        SELECT attempt.id, attempt.fence,
                               attempt.generation_pin_id,
                               attempt.child_control_path,
                               attempt.lease_expires_at
                        FROM research_batches.attempts AS attempt
                        WHERE attempt.batch_id = batch.id
                          AND attempt.status = 'running'
                        ORDER BY attempt.ordinal DESC
                        LIMIT 1
                    ) AS expired ON true
                    LEFT JOIN research_batches.starting_claims AS starting
                      ON starting.batch_id = batch.id
                    LEFT JOIN researchers.execution_opportunities AS history
                      ON history.pool = 'batch-research'
                     AND history.researcher_id = batch.researcher_id
                    LEFT JOIN (
                        SELECT owning.researcher_id, count(*) AS slots
                        FROM research_batches.batches AS owning
                        WHERE owning.status IN ('running', 'cancelling')
                          AND (
                            EXISTS (
                                SELECT 1 FROM research_batches.starting_claims AS held
                                WHERE held.batch_id = owning.id
                                  AND held.lease_expires_at > statement_timestamp()
                                  AND (owning.status = 'cancelling'
                                       OR held.fence = owning.execution_fence)
                            ) OR EXISTS (
                                SELECT 1 FROM research_batches.attempts AS held
                                WHERE held.batch_id = owning.id AND held.status = 'running'
                                  AND held.lease_expires_at > statement_timestamp()
                                  AND (owning.status = 'cancelling'
                                       OR held.fence = owning.execution_fence)
                            )
                          )
                        GROUP BY owning.researcher_id
                    ) AS occupied ON occupied.researcher_id = batch.researcher_id
                    WHERE batch.id <> ALL(%s) AND (batch.status = 'queued'
                       OR (
                           batch.status = 'running'
                           AND (
                               starting.lease_expires_at <= statement_timestamp()
                               OR (
                                   expired.lease_expires_at <= clock_timestamp()
                               )
                           )
                       )
                    )
                    ORDER BY occupied_slots, history.last_sequence NULLS FIRST,
                             batch.created_at, batch.id, batch.researcher_id
                    FOR UPDATE OF batch SKIP LOCKED
                    LIMIT 1
                    """,
                    (deferred_batch_ids,),
                ).fetchone()
                if row is None:
                    return None
                if row["status"] == "running":
                    if row["expired_starting_id"] is not None:
                        recovered = self._recover_expired_starting_claim_in_transaction(
                            transaction, row
                        )
                    else:
                        recovered = (
                            self._recover_expired_factor_attempt_in_transaction(
                                transaction,
                                row,
                            )
                            if row["batch_kind"] == "factor_evaluation"
                            else self._recover_expired_strategy_attempt_in_transaction(
                                transaction,
                                row,
                            )
                        )
                    if not recovered:
                        deferred_batch_ids.append(str(row["id"]))
                        continue
                    refreshed = transaction.execute(
                        """
                        SELECT researcher_id, id, batch_kind, created_at, execution_fence,
                               scope, status
                        FROM research_batches.batches
                        WHERE id = %s
                        FOR UPDATE
                        """,
                        (row["id"],),
                    ).fetchone()
                    if refreshed is None or refreshed["status"] != "queued":
                        continue
                    row = {**row, **refreshed}
                break
            batch_id = str(row["id"])
            researcher_id = row["researcher_id"]
            if not isinstance(researcher_id, UUID):
                raise RuntimeError("Research Batch Researcher identity is invalid")
            batch_kind = str(row["batch_kind"])
            if batch_kind == "factor_evaluation":
                dependency_role = "factor"
            elif batch_kind == "strategy_sweep":
                dependency_role = "strategy"
            elif batch_kind == "independent_strategies":
                dependency_role = "strategy"
            else:
                raise RuntimeError("Research Batch Kind is invalid")
            fence = int(row["execution_fence"]) + 1
            ordinal_row = transaction.execute(
                """
                SELECT coalesce(max(ordinal), 0) + 1 AS ordinal
                FROM research_batches.attempts
                WHERE batch_id = %s
                """,
                (batch_id,),
            ).fetchone()
            assert ordinal_row is not None
            attempt_ordinal = max(int(ordinal_row["ordinal"]), fence)
            attempt_id = f"batch_attempt_{uuid4().hex[:20]}"
            child_control_path = str(self._attempt_control_directory / f"{attempt_id}.lock")
            starting_guard = _StartingGuard(child_control_path)
            scope = ResearchBatchStorageScope.model_validate(row["scope"])
            pinned = self._dataset_lifecycle.pin_generation_in_transaction(
                transaction,
                generation_manifest_sha256=scope.data_generation_id,
                owner_kind="research_batch_attempt",
                owner_id=attempt_id,
                lease_seconds=self._lease_seconds,
            )
            if (
                pinned.descriptor.manifest_sha256 != scope.data_generation_id
                or pinned.descriptor.data_through_session != scope.data_through_session.isoformat()
            ):
                raise RuntimeError("Factor Batch Generation facts changed")
            item_rows = transaction.execute(
                """
                SELECT ordinal, item_key, research_run_id
                FROM research_batches.items
                WHERE researcher_id = %s AND batch_id = %s AND dependency_role = %s
                  AND outcome IS NULL
                ORDER BY ordinal
                FOR UPDATE
                """,
                (researcher_id, batch_id, dependency_role),
            ).fetchall()
            if not item_rows:
                raise RuntimeError("Research Batch has no incomplete items")
            claimed_items = tuple(
                (
                    int(item["ordinal"]),
                    str(item["item_key"]),
                    self._research_runs.begin_batch_owned_execution_in_transaction(
                        transaction,
                        researcher_id,
                        str(item["research_run_id"]),
                        batch_attempt_id=attempt_id,
                        generation_pin_id=pinned.pin.id,
                        generation=pinned.descriptor,
                        batch_kind=batch_kind,
                    ),
                )
                for item in item_rows
            )
            generation_ids = {item[2].data_generation_id for item in claimed_items}
            if len(generation_ids) != 1:
                raise RuntimeError("Factor Batch Generation is inconsistent")
            if batch_kind == "strategy_sweep":
                cache = transaction.execute(
                    "SELECT binding,binding_checksum "
                    "FROM research_batches.private_alpha_factor_artifacts "
                    "WHERE batch_id=%s FOR UPDATE",
                    (batch_id,),
                ).fetchone()
                new_end = claimed_items[0][2].immutable_input.data_admission.last_research_session
                if cache:
                    period = cache["binding"].get("research_period", {})
                    if (
                        isinstance(period, dict)
                        and isinstance(period.get("first_session"), str)
                        and isinstance(period.get("last_session"), str)
                        and period["last_session"] != new_end.isoformat()
                        and hashlib.sha256(canonical_json_bytes(cache["binding"])).hexdigest()
                        == cache["binding_checksum"]
                        and transaction.execute(
                            "SELECT 1 FROM research_batches.items i JOIN research_runs.runs r "
                            "ON r.id=i.research_run_id WHERE i.batch_id=%s "
                            "AND i.outcome IS NOT NULL "
                            "AND r.immutable_input#>>'{data_admission,last_research_session}'=%s "
                            "AND r.immutable_input#>>'{data_admission,first_research_session}'=%s "
                            "LIMIT 1",
                            (batch_id, period["last_session"], period["first_session"]),
                        ).fetchone()
                    ):
                        self._release_private_artifact_in_transaction(transaction, batch_id)
                transaction.execute(
                    "UPDATE research_batches.progress SET shared_alpha_factor_status='pending' "
                    "WHERE batch_id=%s AND shared_alpha_factor_status='succeeded' AND NOT EXISTS "
                    "(SELECT FROM research_batches.private_alpha_factor_artifacts "
                    "WHERE batch_id=%s)",
                    (batch_id, batch_id),
                )
            updated = transaction.execute(
                """
                UPDATE research_batches.batches
                SET status = 'running', execution_fence = %s, updated_at = now()
                WHERE id = %s AND status = 'queued'
                """,
                (fence, batch_id),
            )
            if updated.rowcount != 1:
                raise RuntimeError("Factor Batch claim was fenced")
            transaction.execute(
                """
                INSERT INTO research_batches.starting_claims (
                    id, batch_id, ordinal, fence, generation_pin_id,
                    data_generation_id, data_through_session,
                    child_control_path, lease_expires_at
                ) VALUES (
                    %s, %s, %s, %s, %s, %s, %s, %s,
                    %s
                )
                """,
                (
                    attempt_id,
                    batch_id,
                    attempt_ordinal,
                    fence,
                    pinned.pin.id,
                    pinned.descriptor.manifest_sha256,
                    pinned.descriptor.data_through_session,
                    child_control_path,
                    pinned.pin.lease_expires_at,
                ),
            )
            self._dataset_lifecycle.release_retention_in_transaction(
                transaction,
                retention_id=f"research-batch:{batch_id}",
            )
            opportunity_sequence = record_execution_opportunity(
                transaction, pool="batch-research", researcher_id=researcher_id,
            )
        return _ResearchBatchClaim(
            researcher_id=researcher_id,
            batch_id=batch_id,
            batch_kind=batch_kind,
            admitted_at=row["created_at"],
            attempt_id=attempt_id,
            fence=fence,
            generation_pin_id=pinned.pin.id,
            data_generation_id=pinned.descriptor.manifest_sha256,
            items=claimed_items,
            child_control_path=child_control_path,
            starting_guard=starting_guard,
            occupied_slots=int(row["occupied_slots"]),
            opportunity_sequence=opportunity_sequence,
            queue_wait_seconds=float(row["queue_wait_seconds"]),
        )

    def _recover_expired_factor_attempt_in_transaction(
        self,
        transaction: PostgresTransaction,
        row: Mapping[str, object],
    ) -> bool:
        batch_id = str(row["id"])
        attempt_id = row["expired_attempt_id"]
        attempt_fence = row["expired_attempt_fence"]
        generation_pin_id = row["expired_generation_pin_id"]
        child_control_path = row["expired_child_control_path"]
        if (
            not isinstance(attempt_id, str)
            or not isinstance(attempt_fence, int)
            or not isinstance(generation_pin_id, str)
            or not isinstance(child_control_path, str)
            or attempt_fence != int(row["execution_fence"])
        ):
            raise RuntimeError("Expired Factor Batch Attempt authority is invalid")
        if not _confirm_child_exited(child_control_path):
            return False
        diagnostic = ResearchBatchDiagnostic(
            code="FACTOR_TASK_WORKER_LOST",
            category="infrastructure",
            message="The Factor task Worker was lost before acknowledgement.",
        )
        self._close_factor_attempt_in_transaction(
            transaction,
            researcher_id=row["researcher_id"],
            batch_id=batch_id,
            attempt_id=attempt_id,
            fence=attempt_fence,
            generation_pin_id=generation_pin_id,
            policy=_TaskFailurePolicy(
                attempt_reason=FACTOR_TASK_WORKER_LOST_FAILURE,
                public_reason=FACTOR_TASK_INFRASTRUCTURE_PUBLIC_REASON,
                retryable=True,
            ),
            diagnostic=diagnostic,
            require_expired=True,
        )
        return True

    def _recover_expired_strategy_attempt_in_transaction(
        self,
        transaction: PostgresTransaction,
        row: Mapping[str, object],
    ) -> bool:
        batch_id = str(row["id"])
        attempt_id = row["expired_attempt_id"]
        attempt_fence = row["expired_attempt_fence"]
        generation_pin_id = row["expired_generation_pin_id"]
        child_control_path = row["expired_child_control_path"]
        if (
            not isinstance(attempt_id, str)
            or not isinstance(attempt_fence, int)
            or not isinstance(generation_pin_id, str)
            or not isinstance(child_control_path, str)
            or attempt_fence != int(row["execution_fence"])
        ):
            raise RuntimeError("Expired Strategy Sweep Attempt authority is invalid")
        if not _confirm_child_exited(child_control_path):
            return False
        self._close_strategy_attempt_in_transaction(
            transaction,
            researcher_id=row["researcher_id"],
            batch_id=batch_id,
            attempt_id=attempt_id,
            fence=attempt_fence,
            generation_pin_id=generation_pin_id,
            diagnostic=ResearchBatchDiagnostic(
                code="STRATEGY_SWEEP_WORKER_LOST",
                category="infrastructure",
                message="The Strategy Sweep Worker was lost before acknowledgement.",
            ),
            policy=_TaskFailurePolicy(
                attempt_reason=FACTOR_TASK_WORKER_LOST_FAILURE,
                public_reason=FACTOR_TASK_INFRASTRUCTURE_PUBLIC_REASON,
                retryable=True,
            ),
            require_expired=True,
            independent=row["batch_kind"] == "independent_strategies",
        )
        return True

    def _recover_expired_starting_claim_in_transaction(
        self,
        transaction: PostgresTransaction,
        row: Mapping[str, object],
    ) -> bool:
        batch_id = str(row["id"])
        claim_id = row["expired_starting_id"]
        claim_ordinal = row["expired_starting_ordinal"]
        fence = row["expired_starting_fence"]
        pin_id = row["expired_starting_pin_id"]
        control_path = row["expired_starting_control_path"]
        if (
            not isinstance(claim_id, str)
            or not isinstance(claim_ordinal, int)
            or not isinstance(fence, int)
            or not isinstance(pin_id, str)
            or not isinstance(control_path, str)
            or fence != int(row["execution_fence"])
        ):
            raise RuntimeError("Expired Factor Batch starting authority is invalid")
        if not _confirm_starting_child_exited(control_path):
            return False
        incomplete = transaction.execute(
            """
            SELECT ordinal, research_run_id
            FROM research_batches.items
            WHERE batch_id = %s AND outcome IS NULL
            ORDER BY ordinal
            FOR UPDATE
            """,
            (batch_id,),
        ).fetchall()
        self._research_runs.reset_incomplete_batch_owned_executions_in_transaction(
            transaction,
            row["researcher_id"],
            [str(item["research_run_id"]) for item in incomplete],
        )
        retry_exhausted = claim_ordinal >= MAX_TASK_ATTEMPTS
        if retry_exhausted:
            diagnostic = ResearchBatchDiagnostic(
                code="RESEARCH_BATCH_START_RETRY_EXHAUSTED",
                category="infrastructure",
                message="Research Batch could not start after automatic retries.",
            )
            for item in incomplete:
                self._fail_recovered_item_in_transaction(
                    transaction,
                    researcher_id=row["researcher_id"],
                    batch_id=batch_id,
                    item_ordinal=int(item["ordinal"]),
                    run_id=str(item["research_run_id"]),
                    diagnostic=diagnostic,
                )
            if row["batch_kind"] == "strategy_sweep":
                self._release_private_artifact_in_transaction(transaction, batch_id)
        deleted = transaction.execute(
            """
            DELETE FROM research_batches.starting_claims
            WHERE id = %s AND batch_id = %s AND fence = %s
              AND lease_expires_at <= clock_timestamp()
            """,
            (claim_id, batch_id, fence),
        )
        if deleted.rowcount != 1:
            raise RuntimeError("Expired Factor Batch starting claim was fenced")
        self._dataset_lifecycle.release_pin_in_transaction(
            transaction,
            pin_id,
            owner_id=claim_id,
        )
        updated = transaction.execute(
            """
            UPDATE research_batches.batches
            SET status = %s, updated_at = now()
            WHERE id = %s AND status = 'running' AND execution_fence = %s
            """,
            (
                self._terminal_status_from_items_in_transaction(transaction, batch_id)
                if retry_exhausted
                else "queued",
                batch_id,
                fence,
            ),
        )
        if updated.rowcount != 1:
            raise RuntimeError("Expired Factor Batch starting recovery was fenced")
        return True

    def _fail_recovered_item_in_transaction(
        self,
        transaction: PostgresTransaction,
        *,
        researcher_id: UUID,
        batch_id: str,
        item_ordinal: int,
        run_id: str,
        diagnostic: ResearchBatchDiagnostic,
    ) -> None:
        self._research_runs.fail_recovered_batch_owned_item_in_transaction(
            transaction,
            researcher_id,
            run_id,
            public_reason=diagnostic.message,
        )
        updated = transaction.execute(
            """
            UPDATE research_batches.items
            SET outcome = 'failed', diagnostic = %s
            WHERE batch_id = %s AND ordinal = %s AND outcome IS NULL
            """,
            (Jsonb(diagnostic.model_dump(mode="json")), batch_id, item_ordinal),
        )
        if updated.rowcount != 1:
            raise RuntimeError("Recovered Research Batch item completion was fenced")
        progress = transaction.execute(
            """
            UPDATE research_batches.progress
            SET completed_items = completed_items + 1, updated_at = now()
            WHERE batch_id = %s AND completed_items < total_items
            """,
            (batch_id,),
        )
        if progress.rowcount != 1:
            raise RuntimeError("Recovered Research Batch progress was fenced")

    def _terminal_status_from_items_in_transaction(
        self,
        transaction: PostgresTransaction,
        batch_id: str,
    ) -> str:
        counts = transaction.execute(
            """
            SELECT count(*) FILTER (WHERE outcome = 'succeeded') AS succeeded,
                   count(*) FILTER (WHERE outcome IS NULL) AS incomplete,
                   count(*) AS total
            FROM research_batches.items
            WHERE batch_id = %s
            """,
            (batch_id,),
        ).fetchone()
        if counts is None or int(counts["incomplete"]) != 0:
            raise RuntimeError("Research Batch terminal outcomes are incomplete")
        succeeded = int(counts["succeeded"])
        total = int(counts["total"])
        if succeeded == total:
            return "succeeded"
        return "completed_with_failures" if succeeded else "failed"

    @contextmanager
    def _maintain_claim(
        self,
        claim: _ResearchBatchClaim,
        emit: ExecutionEvent,
    ) -> Iterator[None]:
        stopped = Event()
        heartbeat = Thread(
            target=self._heartbeat_claim,
            args=(claim, stopped, emit),
            name=f"research-batch-heartbeat-{claim.batch_id}",
            daemon=True,
        )
        heartbeat.start()
        try:
            yield
        finally:
            stopped.set()
            heartbeat.join(timeout=5)

    def _heartbeat_claim(
        self,
        claim: _ResearchBatchClaim,
        stopped: Event,
        emit: ExecutionEvent,
    ) -> None:
        while not stopped.wait(self._heartbeat_seconds):
            try:
                with self._database.transaction() as transaction:
                    # Starting activation takes its row before inserting an Attempt.
                    transaction.execute(
                        "SELECT id FROM research_batches.starting_claims WHERE id = %s FOR UPDATE",
                        (claim.attempt_id,),
                    ).fetchone()
                    transaction.execute(
                        "SELECT id FROM research_batches.attempts WHERE id = %s FOR UPDATE",
                        (claim.attempt_id,),
                    ).fetchone()
                    lock_data_lifecycle(transaction)
                    renewed = transaction.execute(
                        """
                        UPDATE research_batches.attempts AS attempt
                        SET heartbeat_at = clock_timestamp(),
                            lease_expires_at = clock_timestamp() + make_interval(secs => %s),
                            live_progress_updated_at = CASE
                                WHEN current_task_role IS NOT NULL THEN now()
                                ELSE live_progress_updated_at
                            END
                        WHERE attempt.id = %s AND attempt.batch_id = %s
                          AND attempt.fence = %s AND attempt.status = 'running'
                          AND attempt.lease_expires_at > clock_timestamp()
                          AND EXISTS (
                              SELECT 1
                              FROM research_batches.batches AS batch
                              WHERE batch.id = attempt.batch_id
                                AND batch.status = 'running'
                                AND batch.execution_fence = attempt.fence
                          )
                        """,
                        (
                            self._lease_seconds,
                            claim.attempt_id,
                            claim.batch_id,
                            claim.fence,
                        ),
                    )
                    if renewed.rowcount == 0:
                        renewed = transaction.execute(
                            """
                            UPDATE research_batches.starting_claims AS claim
                            SET heartbeat_at = clock_timestamp(),
                                lease_expires_at = clock_timestamp() + make_interval(secs => %s)
                            WHERE claim.id = %s AND claim.batch_id = %s
                              AND claim.fence = %s
                              AND claim.lease_expires_at > clock_timestamp()
                              AND EXISTS (
                                  SELECT 1
                                  FROM research_batches.batches AS batch
                                  WHERE batch.id = claim.batch_id
                                    AND batch.status = 'running'
                                    AND batch.execution_fence = claim.fence
                              )
                            """,
                            (
                                self._lease_seconds,
                                claim.attempt_id,
                                claim.batch_id,
                                claim.fence,
                            ),
                        )
                    if renewed.rowcount == 1:
                        self._dataset_lifecycle.heartbeat_pin_in_transaction(
                            transaction,
                            claim.generation_pin_id,
                            owner_id=claim.attempt_id,
                            lease_seconds=self._lease_seconds,
                        )
            except Exception as error:
                emit(
                    _batch_failure_event(
                        "research_batch_heartbeat_failed",
                        claim,
                        error,
                        failure_code="BATCH_HEARTBEAT_FAILED",
                    )
                )
                return
            if renewed.rowcount != 1:
                return

    def _validate_claim(self, claim: _ResearchBatchClaim) -> None:
        with self._database.transaction() as transaction:
            self._authorize_claim_in_transaction(transaction, claim)

    def _authorize_claim_in_transaction(
        self,
        transaction: PostgresTransaction,
        claim: _ResearchBatchClaim,
    ) -> None:
        current = transaction.execute(
            """
            SELECT batch.status, batch.execution_fence,
                   attempt.status AS attempt_status,
                   attempt.generation_pin_id
            FROM research_batches.batches AS batch
            JOIN research_batches.attempts AS attempt ON attempt.batch_id = batch.id
            WHERE batch.researcher_id = %s AND batch.id = %s
              AND attempt.id = %s AND attempt.fence = %s
            FOR UPDATE OF batch, attempt
            """,
            (claim.researcher_id, claim.batch_id, claim.attempt_id, claim.fence),
        ).fetchone()
        valid = transaction.execute(
            "SELECT 1 FROM research_batches.attempts "
            "WHERE id = %s AND lease_expires_at > clock_timestamp()",
            (claim.attempt_id,),
        ).fetchone()
        if valid is None or current != {
            "status": "running",
            "execution_fence": claim.fence,
            "attempt_status": "running",
            "generation_pin_id": claim.generation_pin_id,
        }:
            raise RuntimeError("Factor Batch execution was fenced")

    def _record_live_execution_event(
        self,
        claim: _ResearchBatchClaim,
        event: Mapping[str, object],
    ) -> None:
        name = str(event.get("event"))
        task_role: str | None = None
        item_key: str | None = None
        phase: str | None = None
        completed: int | None = None
        total: int | None = None
        reset_started_at = False
        if name == "research_batch_execution_child_started":
            child_pid = event.get("child_pid")
            child_control_path = event.get("child_control_path")
            if not isinstance(child_pid, int) or not isinstance(child_control_path, str):
                raise RuntimeError("Research Batch child identity is invalid")
            with self._database.transaction() as transaction:
                self._activate_starting_claim_in_transaction(
                    transaction,
                    claim,
                    child_pid=child_pid,
                    child_control_path=child_control_path,
                )
            task_role = "preparation"
            phase = "preparing_data"
            reset_started_at = True
        elif name == "research_batch_execution_child_exited":
            child_pid = event.get("child_pid")
            exit_code = event.get("exit_code")
            acknowledged = event.get("acknowledged")
            if (
                not isinstance(child_pid, int)
                or not isinstance(exit_code, int)
                or not isinstance(acknowledged, bool)
            ):
                raise RuntimeError("Research Batch child exit evidence is invalid")
            with self._database.transaction() as transaction:
                updated = transaction.execute(
                    """
                    UPDATE research_batches.attempts
                    SET child_exited_at = now(), child_exit_code = %s,
                        child_acknowledged = %s
                    WHERE id = %s AND batch_id = %s AND fence = %s
                      AND child_pid = %s AND child_exited_at IS NULL
                    """,
                    (
                        exit_code,
                        acknowledged,
                        claim.attempt_id,
                        claim.batch_id,
                        claim.fence,
                        child_pid,
                    ),
                )
                if updated.rowcount != 1:
                    starting = transaction.execute(
                        """
                        SELECT 1
                        FROM research_batches.starting_claims
                        WHERE id = %s AND batch_id = %s AND fence = %s
                        """,
                        (claim.attempt_id, claim.batch_id, claim.fence),
                    ).fetchone()
                    if starting is not None:
                        return
                    existing = transaction.execute(
                        """
                        SELECT child_exit_code, child_acknowledged
                        FROM research_batches.attempts
                        WHERE id = %s AND batch_id = %s AND fence = %s
                          AND child_pid = %s AND child_exited_at IS NOT NULL
                        """,
                        (claim.attempt_id, claim.batch_id, claim.fence, child_pid),
                    ).fetchone()
                    if existing != {
                        "child_exit_code": exit_code,
                        "child_acknowledged": acknowledged,
                    }:
                        raise RuntimeError("Research Batch child exit was fenced")
            return
        elif name in {
            "research_batch_execution_shared_alpha_factor_started",
            "research_batch_execution_item_started",
        }:
            task_role = str(event.get("task_role"))
            item_key = str(event["item_key"]) if isinstance(event.get("item_key"), str) else None
            phase = str(event.get("phase"))
            completed, total = _live_session_counts(event)
            reset_started_at = True
        elif name in {
            "research_batch_execution_shared_alpha_factor_succeeded",
            "research_batch_execution_shared_alpha_factor_failed",
            "research_batch_execution_shared_alpha_factor_chunk_succeeded",
            "research_batch_execution_item_strategy_chunk_succeeded",
            "research_batch_execution_item_chunk_succeeded",
            "research_batch_execution_item_succeeded",
            "research_batch_execution_item_failed",
        }:
            task_role = str(event["task_role"]) if isinstance(event.get("task_role"), str) else None
            item_key = str(event["item_key"]) if isinstance(event.get("item_key"), str) else None
            phase = str(event["phase"]) if isinstance(event.get("phase"), str) else None
            completed, total = _live_session_counts(event)
        else:
            return
        with self._database.transaction() as transaction:
            if (
                claim.batch_kind == "factor_evaluation"
                and name == "research_batch_execution_item_started"
            ):
                item_ordinal = event.get("item_ordinal")
                if not isinstance(item_ordinal, int):
                    raise RuntimeError("Factor task start ordinal is invalid")
                self._ensure_factor_task_attempt_in_transaction(
                    transaction,
                    claim,
                    item_ordinal,
                )
            elif (
                claim.batch_kind in {"strategy_sweep", "independent_strategies"}
                and name == "research_batch_execution_item_started"
            ):
                item_ordinal = event.get("item_ordinal")
                if not isinstance(item_ordinal, int):
                    raise RuntimeError("Strategy task start ordinal is invalid")
                self._ensure_strategy_task_attempt_in_transaction(
                    transaction,
                    claim,
                    item_ordinal=item_ordinal,
                )
            elif (
                claim.batch_kind == "strategy_sweep"
                and name == "research_batch_execution_shared_alpha_factor_started"
                and event.get("private_artifact_reused") is False
            ):
                self._ensure_strategy_task_attempt_in_transaction(
                    transaction,
                    claim,
                    item_ordinal=None,
                )
            if (
                claim.batch_kind == "independent_strategies"
                and item_key is not None and completed is not None and total is not None
            ):
                updated_task = transaction.execute(
                    """
                    UPDATE research_batches.task_attempts
                    SET live_completed_sessions = %s, live_total_sessions = %s
                    WHERE batch_id = %s AND batch_attempt_id = %s AND fence = %s
                      AND task_key = %s AND task_role = 'independent_strategy'
                      AND status = 'running'
                    """,
                    (completed, total, claim.batch_id, claim.attempt_id, claim.fence, item_key),
                )
                if updated_task.rowcount != 1:
                    raise RuntimeError("Independent Strategy progress was fenced")
            current = transaction.execute(
                """
                SELECT current_task_role, current_item_key, current_phase,
                       completed_research_sessions, total_research_sessions
                FROM research_batches.attempts
                WHERE id = %s AND batch_id = %s AND fence = %s
                  AND status = 'running' AND lease_expires_at > clock_timestamp()
                FOR UPDATE
                """,
                (claim.attempt_id, claim.batch_id, claim.fence),
            ).fetchone()
            if current is None:
                raise RuntimeError("Research Batch live progress was fenced")
            if "child_processing_seconds" in event:
                seconds = event["child_processing_seconds"]
                if (type(seconds) not in {int, float}
                        or not math.isfinite(seconds) or seconds < 0):
                    raise RuntimeError("Research Batch processing measurement is invalid")
                item_ordinal = event.get("item_ordinal")
                if isinstance(item_ordinal, int):
                    updated = transaction.execute(
                        """
                        UPDATE research_batches.task_attempts
                        SET processing_seconds = greatest(processing_seconds, %s)
                        WHERE batch_id = %s AND batch_attempt_id = %s AND fence = %s
                          AND item_ordinal = %s AND status = 'running'
                        """,
                        (
                            float(seconds), claim.batch_id, claim.attempt_id,
                            claim.fence, item_ordinal,
                        ),
                    )
                    if updated.rowcount != 1:
                        raise RuntimeError("Research Batch processing measurement was fenced")
            if task_role is None:
                task_role = str(current["current_task_role"])
            if item_key is None and task_role not in {"preparation", "shared_alpha_factor"}:
                item_key = (
                    str(current["current_item_key"])
                    if current["current_item_key"] is not None
                    else None
                )
            if phase is None:
                phase = str(current["current_phase"])
            if completed is None and total is None:
                completed = (
                    int(current["completed_research_sessions"])
                    if current["completed_research_sessions"] is not None
                    else None
                )
                total = (
                    int(current["total_research_sessions"])
                    if current["total_research_sessions"] is not None
                    else None
                )
            updated = transaction.execute(
                """
                UPDATE research_batches.attempts AS attempt
                SET current_task_role = %s,
                    current_item_key = %s,
                    current_phase = %s,
                    completed_research_sessions = %s,
                    total_research_sessions = %s,
                    task_started_at = CASE WHEN %s THEN now() ELSE task_started_at END,
                    live_progress_updated_at = now()
                FROM research_batches.batches AS batch
                WHERE attempt.id = %s AND attempt.batch_id = %s
                  AND attempt.fence = %s AND attempt.status = 'running'
                  AND attempt.lease_expires_at > clock_timestamp()
                  AND batch.id = attempt.batch_id AND batch.status = 'running'
                  AND batch.execution_fence = attempt.fence
                """,
                (
                    task_role,
                    item_key,
                    phase,
                    completed,
                    total,
                    reset_started_at,
                    claim.attempt_id,
                    claim.batch_id,
                    claim.fence,
                ),
            )
            if updated.rowcount != 1:
                raise RuntimeError("Research Batch live progress was fenced")
            if name == "research_batch_execution_shared_alpha_factor_started":
                shared = transaction.execute(
                    """
                    UPDATE research_batches.progress
                    SET shared_alpha_factor_status = 'running', updated_at = now()
                    WHERE batch_id = %s AND shared_alpha_factor_status = 'pending'
                    """,
                    (claim.batch_id,),
                )
                if shared.rowcount != 1:
                    existing = transaction.execute(
                        """
                        SELECT progress.shared_alpha_factor_status,
                               artifact.batch_id AS artifact_batch_id
                        FROM research_batches.progress AS progress
                        LEFT JOIN research_batches.private_alpha_factor_artifacts AS artifact
                          ON artifact.batch_id = progress.batch_id
                        WHERE progress.batch_id = %s
                        """,
                        (claim.batch_id,),
                    ).fetchone()
                    if existing != {
                        "shared_alpha_factor_status": "succeeded",
                        "artifact_batch_id": claim.batch_id,
                    }:
                        raise RuntimeError("Shared Alpha-and-Factor live progress did not start")

    def _activate_starting_claim_in_transaction(
        self,
        transaction: PostgresTransaction,
        claim: _ResearchBatchClaim,
        *,
        child_pid: int,
        child_control_path: str,
    ) -> None:
        starting = transaction.execute(
            """
            SELECT ordinal, generation_pin_id, data_generation_id,
                   data_through_session, child_control_path, lease_expires_at
            FROM research_batches.starting_claims
            WHERE id = %s AND batch_id = %s AND fence = %s
            FOR UPDATE
            """,
            (claim.attempt_id, claim.batch_id, claim.fence),
        ).fetchone()
        valid = transaction.execute(
            "SELECT 1 FROM research_batches.starting_claims "
            "WHERE id = %s AND lease_expires_at > clock_timestamp()",
            (claim.attempt_id,),
        ).fetchone()
        if (
            valid is None or starting is None
            or starting["child_control_path"] != child_control_path
        ):
            raise ResearchBatchChildLost("Research Batch starting claim was fenced")
        inserted = transaction.execute(
            """
            INSERT INTO research_batches.attempts (
                id, batch_id, ordinal, fence, generation_pin_id,
                data_generation_id, data_through_session, status,
                lease_expires_at, child_pid, child_control_path, child_started_at
            ) VALUES (
                %s, %s, %s, %s, %s, %s, %s, 'running',
                %s, %s, %s, now()
            )
            """,
            (
                claim.attempt_id,
                claim.batch_id,
                starting["ordinal"],
                claim.fence,
                starting["generation_pin_id"],
                starting["data_generation_id"],
                starting["data_through_session"],
                starting["lease_expires_at"],
                child_pid,
                child_control_path,
            ),
        )
        if inserted.rowcount != 1:
            raise RuntimeError("Research Batch Attempt activation was fenced")
        deleted = transaction.execute(
            """
            DELETE FROM research_batches.starting_claims
            WHERE id = %s AND batch_id = %s AND fence = %s
            """,
            (claim.attempt_id, claim.batch_id, claim.fence),
        )
        if deleted.rowcount != 1:
            raise RuntimeError("Research Batch starting claim activation was fenced")

    def _ensure_factor_task_attempt_in_transaction(
        self,
        transaction: PostgresTransaction,
        claim: _ResearchBatchClaim,
        item_ordinal: int,
    ) -> None:
        running = transaction.execute(
            """
            SELECT item_ordinal
            FROM research_batches.task_attempts
            WHERE batch_id = %s AND status = 'running'
            FOR UPDATE
            """,
            (claim.batch_id,),
        ).fetchone()
        if running is not None:
            if int(running["item_ordinal"]) != item_ordinal:
                raise RuntimeError("A different Factor task Attempt is still active")
            return
        ordinal_row = transaction.execute(
            """
            SELECT coalesce(max(ordinal), 0) + 1 AS ordinal
            FROM research_batches.task_attempts
            WHERE batch_id = %s AND item_ordinal = %s
            """,
            (claim.batch_id, item_ordinal),
        ).fetchone()
        assert ordinal_row is not None
        ordinal = int(ordinal_row["ordinal"])
        if ordinal > MAX_TASK_ATTEMPTS:
            raise RuntimeError("Factor task retry limit was exceeded")
        inserted = transaction.execute(
            """
            INSERT INTO research_batches.task_attempts (
                id, batch_id, item_ordinal, task_key, task_role, ordinal,
                batch_attempt_id, fence, status, processing_seconds
            ) SELECT %s, %s, %s, item.item_key, 'factor', %s, %s, %s, 'running', 0
            FROM research_batches.items AS item
            WHERE item.batch_id = %s AND item.ordinal = %s
            """,
            (
                f"factor_task_attempt_{uuid4().hex[:20]}",
                claim.batch_id,
                item_ordinal,
                ordinal,
                claim.attempt_id,
                claim.fence,
                claim.batch_id,
                item_ordinal,
            ),
        )
        if inserted.rowcount != 1:
            raise RuntimeError("Factor task Attempt item is unavailable")

    def _ensure_strategy_task_attempt_in_transaction(
        self,
        transaction: PostgresTransaction,
        claim: _ResearchBatchClaim,
        *,
        item_ordinal: int | None,
    ) -> None:
        role = (
            "independent_strategy" if claim.batch_kind == "independent_strategies"
            else "shared_alpha_factor" if item_ordinal is None else "strategy"
        )
        running = transaction.execute(
            """
            SELECT task_role, item_ordinal
            FROM research_batches.task_attempts
            WHERE batch_id = %s AND status = 'running'
              AND (%s = false OR item_ordinal = %s)
            FOR UPDATE
            """,
            (claim.batch_id, claim.batch_kind == "independent_strategies", item_ordinal),
        ).fetchone()
        if running is not None:
            if running != {"task_role": role, "item_ordinal": item_ordinal}:
                raise RuntimeError("A different Strategy Sweep task Attempt is active")
            return
        task_key = "shared-alpha-factor"
        if item_ordinal is not None:
            item = transaction.execute(
                """
                SELECT item_key
                FROM research_batches.items
                WHERE batch_id = %s AND ordinal = %s AND outcome IS NULL
                FOR UPDATE
                """,
                (claim.batch_id, item_ordinal),
            ).fetchone()
            if item is None:
                raise RuntimeError("Strategy task Attempt item is unavailable")
            task_key = str(item["item_key"])
        ordinal_row = transaction.execute(
            """
            SELECT coalesce(max(ordinal), 0) + 1 AS ordinal
            FROM research_batches.task_attempts
            WHERE batch_id = %s AND task_role = %s AND task_key = %s
            """,
            (claim.batch_id, role, task_key),
        ).fetchone()
        assert ordinal_row is not None
        ordinal = int(ordinal_row["ordinal"])
        if ordinal > MAX_TASK_ATTEMPTS:
            raise RuntimeError("Strategy Sweep task retry limit was exceeded")
        inserted = transaction.execute(
            """
            INSERT INTO research_batches.task_attempts (
                id, batch_id, item_ordinal, task_key, task_role, ordinal,
                batch_attempt_id, fence, status, processing_seconds
            ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, 'running', 0)
            """,
            (
                f"strategy_task_attempt_{uuid4().hex[:20]}",
                claim.batch_id,
                item_ordinal,
                task_key,
                role,
                ordinal,
                claim.attempt_id,
                claim.fence,
            ),
        )
        if inserted.rowcount != 1:
            raise RuntimeError("Strategy Sweep task Attempt was fenced")

    def _fail_shared_alpha_factor(self, claim: _ResearchBatchClaim) -> None:
        with self._database.transaction() as transaction:
            self._authorize_claim_in_transaction(transaction, claim)
            diagnostic = ResearchBatchDiagnostic(
                code="SHARED_ALPHA_FACTOR_FAILED",
                category="execution",
                message="Shared Alpha-and-Factor calculation failed.",
            )
            task = transaction.execute(
                """
                UPDATE research_batches.task_attempts
                SET status = 'failed', finished_at = now(),
                    failure_reason = 'PermanentExecutionFailure',
                    failure_diagnostic = %s
                WHERE batch_id = %s AND batch_attempt_id = %s AND fence = %s
                  AND task_role = 'shared_alpha_factor' AND status = 'running'
                """,
                (
                    Jsonb(diagnostic.model_dump(mode="json")),
                    claim.batch_id,
                    claim.attempt_id,
                    claim.fence,
                ),
            )
            if task.rowcount != 1:
                raise RuntimeError("Shared Alpha-and-Factor task failure was fenced")
            updated = transaction.execute(
                """
                UPDATE research_batches.progress
                SET shared_alpha_factor_status = 'failed', updated_at = now()
                WHERE batch_id = %s AND shared_alpha_factor_status = 'running'
                """,
                (claim.batch_id,),
            )
            if updated.rowcount != 1:
                raise RuntimeError("Shared Alpha-and-Factor progress did not advance")

    def _private_artifact_path(self, attempt_id: str) -> Path:
        return self._attempt_control_directory / f"{attempt_id}.alpha-factor.artifact"

    def _strategy_partition_ledger_path(self, attempt_id: str) -> Path:
        return self._attempt_control_directory / f"{attempt_id}.strategy-partitions.jsonl"

    def _stage_strategy_partition(
        self,
        claim: _ResearchBatchClaim,
        message: Mapping[str, object],
        evidence: ResultEvidence,
    ) -> None:
        item_ordinal = message.get("item_ordinal")
        descriptor = message.get("strategy_partition")
        if (
            not isinstance(item_ordinal, int)
            or isinstance(item_ordinal, bool)
            or not isinstance(descriptor, Mapping)
            or set(descriptor)
            != {"chunk_ordinal", "path", "row_count", "first_session", "last_session"}
        ):
            raise RuntimeError("Strategy output partition evidence is invalid")
        chunk_ordinal = descriptor.get("chunk_ordinal")
        row_count = descriptor.get("row_count")
        first_session = descriptor.get("first_session")
        last_session = descriptor.get("last_session")
        path_value = descriptor.get("path")
        if (
            not isinstance(chunk_ordinal, int)
            or isinstance(chunk_ordinal, bool)
            or chunk_ordinal <= 0
            or not isinstance(row_count, int)
            or isinstance(row_count, bool)
            or not 1 <= row_count <= RESULT_DAILY_PARTITION_SESSION_COUNT
            or not isinstance(first_session, str)
            or not isinstance(last_session, str)
            or first_session > last_session
        ):
            raise RuntimeError("Strategy output partition evidence is invalid")
        expected_path = self._private_artifact_path(claim.attempt_id).with_name(
            f"{claim.attempt_id}.alpha-factor.artifact."
            f"strategy-{item_ordinal:03d}-{chunk_ordinal:06d}.parquet"
        )
        if path_value != str(expected_path) or not expected_path.is_file():
            raise RuntimeError("Strategy output partition evidence is invalid")
        sessions = evidence.scope.batch_sessions(chunk_ordinal)
        evidence.observe_closes(expected_path, evidence.scope.valuation_sessions(sessions))
        staged = self._publication.stage_file(
            expected_path,
            media_type="application/vnd.apache.parquet",
            serialization={
                "format": "canonical-parquet",
                "writer_contract": STRATEGY_DAILY_OBSERVATIONS_CONTRACT.descriptor(),
            },
            staging_authority=lambda: self._authorize_claim_staging(claim),
        )
        ledger_entry = canonical_json_bytes(
            {
                "item_ordinal": item_ordinal,
                "chunk_ordinal": chunk_ordinal,
                "row_count": row_count,
                "first_session": first_session,
                "last_session": last_session,
                "sha256": staged.sha256,
                "byte_size": staged.byte_size,
                "media_type": staged.media_type,
                "serialization": dict(staged.serialization),
            }
        )
        ledger_path = self._strategy_partition_ledger_path(claim.attempt_id)
        ledger_path.parent.mkdir(parents=True, exist_ok=True)
        with ledger_path.open("ab") as ledger:
            ledger.write(ledger_entry + b"\n")
            ledger.flush()
            os.fsync(ledger.fileno())
        expected_path.unlink(missing_ok=True)

    def _strategy_partitions(
        self,
        claim: _ResearchBatchClaim,
        *,
        item_ordinal: int,
    ) -> tuple[tuple[int, StagedPayload, int, str, str], ...]:
        ledger_path = self._strategy_partition_ledger_path(claim.attempt_id)
        selected: list[tuple[int, StagedPayload, int, str, str]] = []
        try:
            with ledger_path.open("rb") as ledger:
                for raw_line in ledger:
                    line = raw_line.removesuffix(b"\n")
                    value = json.loads(line)
                    if not isinstance(value, dict) or canonical_json_bytes(value) != line:
                        raise ValueError
                    if value.get("item_ordinal") != item_ordinal:
                        continue
                    selected.append(
                        (
                            int(value["chunk_ordinal"]),
                            StagedPayload(
                                sha256=str(value["sha256"]),
                                byte_size=int(value["byte_size"]),
                                media_type=str(value["media_type"]),
                                serialization=dict(value["serialization"]),
                            ),
                            int(value["row_count"]),
                            str(value["first_session"]),
                            str(value["last_session"]),
                        )
                    )
        except FileNotFoundError:
            raise RuntimeError("Strategy output partition ledger is missing") from None
        except (KeyError, TypeError, ValueError, json.JSONDecodeError):
            raise RuntimeError("Strategy output partition ledger is invalid") from None
        return tuple(selected)

    @contextmanager
    def _authorize_claim_staging(self, claim: _ResearchBatchClaim) -> Iterator[None]:
        with self._database.transaction() as transaction:
            lock_publication_mutation(transaction)
            self._authorize_claim_in_transaction(transaction, claim)
            yield

    @contextmanager
    def _authorize_starting_claim_staging(
        self,
        claim: _ResearchBatchClaim,
    ) -> Iterator[None]:
        with self._database.transaction() as transaction:
            lock_publication_mutation(transaction)
            current = transaction.execute(
                """
                SELECT batch.status, batch.execution_fence,
                       starting.generation_pin_id,
                       starting.data_generation_id
                FROM research_batches.batches AS batch
                JOIN research_batches.starting_claims AS starting
                  ON starting.batch_id = batch.id
                WHERE batch.researcher_id = %s AND batch.id = %s
                  AND starting.id = %s AND starting.fence = %s
                FOR UPDATE OF batch, starting
                """,
                (
                    claim.researcher_id,
                    claim.batch_id,
                    claim.attempt_id,
                    claim.fence,
                ),
            ).fetchone()
            valid = transaction.execute(
                "SELECT 1 FROM research_batches.starting_claims "
                "WHERE id = %s AND lease_expires_at > clock_timestamp()",
                (claim.attempt_id,),
            ).fetchone()
            if valid is None or current != {
                "status": "running",
                "execution_fence": claim.fence,
                "generation_pin_id": claim.generation_pin_id,
                "data_generation_id": claim.data_generation_id,
            }:
                raise ResearchBatchChildLost(
                    "Research Batch starting claim was fenced during artifact materialization"
                )
            yield

    def _cleanup_attempt_scratch(self, attempt_id: str) -> None:
        artifact_path = self._private_artifact_path(attempt_id)
        paths = [
            artifact_path,
            artifact_path.with_name(f"{artifact_path.name}.partial"),
            self._strategy_partition_ledger_path(attempt_id),
        ]
        paths.extend(artifact_path.parent.glob(f"{artifact_path.name}.strategy-*.parquet"))
        paths.extend(artifact_path.parent.glob(f"{artifact_path.name}.strategy-*.parquet.partial"))
        for path in paths:
            path.unlink(missing_ok=True)

    def _materialize_private_artifact(
        self,
        claim: _ResearchBatchClaim,
        path: Path,
    ) -> bool:
        if path.exists():
            raise RuntimeError("Research Batch Attempt artifact path already exists")
        with self._database.transaction() as transaction:
            row = transaction.execute(
                """
                SELECT manifest_sha256, binding_checksum, binding,
                       content_sha256, byte_size
                FROM research_batches.private_alpha_factor_artifacts
                WHERE batch_id = %s
                """,
                (claim.batch_id,),
            ).fetchone()
        if row is None:
            return False
        provenance = {
            "schema_version": PRIVATE_ARTIFACT_SCHEMA_VERSION,
            "batch_id": claim.batch_id,
            "binding_checksum": str(row["binding_checksum"]),
            "content_sha256": str(row["content_sha256"]),
        }
        try:
            payload = self._publication.materialize_payload(
                PublishedRef(
                    manifest_sha256=str(row["manifest_sha256"]),
                    kind=PRIVATE_ARTIFACT_PUBLICATION_KIND,
                    provenance=provenance,
                ),
                "private_alpha_factor",
                path,
                staging_authority=lambda: self._authorize_starting_claim_staging(claim),
            )
        except PublicationUnavailableError:
            raise
        except (PublicationNotFoundError, PublicationVerificationError) as error:
            raise ResearchBatchPrivateArtifactRejected(
                "Private Alpha-and-Factor Publication is invalid"
            ) from error
        if (
            payload.media_type != PRIVATE_ARTIFACT_MEDIA_TYPE
            or payload.serialization != PRIVATE_ARTIFACT_SERIALIZATION
            or payload.byte_size != int(row["byte_size"])
            or payload.sha256 != row["content_sha256"]
        ):
            path.unlink(missing_ok=True)
            raise ResearchBatchPrivateArtifactRejected(
                "Private Alpha-and-Factor Publication is incomplete"
            )
        try:
            metadata, _binding = self._validate_private_artifact_path(
                claim,
                path,
                expected_binding=row["binding"],
                expected_binding_checksum=str(row["binding_checksum"]),
            )
            if metadata.sha256 != payload.sha256 or metadata.byte_size != payload.byte_size:
                raise ResearchBatchPrivateArtifactRejected(
                    "Private Alpha-and-Factor Publication content is invalid"
                )
        except Exception:
            path.unlink(missing_ok=True)
            raise
        return True

    def _acknowledge_private_artifact(
        self,
        claim: _ResearchBatchClaim,
        message: Mapping[str, object],
        *,
        reused: bool,
    ) -> None:
        path_value = message.get("private_artifact_path")
        digest = message.get("private_artifact_sha256")
        binding = message.get("private_artifact_binding")
        binding_checksum = message.get("private_artifact_binding_checksum")
        if (
            path_value != str(self._private_artifact_path(claim.attempt_id))
            or not isinstance(digest, str)
            or not isinstance(binding, Mapping)
            or not isinstance(binding_checksum, str)
            or message.get("private_artifact_reused") is not reused
        ):
            raise ResearchBatchPrivateArtifactRejected(
                "Private Alpha-and-Factor child evidence is invalid"
            )
        path = Path(path_value)
        if not path.is_file():
            raise ResearchBatchPrivateArtifactRejected(
                "Private Alpha-and-Factor child artifact is missing"
            )
        metadata, canonical_binding = self._validate_private_artifact_path(
            claim,
            path,
            expected_binding=binding,
            expected_binding_checksum=binding_checksum,
        )
        if metadata.sha256 != digest:
            raise ResearchBatchPrivateArtifactRejected(
                "Private Alpha-and-Factor child checksum is invalid"
            )
        if reused:
            with self._database.transaction() as transaction:
                self._authorize_claim_in_transaction(transaction, claim)
                stored = transaction.execute(
                    """
                    SELECT binding_checksum, binding, content_sha256, byte_size
                    FROM research_batches.private_alpha_factor_artifacts
                    WHERE batch_id = %s
                    FOR KEY SHARE
                    """,
                    (claim.batch_id,),
                ).fetchone()
                if stored != {
                    "binding_checksum": binding_checksum,
                    "binding": canonical_binding,
                    "content_sha256": digest,
                    "byte_size": metadata.byte_size,
                }:
                    raise ResearchBatchPrivateArtifactRejected(
                        "Private Alpha-and-Factor reference changed"
                    )
            return
        provenance = {
            "schema_version": PRIVATE_ARTIFACT_SCHEMA_VERSION,
            "batch_id": claim.batch_id,
            "binding_checksum": binding_checksum,
            "content_sha256": digest,
        }
        staged = self._publication.stage_file(
            path,
            media_type=PRIVATE_ARTIFACT_MEDIA_TYPE,
            serialization=PRIVATE_ARTIFACT_SERIALIZATION,
            staging_authority=lambda: self._authorize_claim_staging(claim),
        )
        prepared = self._publication.prepare(
            kind=PRIVATE_ARTIFACT_PUBLICATION_KIND,
            payloads={"private_alpha_factor": staged},
            provenance=provenance,
            staging_authority=lambda: self._authorize_claim_staging(claim),
        )
        with self._database.transaction() as transaction:
            lock_publication_mutation(transaction)
            self._authorize_claim_in_transaction(transaction, claim)
            published = self._publication.record(transaction, prepared)
            inserted = transaction.execute(
                """
                INSERT INTO research_batches.private_alpha_factor_artifacts (
                    batch_id, manifest_sha256, binding_checksum, binding,
                    content_sha256, byte_size,
                    created_by_attempt_id, created_by_fence
                ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
                """,
                (
                    claim.batch_id,
                    published.manifest_sha256,
                    binding_checksum,
                    Jsonb(canonical_binding),
                    digest,
                    metadata.byte_size,
                    claim.attempt_id,
                    claim.fence,
                ),
            )
            if inserted.rowcount != 1:
                raise RuntimeError("Private Alpha-and-Factor reference was fenced")
            completed = transaction.execute(
                """
                UPDATE research_batches.task_attempts
                SET status = 'succeeded', finished_at = now()
                WHERE batch_id = %s AND batch_attempt_id = %s AND fence = %s
                  AND task_role = 'shared_alpha_factor' AND status = 'running'
                """,
                (claim.batch_id, claim.attempt_id, claim.fence),
            )
            if completed.rowcount != 1:
                raise RuntimeError("Shared Alpha-and-Factor task acknowledgement was fenced")
            progress = transaction.execute(
                """
                UPDATE research_batches.progress
                SET shared_alpha_factor_status = 'succeeded', updated_at = now()
                WHERE batch_id = %s AND shared_alpha_factor_status = 'running'
                """,
                (claim.batch_id,),
            )
            if progress.rowcount != 1:
                raise RuntimeError("Shared Alpha-and-Factor progress was fenced")

    def _validate_private_artifact_path(
        self,
        claim: _ResearchBatchClaim,
        path: Path,
        *,
        expected_binding: object,
        expected_binding_checksum: str,
    ) -> tuple[object, dict[str, object]]:
        try:
            if not isinstance(expected_binding, dict):
                raise ValueError
            binding = expected_binding
            restored_binding = AlphaFactorExecutionBinding.from_value_snapshot(binding)
            if (
                restored_binding.checksum != expected_binding_checksum
                or hashlib.sha256(canonical_json_bytes(binding)).hexdigest()
                != expected_binding_checksum
            ):
                raise ValueError
            immutable = claim.items[0][2].immutable_input
            alpha = binding.get("alpha")
            research_period = binding.get("research_period")
            if (
                (alpha is not None if not immutable.has_alpha else (
                    not isinstance(alpha, dict)
                    or alpha.get("expression") != immutable.alpha_expression
                    or alpha.get("field_bindings") != immutable.alpha_field_bindings
                ))
                or research_period
                != {
                    "first_session": immutable.data_admission.first_research_session.isoformat(),
                    "last_session": immutable.data_admission.last_research_session.isoformat(),
                }
                or binding.get("universe") != immutable.universe
                or binding.get("neutralization") != immutable.neutralization
                or binding.get("data_generation_id") != claim.data_generation_id
                or binding.get("numeric_execution_contract") != immutable.numeric_execution_contract
                or binding.get("semantic_versions") != immutable.semantic_versions
                or binding.get("semantic_versions") != SEMANTIC_VERSIONS
                or binding.get("research_kind") != immutable.research_kind
                or binding.get("label_horizons")
                != ([1, 5, 20] if immutable.research_kind == "factor_evaluation" else [])
            ):
                raise ValueError
            metadata = validate_private_alpha_factor_artifact(
                path,
                expected_batch_id=claim.batch_id,
                expected_binding=restored_binding,
                maximum_chunk_payload_bytes=(immutable.execution_plan.execution_memory_bytes),
            )
            return metadata, binding
        except (KeyError, TypeError, ValueError, json.JSONDecodeError):
            raise ResearchBatchPrivateArtifactRejected(
                "Private Alpha-and-Factor artifact binding is invalid"
            ) from None

    def _complete_item_in_transaction(
        self,
        transaction: PostgresTransaction,
        claim: _ResearchBatchClaim,
        ordinal: int,
        outcome: str,
        public_reason: str | None,
        diagnostic: ResearchBatchDiagnostic | None,
    ) -> None:
        if outcome not in {"succeeded", "failed", "cancelled"}:
            raise ValueError("Research Batch item outcome is invalid")
        self._authorize_claim_in_transaction(transaction, claim)
        if diagnostic is None and public_reason is not None:
            diagnostic = ResearchBatchDiagnostic(
                code="RESEARCH_ITEM_FAILED",
                category="execution",
                message=public_reason,
            )
        if claim.batch_kind in {"factor_evaluation", "strategy_sweep", "independent_strategies"}:
            task_role = (
                "factor" if claim.batch_kind == "factor_evaluation"
                else "independent_strategy" if claim.batch_kind == "independent_strategies"
                else "strategy"
            )
            task_attempt = transaction.execute(
                """
                UPDATE research_batches.task_attempts
                SET status = %s, finished_at = now(),
                    failure_reason = %s, failure_diagnostic = %s
                WHERE batch_id = %s AND item_ordinal = %s
                  AND batch_attempt_id = %s AND fence = %s
                  AND task_role = %s
                  AND status = 'running'
                """,
                (
                    "succeeded" if outcome == "succeeded" else "failed",
                    None if outcome == "succeeded" else (public_reason or "FactorTaskFailed"),
                    (None if outcome == "succeeded" else Jsonb(diagnostic.model_dump(mode="json"))),
                    claim.batch_id,
                    ordinal,
                    claim.attempt_id,
                    claim.fence,
                    task_role,
                ),
            )
            if task_attempt.rowcount != 1:
                if claim.batch_kind != "strategy_sweep":
                    raise RuntimeError("Research Batch task Attempt completion was fenced")
                shared = transaction.execute(
                    """
                    SELECT 1
                    FROM research_batches.task_attempts
                    WHERE batch_id = %s AND batch_attempt_id = %s AND fence = %s
                      AND task_role = 'shared_alpha_factor' AND status = 'running'
                    """,
                    (claim.batch_id, claim.attempt_id, claim.fence),
                ).fetchone()
                if shared is None:
                    raise RuntimeError("Research Batch task Attempt completion was fenced")
        updated = transaction.execute(
            """
            UPDATE research_batches.items
            SET outcome = %s,
                diagnostic = %s
            WHERE batch_id = %s AND ordinal = %s AND outcome IS NULL
            """,
            (
                outcome,
                (None if diagnostic is None else Jsonb(diagnostic.model_dump(mode="json"))),
                claim.batch_id,
                ordinal,
            ),
        )
        if updated.rowcount != 1:
            raise RuntimeError("Research Batch item task was already complete")
        if claim.batch_kind == "strategy_sweep":
            next_item = next((run for number, _, run in claim.items if number > ordinal), None)
            if next_item and (
                next_item.immutable_input.requested_end_date
                != claim.items[0][2].immutable_input.requested_end_date
            ):
                # The next attempt starts at the first unfinished member. Its score
                # cache must bind that member's actual calculation interval.
                self._release_private_artifact_in_transaction(transaction, claim.batch_id)
        progress = transaction.execute(
            """
            SELECT completed_items, total_items
            FROM research_batches.progress
            WHERE batch_id = %s
            FOR UPDATE
            """,
            (claim.batch_id,),
        ).fetchone()
        if progress is None:
            raise RuntimeError("Research Batch durable progress is missing")
        completed = int(progress["completed_items"]) + 1
        if completed > int(progress["total_items"]):
            raise RuntimeError("Research Batch durable progress exceeded its total")
        transaction.execute(
            """
            UPDATE research_batches.progress
            SET completed_items = %s, updated_at = now()
            WHERE batch_id = %s
            """,
            (completed, claim.batch_id),
        )

    def _fail_running_items(
        self,
        claim: _ResearchBatchClaim,
        error: Exception,
        *,
        diagnostic: ResearchBatchDiagnostic | None = None,
    ) -> None:
        for ordinal, _item_key, run_claim in claim.items:
            self._research_runs.fail_batch_owned_item(
                run_claim,
                error,
                authorize_batch=lambda transaction: self._authorize_claim_in_transaction(
                    transaction, claim
                ),
                complete_batch_item=lambda transaction, outcome, reason, ordinal=ordinal: (
                    self._complete_item_in_transaction(
                        transaction,
                        claim,
                        ordinal,
                        outcome,
                        reason,
                        diagnostic,
                    )
                ),
            )

    def _finish_interrupted_starting_claim(
        self,
        claim: _ResearchBatchClaim,
        error: Exception,
    ) -> bool:
        with self._database.transaction() as transaction:
            if claim.batch_kind == "strategy_sweep":
                lock_publication_mutation(transaction)
            starting = transaction.execute(
                """
                SELECT child_control_path, ordinal
                FROM research_batches.starting_claims
                WHERE id = %s AND batch_id = %s AND fence = %s
                FOR UPDATE
                """,
                (claim.attempt_id, claim.batch_id, claim.fence),
            ).fetchone()
            if starting is None:
                return False
            if not _confirm_starting_child_exited(str(starting["child_control_path"])):
                raise RuntimeError("Interrupted Batch starting child exit is not confirmed")
            incomplete = transaction.execute(
                """
                SELECT ordinal, research_run_id
                FROM research_batches.items
                WHERE batch_id = %s AND outcome IS NULL
                ORDER BY ordinal
                FOR UPDATE
                """,
                (claim.batch_id,),
            ).fetchall()
            self._research_runs.reset_incomplete_batch_owned_executions_in_transaction(
                transaction,
                claim.researcher_id,
                [str(item["research_run_id"]) for item in incomplete],
            )
            policy = (
                _factor_task_failure_policy(error)
                if claim.batch_kind == "factor_evaluation"
                else _strategy_task_failure_policy(error)
            )
            terminal = not policy.retryable or int(starting["ordinal"]) >= MAX_TASK_ATTEMPTS
            if terminal:
                diagnostic = (
                    ResearchBatchDiagnostic(
                        code="PRIVATE_ALPHA_FACTOR_ARTIFACT_REJECTED",
                        category="infrastructure",
                        message="The private Alpha-and-Factor artifact is invalid.",
                    )
                    if isinstance(error, ResearchBatchPrivateArtifactRejected)
                    else _exception_diagnostic(error)
                )
                for item in incomplete:
                    self._fail_recovered_item_in_transaction(
                        transaction,
                        researcher_id=claim.researcher_id,
                        batch_id=claim.batch_id,
                        item_ordinal=int(item["ordinal"]),
                        run_id=str(item["research_run_id"]),
                        diagnostic=diagnostic,
                    )
                if claim.batch_kind == "strategy_sweep":
                    self._release_private_artifact_in_transaction(
                        transaction,
                        claim.batch_id,
                    )
                batch_status = self._terminal_status_from_items_in_transaction(
                    transaction,
                    claim.batch_id,
                )
            else:
                batch_status = "queued"
            deleted = transaction.execute(
                """
                DELETE FROM research_batches.starting_claims
                WHERE id = %s AND batch_id = %s AND fence = %s
                """,
                (claim.attempt_id, claim.batch_id, claim.fence),
            )
            if deleted.rowcount != 1:
                raise RuntimeError("Interrupted Batch starting claim was fenced")
            self._dataset_lifecycle.release_pin_in_transaction(
                transaction,
                claim.generation_pin_id,
                owner_id=claim.attempt_id,
            )
            updated = transaction.execute(
                """
                UPDATE research_batches.batches
                SET status = %s, updated_at = now()
                WHERE id = %s AND status = 'running' AND execution_fence = %s
                """,
                (batch_status, claim.batch_id, claim.fence),
            )
            if updated.rowcount != 1:
                raise RuntimeError("Interrupted Batch starting recovery was fenced")
            return True

    def _finish_interrupted_factor_attempt(
        self,
        claim: _ResearchBatchClaim,
        error: Exception,
    ) -> None:
        policy = _factor_task_failure_policy(error)
        attempt_diagnostic = _exception_diagnostic(error)
        with self._database.transaction() as transaction:
            self._authorize_claim_in_transaction(transaction, claim)
            child = transaction.execute(
                """
                SELECT child_control_path, child_exited_at
                FROM research_batches.attempts
                WHERE id = %s AND batch_id = %s AND fence = %s
                FOR UPDATE
                """,
                (claim.attempt_id, claim.batch_id, claim.fence),
            ).fetchone()
            if (
                child is None
                or child["child_exited_at"] is None
                or not _confirm_child_exited(str(child["child_control_path"]))
            ):
                raise RuntimeError("Interrupted Factor child exit is not confirmed")
            self._close_factor_attempt_in_transaction(
                transaction,
                researcher_id=claim.researcher_id,
                batch_id=claim.batch_id,
                attempt_id=claim.attempt_id,
                fence=claim.fence,
                generation_pin_id=claim.generation_pin_id,
                policy=policy,
                diagnostic=attempt_diagnostic,
                require_expired=False,
            )

    def _finish_interrupted_strategy_attempt(
        self,
        claim: _ResearchBatchClaim,
        error: Exception,
    ) -> None:
        policy = _strategy_task_failure_policy(error)
        with self._database.transaction() as transaction:
            lock_publication_mutation(transaction)
            self._authorize_claim_in_transaction(transaction, claim)
            child = transaction.execute(
                """
                SELECT child_control_path, child_exited_at
                FROM research_batches.attempts
                WHERE id = %s AND batch_id = %s AND fence = %s
                FOR UPDATE
                """,
                (claim.attempt_id, claim.batch_id, claim.fence),
            ).fetchone()
            if (
                child is None
                or child["child_exited_at"] is None
                or not _confirm_child_exited(str(child["child_control_path"]))
            ):
                raise RuntimeError("Interrupted Strategy Sweep child exit is not confirmed")
            self._close_strategy_attempt_in_transaction(
                transaction,
                researcher_id=claim.researcher_id,
                batch_id=claim.batch_id,
                attempt_id=claim.attempt_id,
                fence=claim.fence,
                generation_pin_id=claim.generation_pin_id,
                diagnostic=_exception_diagnostic(error),
                policy=policy,
                require_expired=False,
                independent=claim.batch_kind == "independent_strategies",
            )

    def _close_strategy_attempt_in_transaction(
        self,
        transaction: PostgresTransaction,
        *,
        researcher_id: UUID,
        batch_id: str,
        attempt_id: str,
        fence: int,
        generation_pin_id: str,
        diagnostic: ResearchBatchDiagnostic,
        policy: _TaskFailurePolicy,
        require_expired: bool,
        independent: bool = False,
    ) -> None:
        tasks, incomplete, batch_attempt_ordinal = self._close_interrupted_attempt_in_transaction(
            transaction,
            researcher_id=researcher_id,
            batch_id=batch_id,
            attempt_id=attempt_id,
            fence=fence,
            diagnostic=diagnostic,
            policy=policy,
            require_expired=require_expired,
        )
        if independent:
            by_item = {int(task["item_ordinal"]): task for task in tasks}
            for item in incomplete:
                task = by_item.get(int(item["ordinal"]))
                retry_ordinal = batch_attempt_ordinal if task is None else int(task["ordinal"])
                if not policy.retryable or retry_ordinal >= MAX_TASK_ATTEMPTS:
                    self._fail_recovered_item_in_transaction(
                        transaction, researcher_id=researcher_id, batch_id=batch_id,
                        item_ordinal=int(item["ordinal"]), run_id=str(item["research_run_id"]),
                        diagnostic=diagnostic,
                    )
            self._finish_interrupted_attempt_in_transaction(
                transaction, batch_id=batch_id, attempt_id=attempt_id, fence=fence,
                generation_pin_id=generation_pin_id, release_private_artifact_when_terminal=False,
            )
            return
        if len(tasks) > 1:
            raise RuntimeError("Strategy Sweep has multiple active tasks")
        task = next(iter(tasks), None)
        retry_ordinal = batch_attempt_ordinal if task is None else int(task["ordinal"])
        exhausted = not policy.retryable or retry_ordinal >= MAX_TASK_ATTEMPTS
        if task is None and exhausted:
            transaction.execute(
                """
                UPDATE research_batches.progress
                SET shared_alpha_factor_status = 'failed', updated_at = now()
                WHERE batch_id = %s AND shared_alpha_factor_status IN ('pending', 'running')
                """,
                (batch_id,),
            )
            for item in incomplete:
                self._fail_recovered_item_in_transaction(
                    transaction,
                    researcher_id=researcher_id,
                    batch_id=batch_id,
                    item_ordinal=int(item["ordinal"]),
                    run_id=str(item["research_run_id"]),
                    diagnostic=diagnostic,
                )
        elif task is not None and task["task_role"] == "shared_alpha_factor" and not exhausted:
            reset_shared = transaction.execute(
                """
                UPDATE research_batches.progress
                SET shared_alpha_factor_status = 'pending', updated_at = now()
                WHERE batch_id = %s AND shared_alpha_factor_status = 'running'
                """,
                (batch_id,),
            )
            if reset_shared.rowcount != 1:
                raise RuntimeError("Shared Alpha-and-Factor retry progress was fenced")
        if task is not None and exhausted and task["task_role"] == "shared_alpha_factor":
            shared_diagnostic = (
                diagnostic
                if policy.attempt_reason == FACTOR_TASK_RESOURCE_EXHAUSTED_FAILURE
                else ResearchBatchDiagnostic(
                    code=(
                        "SHARED_ALPHA_FACTOR_RETRY_EXHAUSTED"
                        if policy.retryable
                        else "PRIVATE_ALPHA_FACTOR_ARTIFACT_REJECTED"
                    ),
                    category="infrastructure",
                    message=policy.public_reason,
                )
            )
            transaction.execute(
                """
                UPDATE research_batches.progress
                SET shared_alpha_factor_status = 'failed', updated_at = now()
                WHERE batch_id = %s
                """,
                (batch_id,),
            )
            for item in incomplete:
                self._fail_recovered_item_in_transaction(
                    transaction,
                    researcher_id=researcher_id,
                    batch_id=batch_id,
                    item_ordinal=int(item["ordinal"]),
                    run_id=str(item["research_run_id"]),
                    diagnostic=shared_diagnostic,
                )
        elif task is not None and exhausted and task["task_role"] == "strategy":
            selected = next(
                (item for item in incomplete if int(item["ordinal"]) == int(task["item_ordinal"])),
                None,
            )
            if selected is not None:
                item_diagnostic = (
                    diagnostic
                    if policy.attempt_reason == FACTOR_TASK_RESOURCE_EXHAUSTED_FAILURE
                    else ResearchBatchDiagnostic(
                        code=(
                            "STRATEGY_TASK_RETRY_EXHAUSTED"
                            if policy.retryable
                            else "STRATEGY_TASK_PERMANENT_FAILURE"
                        ),
                        category=("infrastructure" if policy.retryable else "execution"),
                        message=policy.public_reason,
                    )
                )
                self._fail_recovered_item_in_transaction(
                    transaction,
                    researcher_id=researcher_id,
                    batch_id=batch_id,
                    item_ordinal=int(selected["ordinal"]),
                    run_id=str(selected["research_run_id"]),
                    diagnostic=item_diagnostic,
                )
        self._finish_interrupted_attempt_in_transaction(
            transaction,
            batch_id=batch_id,
            attempt_id=attempt_id,
            fence=fence,
            generation_pin_id=generation_pin_id,
            release_private_artifact_when_terminal=True,
        )

    def _close_interrupted_attempt_in_transaction(
        self,
        transaction: PostgresTransaction,
        *,
        researcher_id: UUID,
        batch_id: str,
        attempt_id: str,
        fence: int,
        diagnostic: ResearchBatchDiagnostic,
        policy: _TaskFailurePolicy,
        require_expired: bool,
    ) -> tuple[Sequence[Mapping[str, object]], Sequence[Mapping[str, object]], int]:
        tasks = transaction.execute(
            """
            SELECT id, item_ordinal, task_role, ordinal
            FROM research_batches.task_attempts
            WHERE batch_id = %s AND batch_attempt_id = %s
              AND fence = %s AND status = 'running'
            FOR UPDATE
            """,
            (batch_id, attempt_id, fence),
        ).fetchall()
        for task in tasks:
            closed_task = transaction.execute(
                """
                UPDATE research_batches.task_attempts
                SET status = 'failed', finished_at = now(),
                    failure_reason = %s,
                    failure_diagnostic = %s
                WHERE id = %s AND status = 'running'
                """,
                (
                    policy.attempt_reason,
                    Jsonb(diagnostic.model_dump(mode="json")),
                    task["id"],
                ),
            )
            if closed_task.rowcount != 1:
                raise RuntimeError("Research Batch task Attempt closure was fenced")
        closed_attempt = transaction.execute(
            """
            UPDATE research_batches.attempts
            SET status = 'failed', heartbeat_at = now(), lease_expires_at = now(),
                finished_at = now(), failure_reason = %s,
                failure_diagnostic = %s,
                current_task_role = NULL, current_item_key = NULL,
                current_phase = NULL, completed_research_sessions = NULL,
                total_research_sessions = NULL, task_started_at = NULL,
                live_progress_updated_at = NULL
            WHERE id = %s AND batch_id = %s AND fence = %s
              AND status = 'running'
              AND (%s = false OR lease_expires_at <= clock_timestamp())
            RETURNING ordinal
            """,
            (
                policy.attempt_reason,
                Jsonb(diagnostic.model_dump(mode="json")),
                attempt_id,
                batch_id,
                fence,
                require_expired,
            ),
        )
        if closed_attempt.rowcount != 1:
            raise RuntimeError("Research Batch Attempt closure was fenced")
        closed_attempt_row = closed_attempt.fetchone()
        if closed_attempt_row is None:
            raise RuntimeError("Research Batch Attempt ordinal is missing")
        incomplete = transaction.execute(
            """
            SELECT ordinal, research_run_id
            FROM research_batches.items
            WHERE batch_id = %s AND outcome IS NULL
            ORDER BY ordinal
            FOR UPDATE
            """,
            (batch_id,),
        ).fetchall()
        self._research_runs.reset_incomplete_batch_owned_executions_in_transaction(
            transaction,
            researcher_id,
            [str(item["research_run_id"]) for item in incomplete],
        )
        return tasks, incomplete, int(closed_attempt_row["ordinal"])

    def _finish_interrupted_attempt_in_transaction(
        self,
        transaction: PostgresTransaction,
        *,
        batch_id: str,
        attempt_id: str,
        fence: int,
        generation_pin_id: str,
        release_private_artifact_when_terminal: bool,
    ) -> None:
        self._dataset_lifecycle.release_pin_in_transaction(
            transaction,
            generation_pin_id,
            owner_id=attempt_id,
        )
        remaining = transaction.execute(
            """
            SELECT count(*) AS count
            FROM research_batches.items
            WHERE batch_id = %s AND outcome IS NULL
            """,
            (batch_id,),
        ).fetchone()
        assert remaining is not None
        if int(remaining["count"]) > 0:
            status = "queued"
        else:
            status = self._terminal_status_from_items_in_transaction(transaction, batch_id)
            if release_private_artifact_when_terminal:
                self._release_private_artifact_in_transaction(transaction, batch_id)
        updated = transaction.execute(
            """
            UPDATE research_batches.batches
            SET status = %s, updated_at = now()
            WHERE id = %s AND status = 'running' AND execution_fence = %s
            """,
            (status, batch_id, fence),
        )
        if updated.rowcount != 1:
            raise RuntimeError("Research Batch recovery was fenced")

    def _close_factor_attempt_in_transaction(
        self,
        transaction: PostgresTransaction,
        *,
        researcher_id: UUID,
        batch_id: str,
        attempt_id: str,
        fence: int,
        generation_pin_id: str,
        policy: _TaskFailurePolicy,
        diagnostic: ResearchBatchDiagnostic,
        require_expired: bool,
    ) -> None:
        tasks, incomplete, batch_attempt_ordinal = (
            self._close_interrupted_attempt_in_transaction(
                transaction,
                researcher_id=researcher_id,
                batch_id=batch_id,
                attempt_id=attempt_id,
                fence=fence,
                diagnostic=diagnostic,
                policy=policy,
                require_expired=require_expired,
            )
        )
        if len(tasks) > 1:
            raise RuntimeError("Factor Batch has multiple active tasks")
        task_attempt = next(iter(tasks), None)
        retry_ordinal = (
            batch_attempt_ordinal if task_attempt is None else int(task_attempt["ordinal"])
        )
        terminal_task = not policy.retryable or retry_ordinal >= MAX_TASK_ATTEMPTS
        if policy.attempt_reason == FACTOR_TASK_RESOURCE_EXHAUSTED_FAILURE:
            for item in incomplete:
                self._fail_recovered_item_in_transaction(
                    transaction,
                    researcher_id=researcher_id,
                    batch_id=batch_id,
                    item_ordinal=int(item["ordinal"]),
                    run_id=str(item["research_run_id"]),
                    diagnostic=diagnostic,
                )
        elif task_attempt is None and terminal_task:
            for item in incomplete:
                self._fail_recovered_item_in_transaction(
                    transaction,
                    researcher_id=researcher_id,
                    batch_id=batch_id,
                    item_ordinal=int(item["ordinal"]),
                    run_id=str(item["research_run_id"]),
                    diagnostic=diagnostic,
                )
        elif task_attempt is not None and terminal_task:
            selected = next(
                (
                    item
                    for item in incomplete
                    if int(item["ordinal"]) == int(task_attempt["item_ordinal"])
                ),
                None,
            )
            if selected is not None:
                exhausted = policy.retryable and int(task_attempt["ordinal"]) >= MAX_TASK_ATTEMPTS
                item_diagnostic = (
                    diagnostic
                    if policy.attempt_reason == FACTOR_TASK_RESOURCE_EXHAUSTED_FAILURE
                    else ResearchBatchDiagnostic(
                        code=(
                            "FACTOR_TASK_RETRY_EXHAUSTED"
                            if exhausted
                            else "FACTOR_TASK_PERMANENT_FAILURE"
                        ),
                        category=("infrastructure" if exhausted else "execution"),
                        message=(
                            FACTOR_TASK_INFRASTRUCTURE_PUBLIC_REASON
                            if exhausted
                            else policy.public_reason
                        ),
                    )
                )
                self._fail_recovered_item_in_transaction(
                    transaction,
                    researcher_id=researcher_id,
                    batch_id=batch_id,
                    item_ordinal=int(selected["ordinal"]),
                    run_id=str(selected["research_run_id"]),
                    diagnostic=item_diagnostic,
                )
        self._finish_interrupted_attempt_in_transaction(
            transaction,
            batch_id=batch_id,
            attempt_id=attempt_id,
            fence=fence,
            generation_pin_id=generation_pin_id,
            release_private_artifact_when_terminal=False,
        )

    def _finish_successful_attempt(self, claim: _ResearchBatchClaim) -> None:
        with self._database.transaction() as transaction:
            if claim.batch_kind == "strategy_sweep":
                lock_publication_mutation(transaction)
            child = transaction.execute(
                """
                SELECT child_control_path, child_exited_at, child_acknowledged
                FROM research_batches.attempts
                WHERE id = %s AND batch_id = %s AND fence = %s
                FOR UPDATE
                """,
                (claim.attempt_id, claim.batch_id, claim.fence),
            ).fetchone()
            if (
                child is None
                or child["child_exited_at"] is None
                or child["child_acknowledged"] is not True
                or not _confirm_child_exited(str(child["child_control_path"]))
            ):
                raise RuntimeError("Research Batch acknowledged child exit is not confirmed")
            item_rows = transaction.execute(
                """
                SELECT research_run_id
                FROM research_batches.items
                WHERE batch_id = %s
                ORDER BY ordinal
                """,
                (claim.batch_id,),
            ).fetchall()
            run_ids = [str(row["research_run_id"]) for row in item_rows]
            child_statuses = self._research_runs.project_child_statuses_in_transaction(
                transaction,
                claim.researcher_id,
                run_ids,
            )
            statuses = [child_statuses[run_id] for run_id in run_ids]
            succeeded = sum(status == "succeeded" for status in statuses)
            terminal = sum(status in {"succeeded", "failed", "cancelled"} for status in statuses)
            if terminal != len(statuses):
                raise RuntimeError(
                    "Research Batch Attempt cannot finish before every child is terminal"
                )
            if succeeded == len(statuses):
                batch_status = "succeeded"
            elif succeeded:
                batch_status = "completed_with_failures"
            else:
                batch_status = "failed"
            finished_attempt = transaction.execute(
                """
                UPDATE research_batches.attempts
                SET status = 'succeeded', heartbeat_at = now(), lease_expires_at = now(),
                    finished_at = now(), failure_reason = NULL,
                    failure_diagnostic = NULL,
                    current_task_role = NULL, current_item_key = NULL,
                    current_phase = NULL, completed_research_sessions = NULL,
                    total_research_sessions = NULL, task_started_at = NULL,
                    live_progress_updated_at = NULL
                WHERE id = %s AND batch_id = %s AND fence = %s
                  AND status = 'running'
                """,
                (
                    claim.attempt_id,
                    claim.batch_id,
                    claim.fence,
                ),
            )
            if finished_attempt.rowcount != 1:
                raise RuntimeError("Research Batch Attempt completion was fenced")
            finished_batch = transaction.execute(
                """
                UPDATE research_batches.batches
                SET status = %s, updated_at = now()
                WHERE id = %s AND execution_fence = %s AND status = 'running'
                """,
                (batch_status, claim.batch_id, claim.fence),
            )
            if finished_batch.rowcount != 1:
                raise RuntimeError("Research Batch completion was fenced")
            if claim.batch_kind == "strategy_sweep":
                self._release_private_artifact_in_transaction(
                    transaction,
                    claim.batch_id,
                )
            self._dataset_lifecycle.release_pin_in_transaction(
                transaction,
                claim.generation_pin_id,
                owner_id=claim.attempt_id,
            )
            _refresh_progress_in_transaction(
                transaction,
                claim.batch_id,
            )

    def _release_private_artifact_in_transaction(
        self,
        transaction: PostgresTransaction,
        batch_id: str,
    ) -> None:
        row = transaction.execute(
            """
            DELETE FROM research_batches.private_alpha_factor_artifacts
            WHERE batch_id = %s
            RETURNING manifest_sha256
            """,
            (batch_id,),
        ).fetchone()
        if row is None:
            return
        self._publication.release_manifest_in_transaction(
            transaction,
            str(row["manifest_sha256"]),
            still_referenced=False,
        )

    def admission_receipt(
        self,
        researcher_id: UUID,
        request_id: str,
        fingerprint: str,
    ) -> ResearchBatchAdmissionOutcome | None:
        with self._database.transaction() as transaction:
            _lock_admission(transaction, researcher_id, request_id)
            receipt = _receipt(transaction, researcher_id, request_id)
            return (
                None
                if receipt is None
                else _admission_outcome(
                    transaction,
                    receipt,
                    researcher_id=researcher_id,
                    fingerprint=fingerprint,
                    research_runs=self._research_runs,
                    replayed=True,
                )
            )

    def _record_admission_rejection(
        self,
        researcher_id: UUID,
        command: ResearchBatchAdmissionCommand,
        issues: list[ResearchBatchAdmissionIssue],
    ) -> ResearchBatchAdmissionOutcome:
        fingerprint = _admission_fingerprint(command)
        rejected = ResearchBatchAdmissionRejectedOutcome(
            issues=issues,
            replayed=False,
        )
        with self._database.transaction() as transaction:
            _lock_admission(transaction, researcher_id, command.request_id)
            receipt = _receipt(transaction, researcher_id, command.request_id)
            if receipt is not None:
                return _admission_outcome(
                    transaction,
                    receipt,
                    researcher_id=researcher_id,
                    fingerprint=fingerprint,
                    research_runs=self._research_runs,
                    replayed=True,
                )
            transaction.execute(
                """
                INSERT INTO research_batches.admission_receipts (
                    researcher_id, request_id, request_fingerprint, batch_id, outcome
                ) VALUES (%s, %s, %s, NULL, %s)
                """,
                (
                    researcher_id,
                    command.request_id,
                    fingerprint,
                    Jsonb(
                        rejected.model_dump(
                            mode="json",
                            exclude={"replayed"},
                        )
                    ),
                ),
            )
        return rejected


def _child_commands(
    command: ResearchBatchAdmissionCommand,
) -> list[tuple[str, ResearchRunAdmissionCommand]]:
    common = {
        "folder_id": BATCH_RESEARCH_FOLDER_ID,
        "start_date": command.start_date,
        "end_date": command.end_date,
        "universe": command.universe,
    }
    if isinstance(command, FactorEvaluationBatchAdmissionCommand):
        return [
            (
                item.item_key,
                FactorEvaluationAdmissionCommand(
                    request_id=f"batch-factor-{ordinal}",
                    research_kind="factor_evaluation",
                    name=item.name,
                    formula=item.formula,
                    hypothesis=item.hypothesis,
                    neutralization=command.neutralization,
                    **common,
                ),
            )
            for ordinal, item in enumerate(command.factors, start=1)
        ]
    if isinstance(command, IndependentStrategyBatchAdmissionCommand):
        return [
            (item.item_key, (
                DirectStrategyAdmissionCommand if item.strategy_mode == "direct"
                else StrategyBacktestAdmissionCommand
            )(
                request_id=f"batch-strategy-{ordinal}", research_kind="strategy_backtest",
                **item.model_dump(exclude={"item_key"}, exclude_none=True), **common,
            ))
            for ordinal, item in enumerate(command.strategies, start=1)
        ]
    assert isinstance(command, StrategySweepBatchAdmissionCommand)
    children = []
    for ordinal, item in enumerate(command.strategies, start=1):
        if item.strategy_mode == "direct":
            child = DirectStrategyAdmissionCommand(
                request_id=f"batch-strategy-{ordinal}", research_kind="strategy_backtest",
                strategy_mode="direct", name=item.name, program=item.program,
                initial_cash_cny=item.initial_cash_cny,
                costs=item.costs,
                **{name: value for name, value in common.items() if name != "neutralization"},
            )
        else:
            signal = ({"formula": command.alpha.formula,
                       "hypothesis": command.alpha.hypothesis,
                       "neutralization": command.neutralization} if item.has_alpha else {})
            child = StrategyBacktestAdmissionCommand(
                request_id=f"batch-strategy-{ordinal}", research_kind="strategy_backtest",
                name=item.name,
                **item.model_dump(exclude={"item_key", "name"}, exclude_none=True),
                **signal,
                **{name: value for name, value in common.items() if name != "neutralization"},
            )
        children.append((item.item_key, child))
    return children


def _validate_unique_item_keys(command: ResearchBatchAdmissionCommand) -> None:
    items = (
        command.factors
        if isinstance(command, FactorEvaluationBatchAdmissionCommand)
        else command.strategies
    )
    seen: dict[str, int] = {}
    for ordinal, item in enumerate(items, start=1):
        previous = seen.get(item.item_key)
        if previous is not None:
            raise ResearchBatchAdmissionRejected(
                [
                    ResearchBatchAdmissionIssue(
                        code="DUPLICATE_ITEM_KEY",
                        field=f"items[{ordinal - 1}].item_key",
                        item_key=item.item_key,
                        message=(f"item_key conflicts with ordinal {previous}: {item.item_key}"),
                    )
                ]
            )
        seen[item.item_key] = ordinal


def _validate_duplicate_computation(
    command: ResearchBatchAdmissionCommand,
    prepared: Sequence[PreparedResearchRunAdmission],
) -> None:
    if isinstance(command, FactorEvaluationBatchAdmissionCommand):
        seen: dict[bytes, str] = {}
        for item, child in zip(command.factors, prepared, strict=True):
            identity = canonical_json_bytes(child.immutable_input.alpha_expression)
            conflicting = seen.get(identity)
            if conflicting is not None:
                raise ResearchBatchAdmissionRejected(
                    [
                        ResearchBatchAdmissionIssue(
                            code="DUPLICATE_FACTOR_EXPRESSION",
                            field="factors",
                            item_key=item.item_key,
                            message=(
                                "Canonical Factor Expression duplicates "
                                f"item_key {conflicting} and {item.item_key}"
                            ),
                        )
                    ]
                )
            seen[identity] = item.item_key
        return
    assert isinstance(command, (StrategySweepBatchAdmissionCommand,
                                IndependentStrategyBatchAdmissionCommand))
    seen_strategy: dict[bytes, str] = {}
    for item, child in zip(command.strategies, prepared, strict=True):
        identity = canonical_json_bytes({
            "strategy": child.immutable_input.strategy, "costs": child.immutable_input.costs,
            "alpha": child.immutable_input.alpha_expression,
            "neutralization": child.immutable_input.neutralization,
        })
        conflicting = seen_strategy.get(identity)
        if conflicting is not None:
            raise ResearchBatchAdmissionRejected(
                [
                    ResearchBatchAdmissionIssue(
                        code="DUPLICATE_STRATEGY_PARAMETERS",
                        field="strategies",
                        item_key=item.item_key,
                        message=(
                            "Strategy parameters duplicate "
                            f"item_key {conflicting} and {item.item_key}"
                        ),
                    )
                ]
            )
        seen_strategy[identity] = item.item_key


def _child_issues(
    command: ResearchBatchAdmissionCommand,
    ordinal: int,
    item_key: str,
    error: ResearchRunAdmissionRejected,
) -> list[ResearchBatchAdmissionIssue]:
    if isinstance(command, FactorEvaluationBatchAdmissionCommand):
        prefix = f"factors[{ordinal - 1}]"
    elif isinstance(command, StrategySweepBatchAdmissionCommand) and any(
        issue.field == "formula" for issue in error.issues
    ):
        prefix = "alpha"
    else:
        prefix = f"strategies[{ordinal - 1}]"
    return [
        ResearchBatchAdmissionIssue(
            code=issue.code,
            field=f"{prefix}.{issue.field}",
            item_key=(item_key if prefix != "alpha" else None),
            message=issue.message,
            range=issue.range,
            details=issue.details,
        )
        for issue in error.issues
    ]


def _deduplicated_issues(
    issues: Sequence[ResearchBatchAdmissionIssue],
) -> list[ResearchBatchAdmissionIssue]:
    unique: dict[bytes, ResearchBatchAdmissionIssue] = {}
    for issue in issues:
        identity = canonical_json_bytes(issue.model_dump(mode="json"))
        unique.setdefault(identity, issue)
    return list(unique.values())


def _scope(children: Sequence[PreparedResearchRunAdmission]) -> ResearchBatchStorageScope:
    if not children:
        raise ValueError("Research Batch requires child Runs")
    frozen = children[0].immutable_input
    return ResearchBatchStorageScope(
        start_date=frozen.requested_start_date,
        end_date=frozen.requested_end_date,
        universe=frozen.universe,
        neutralization=(
            frozen.neutralization if all(
                child.immutable_input.neutralization == frozen.neutralization for child in children
            ) else None
        ),
        numeric_execution_contract=frozen.numeric_execution_contract,
        semantic_versions=frozen.semantic_versions,
        data_generation_id=frozen.data_admission.generation_manifest_sha256,
        data_through_session=frozen.data_admission.data_through_session,
    )


def _admission_fingerprint(command: ResearchBatchAdmissionCommand) -> str:
    value = {
        "action": "research-batches.admit/v1",
        "command": command.model_dump(mode="json", exclude={"request_id"}),
    }
    serialized = json.dumps(value, sort_keys=True, separators=(",", ":")).encode()
    return hashlib.sha256(serialized).hexdigest()


def _cancel_fingerprint(batch_id: str) -> str:
    value = {
        "action": "research-batches.cancel/v1",
        "batch_id": batch_id,
    }
    serialized = json.dumps(value, sort_keys=True, separators=(",", ":")).encode()
    return hashlib.sha256(serialized).hexdigest()


def _lock_admission(
    transaction: PostgresTransaction,
    researcher_id: UUID,
    request_id: str,
) -> None:
    transaction.execute(
        "SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))",
        (f"research_batches.request:{researcher_id}:{request_id}",),
    ).fetchone()


def _receipt(
    transaction: PostgresTransaction,
    researcher_id: UUID,
    request_id: str,
) -> Mapping[str, object] | None:
    return transaction.execute(
        """
        SELECT request_fingerprint, batch_id, outcome
        FROM research_batches.admission_receipts
        WHERE researcher_id = %s AND request_id = %s
        """,
        (researcher_id, request_id),
    ).fetchone()


def _admission_outcome(
    transaction: PostgresTransaction,
    receipt: Mapping[str, object],
    *,
    researcher_id: UUID,
    fingerprint: str,
    research_runs: ResearchRunService,
    replayed: bool,
) -> ResearchBatchAdmissionOutcome:
    if receipt["request_fingerprint"] != fingerprint:
        raise ResearchBatchAdmissionConflict("Research Batch request_id conflicts")
    stored = receipt.get("outcome")
    if not isinstance(stored, Mapping):
        raise RuntimeError("Research Batch admission receipt outcome is invalid")
    if stored.get("outcome") == "rejected":
        return ResearchBatchAdmissionRejectedOutcome.model_validate(
            {**stored, "replayed": replayed}
        )
    batch_id = receipt.get("batch_id")
    if stored.get("outcome") != "accepted" or not isinstance(batch_id, str):
        raise RuntimeError("Research Batch accepted receipt is incomplete")
    batch = _detail_in_transaction(
        transaction,
        researcher_id,
        batch_id,
        research_runs=research_runs,
    )
    return ResearchBatchAdmissionAccepted(
        batch=batch,
        replayed=replayed,
        retry_after_seconds=research_batch_retry_after_seconds(batch.status),
    )


def _summary_in_transaction(
    transaction: PostgresTransaction,
    researcher_id: UUID,
    batch_id: str,
) -> ResearchBatchSummary:
    row = _batch_projection_row(transaction, researcher_id, batch_id)
    if row is None:
        raise RuntimeError("Research Batch projection is missing")
    return _summary_from_row(row)


def _summary_from_row(row: Mapping[str, object]) -> ResearchBatchSummary:
    return ResearchBatchSummary(
        id=str(row["id"]),
        batch_kind=str(row["batch_kind"]),
        status=str(row["status"]),
        created_at=row["created_at"],
        scope=_public_scope(row["scope"]),
        progress=_public_progress(row),
        execution_timing=_execution_timing(row),
    )


def _public_scope(value: object) -> ResearchBatchScope:
    stored = ResearchBatchStorageScope.model_validate(value)
    return ResearchBatchScope.model_validate(
        stored.model_dump(exclude={"data_generation_id", "research_scope", "source_grants"})
    )


def _detail_in_transaction(
    transaction: PostgresTransaction,
    researcher_id: UUID,
    batch_id: str,
    *,
    research_runs: ResearchRunService,
) -> ResearchBatchDetail:
    row = _batch_projection_row(transaction, researcher_id, batch_id)
    if row is None:
        raise RuntimeError("Research Batch projection is missing")
    item_rows = transaction.execute(
        """
        SELECT item.ordinal, item.item_key, item.research_run_id,
               item.dependency_role, item.outcome, item.diagnostic,
               item.run_deleted_at AS deleted_at,
               (
                   SELECT count(*)
                   FROM research_batches.task_attempts AS task_attempt
                   WHERE task_attempt.batch_id = item.batch_id
                     AND task_attempt.item_ordinal = item.ordinal
               ) AS task_attempt_count
        FROM research_batches.items AS item
        WHERE item.researcher_id = %s AND item.batch_id = %s
        ORDER BY item.ordinal
        FOR SHARE OF item
        """,
        (researcher_id, batch_id),
    ).fetchall()
    run_ids = [str(item["research_run_id"]) for item in item_rows if item["deleted_at"] is None]
    child_statuses = research_runs.project_child_statuses_in_transaction(
        transaction,
        researcher_id,
        run_ids,
    )
    attempt_row = transaction.execute(
        """
        SELECT id, ordinal, status, started_at, heartbeat_at, lease_expires_at,
               finished_at,
               failure_diagnostic, current_task_role, current_item_key,
               current_phase, completed_research_sessions,
               total_research_sessions, task_started_at,
               live_progress_updated_at,
               CURRENT_TIMESTAMP AS observed_at
        FROM research_batches.attempts
        WHERE batch_id = %s
        ORDER BY ordinal DESC
        LIMIT 1
        """,
        (batch_id,),
    ).fetchone()
    summary = _summary_in_transaction(transaction, researcher_id, batch_id)
    return ResearchBatchDetail(
        **summary.model_dump(),
        attempt=_attempt_summary(attempt_row),
        live_progress=_live_progress(attempt_row, str(row["status"])),
        items=[
            ResearchBatchItemSummary.model_validate(
                {
                    **item,
                    "status": (
                        item["outcome"]
                        if item["deleted_at"] is not None
                        else child_statuses[str(item["research_run_id"])]
                    ),
                    "run_availability": (
                        "deleted" if item["deleted_at"] is not None else "available"
                    ),
                }
            )
            for item in item_rows
        ],
    )


def _batch_projection_row(
    transaction: PostgresTransaction,
    researcher_id: UUID,
    batch_id: str,
) -> Mapping[str, object] | None:
    return transaction.execute(
        """
        SELECT batch.id, batch.batch_kind, batch.status, batch.scope,
               batch.created_at, progress.completed_items, progress.total_items,
               progress.shared_alpha_factor_status,
               timing.execution_started_at, timing.execution_finished_at,
               CURRENT_TIMESTAMP AS execution_observed_at
        FROM research_batches.batches AS batch
        JOIN research_batches.progress AS progress ON progress.batch_id = batch.id
        LEFT JOIN LATERAL (
            SELECT min(attempt.started_at) AS execution_started_at,
                   max(attempt.finished_at) AS execution_finished_at
            FROM research_batches.attempts AS attempt
            WHERE attempt.batch_id = batch.id
        ) AS timing ON true
        WHERE batch.researcher_id = %s AND batch.id = %s
        """,
        (researcher_id, batch_id),
    ).fetchone()


def _public_progress(
    row: Mapping[str, object],
) -> FactorEvaluationBatchProgress | StrategySweepBatchProgress | IndependentStrategyBatchProgress:
    if row["batch_kind"] == "factor_evaluation":
        return FactorEvaluationBatchProgress(
            completed_factor_tasks=int(row["completed_items"]),
            total_factor_tasks=int(row["total_items"]),
        )
    if row["batch_kind"] == "strategy_sweep":
        return StrategySweepBatchProgress(
            shared_alpha_factor_status=str(row["shared_alpha_factor_status"]),
            completed_strategy_tasks=int(row["completed_items"]),
            total_strategy_tasks=int(row["total_items"]),
        )
    if row["batch_kind"] == "independent_strategies":
        return IndependentStrategyBatchProgress(
            completed_strategy_tasks=int(row["completed_items"]),
            total_strategy_tasks=int(row["total_items"]),
        )
    raise RuntimeError("Research Batch Kind is invalid")


def _execution_timing(row: Mapping[str, object]) -> ResearchBatchExecutionTiming:
    started = row["execution_started_at"]
    status = str(row["status"])
    terminal = status in {"succeeded", "completed_with_failures", "failed", "cancelled"}
    finished = row["execution_finished_at"] if terminal else None
    observed = row["execution_observed_at"]
    elapsed = None
    if isinstance(started, datetime):
        boundary = finished if isinstance(finished, datetime) else observed
        if isinstance(boundary, datetime):
            elapsed = max(0.0, (boundary - started).total_seconds())
    return ResearchBatchExecutionTiming(
        started_at=started if isinstance(started, datetime) else None,
        finished_at=finished if isinstance(finished, datetime) else None,
        elapsed_seconds=elapsed,
        is_final=terminal,
    )


def _attempt_summary(
    row: Mapping[str, object] | None,
) -> ResearchBatchAttemptSummary | None:
    if row is None:
        return None
    diagnostic = row["failure_diagnostic"]
    return ResearchBatchAttemptSummary(
        id=str(row["id"]),
        number=int(row["ordinal"]),
        status=str(row["status"]),
        started_at=row["started_at"],
        finished_at=(row["finished_at"] if isinstance(row["finished_at"], datetime) else None),
        diagnostic=(
            ResearchBatchDiagnostic.model_validate(diagnostic)
            if isinstance(diagnostic, Mapping)
            else None
        ),
    )


def _live_progress(
    row: Mapping[str, object] | None,
    batch_status: str,
) -> ResearchBatchLiveProgress | None:
    if (
        row is None
        or batch_status not in {"running", "cancelling"}
        or row["status"] != "running"
        or not isinstance(row["current_task_role"], str)
        or not isinstance(row["current_phase"], str)
        or not isinstance(row["task_started_at"], datetime)
        or not isinstance(row["live_progress_updated_at"], datetime)
        or not isinstance(row["observed_at"], datetime)
        or not isinstance(row["lease_expires_at"], datetime)
        or row["lease_expires_at"] <= row["observed_at"]
    ):
        return None
    completed = row["completed_research_sessions"]
    total = row["total_research_sessions"]
    elapsed = max(0.0, (row["observed_at"] - row["task_started_at"]).total_seconds())
    percentage = 0.0
    remaining: int | None = None
    if isinstance(completed, int) and isinstance(total, int) and total > 0:
        percentage = min(100.0, max(0.0, completed / total * 100.0))
        if 0 < completed < total and elapsed > 0:
            remaining = max(1, math.ceil(elapsed / completed * (total - completed)))
    elif row["current_phase"] == "finalizing":
        percentage = 100.0
    return ResearchBatchLiveProgress(
        attempt_number=int(row["ordinal"]),
        task_role=str(row["current_task_role"]),
        item_key=(
            str(row["current_item_key"]) if isinstance(row["current_item_key"], str) else None
        ),
        phase=str(row["current_phase"]),
        completed_research_sessions=(completed if isinstance(completed, int) else None),
        total_research_sessions=total if isinstance(total, int) else None,
        estimated_percentage=percentage,
        elapsed_seconds=elapsed,
        remaining_duration_estimate_seconds=remaining,
        observed_at=row["live_progress_updated_at"],
    )


def _refresh_progress_in_transaction(
    transaction: PostgresTransaction,
    batch_id: str,
) -> None:
    rows = transaction.execute(
        """
        SELECT outcome
        FROM research_batches.items
        WHERE batch_id = %s
        ORDER BY ordinal
        """,
        (batch_id,),
    ).fetchall()
    completed = sum(row["outcome"] is not None for row in rows)
    progress = transaction.execute(
        """
        SELECT completed_items, total_items
        FROM research_batches.progress
        WHERE batch_id = %s
        FOR UPDATE
        """,
        (batch_id,),
    ).fetchone()
    if (
        progress is None
        or completed != int(progress["completed_items"])
        or len(rows) != int(progress["total_items"])
    ):
        raise RuntimeError("Research Batch durable progress is inconsistent")
    transaction.execute(
        """
        UPDATE research_batches.progress
        SET updated_at = now()
        WHERE batch_id = %s
        """,
        (batch_id,),
    )


def _live_session_counts(
    event: Mapping[str, object],
) -> tuple[int | None, int | None]:
    completed = event.get("completed_research_sessions")
    total = event.get("total_research_sessions")
    if completed is None and total is None:
        return None, None
    if (
        not isinstance(completed, int)
        or isinstance(completed, bool)
        or not isinstance(total, int)
        or isinstance(total, bool)
        or total <= 0
        or completed < 0
        or completed > total
    ):
        raise RuntimeError("Research Batch live session progress is invalid")
    return completed, total


def _message_diagnostic(message: Mapping[str, object]) -> ResearchBatchDiagnostic:
    category = str(message.get("category"))
    public_messages = {
        "Factor item calculation failed.",
        "Strategy item calculation failed.",
        "Shared Alpha-and-Factor calculation failed.",
    }
    candidate = str(message.get("message"))
    # User program diagnostics contain only the bounded guest error and its
    # source identity/location. Never expose arbitrary trusted-worker errors.
    program_error = (
        message.get("error_type") == "StrategyProgramError"
        and candidate.startswith("program ")
        and len(candidate) <= 512
    )
    program_failure = item_failure_error(message) if program_error else None
    public_message = (
        candidate if candidate in public_messages
        else "Research Batch item execution failed."
    )
    code = (
        "RESEARCH_ITEM_CALCULATION_FAILED" if category == "calculation"
        else "RESEARCH_ITEM_EXECUTION_FAILED"
    )
    if isinstance(program_failure, StrategyProgramFailure):
        public_message = program_failure.public_reason
        code = program_failure.code or code
    return ResearchBatchDiagnostic(
        code=code,
        category="calculation" if category == "calculation" else "execution",
        message=public_message,
    )


def _factor_task_failure_policy(error: Exception) -> _TaskFailurePolicy:
    if isinstance(error, (MemoryError, ResearchExecutionResourceExhausted)):
        return _TaskFailurePolicy(
            attempt_reason=FACTOR_TASK_RESOURCE_EXHAUSTED_FAILURE,
            public_reason="Research Batch execution exceeded its resource limit.",
            retryable=False,
        )
    if isinstance(
        error,
        (
            ResearchBatchChildLost,
            PublicationUnavailableError,
            OperationalError,
            PoolTimeout,
            ConnectionError,
            TimeoutError,
        ),
    ):
        return _TaskFailurePolicy(
            attempt_reason=FACTOR_TASK_INFRASTRUCTURE_FAILURE,
            public_reason=FACTOR_TASK_INFRASTRUCTURE_PUBLIC_REASON,
            retryable=True,
        )
    return _TaskFailurePolicy(
        attempt_reason=FACTOR_TASK_PERMANENT_FAILURE,
        public_reason=FACTOR_TASK_PERMANENT_PUBLIC_REASON,
        retryable=False,
    )


def _strategy_task_failure_policy(error: Exception) -> _TaskFailurePolicy:
    if isinstance(error, ResearchBatchPrivateArtifactRejected):
        return _TaskFailurePolicy(
            attempt_reason=FACTOR_TASK_PERMANENT_FAILURE,
            public_reason="The private Alpha-and-Factor artifact is invalid.",
            retryable=False,
        )
    return _factor_task_failure_policy(error)


def _exception_diagnostic(error: Exception) -> ResearchBatchDiagnostic:
    if isinstance(error, (MemoryError, ResearchExecutionResourceExhausted)):
        return ResearchBatchDiagnostic(
            code="RESEARCH_BATCH_RESOURCE_EXHAUSTED",
            category="resource_exhausted",
            message="Research Batch execution exceeded its resource limit.",
        )
    if _factor_task_failure_policy(error).retryable:
        return ResearchBatchDiagnostic(
            code="RESEARCH_BATCH_INFRASTRUCTURE_UNAVAILABLE",
            category="infrastructure",
            message="Research Batch execution lost required infrastructure.",
        )
    return ResearchBatchDiagnostic(
        code="RESEARCH_BATCH_EXECUTION_FAILED",
        category="execution",
        message="Research Batch execution failed.",
    )


def _cursor_secret(transaction: PostgresTransaction) -> bytes:
    row = transaction.execute(
        "SELECT secret FROM research_batches.cursor_secrets WHERE singleton = 1",
        (),
    ).fetchone()
    if row is None or not isinstance(row.get("secret"), str):
        raise RuntimeError("Research Batch cursor secret is unavailable")
    try:
        secret = bytes.fromhex(str(row["secret"]))
    except ValueError as error:
        raise RuntimeError("Research Batch cursor secret is invalid") from error
    if len(secret) != 32:
        raise RuntimeError("Research Batch cursor secret is invalid")
    return secret


def _cursor_fernet(secret: bytes) -> Fernet:
    return Fernet(urlsafe_b64encode(secret))


def _encode_cursor(
    summary: ResearchBatchSummary,
    *,
    secret: bytes,
    researcher_id: UUID,
) -> str:
    payload = json.dumps(
        {
            "researcher_id": str(researcher_id),
            "created_at": summary.created_at.isoformat(),
            "id": summary.id,
            "order": "created_at_desc_id_asc",
        },
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return _cursor_fernet(secret).encrypt(payload).decode("ascii")


def _decode_cursor(
    cursor: str | None,
    *,
    secret: bytes,
    researcher_id: UUID,
) -> tuple[datetime | None, str | None]:
    if cursor is None:
        return None, None
    try:
        plaintext = _cursor_fernet(secret).decrypt(cursor.encode("ascii"))
        value = json.loads(plaintext.decode("utf-8"))
        if (
            not isinstance(value, dict)
            or set(value) != {"researcher_id", "created_at", "id", "order"}
            or value["researcher_id"] != str(researcher_id)
            or not isinstance(value["id"], str)
            or not value["id"]
            or value["order"] != "created_at_desc_id_asc"
        ):
            raise ValueError
        created_at = datetime.fromisoformat(str(value["created_at"]))
        if created_at.tzinfo is None:
            raise ValueError
        return created_at, value["id"]
    except (
        InvalidToken,
        UnicodeError,
        json.JSONDecodeError,
        ValueError,
        TypeError,
    ):
        raise ResearchBatchInvalidCursor("Research Batch cursor is invalid") from None
