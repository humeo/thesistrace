"""Run a pinned tracking advance through the same supervised strategy engine as a backtest."""

from copy import deepcopy
from datetime import UTC, datetime
from decimal import Decimal

from psycopg.types.json import Jsonb

from thesistrace.publication import JsonPayload, PublicationUnavailableError
from thesistrace.research_access import ResearchActor
from thesistrace.research_authoring.experiments import ExperimentCommand
from thesistrace.research_authoring.plans import signal_locations
from thesistrace.research_errors import ResearchOperationError
from thesistrace.research_run.evidence import ResultEvidence
from thesistrace.research_run.execution import (
    ResearchExecutionCancelled,
    ResearchExecutionError,
    ResearchExecutionMemoryExceeded,
    ResearchExecutionRequest,
    ResearchExecutionResourceExhausted,
    SupervisedResearchExecutor,
)
from thesistrace.research_run.planning import ResearchChunkCapacityError
from thesistrace.research_run.reporting import report_tables
from thesistrace.research_run.service import ResearchRunAdmissionRejected
from thesistrace.research_run.versions import record_result
from thesistrace.strategy_evidence import strategy_event_payload_names


class TrackingCapacity(ResearchExecutionResourceExhausted):
    def __init__(self, required):
        self.required = required
        super().__init__("Accepted strategy exceeds available worker capacity")


class ForwardWorker:
    def __init__(self, database, experiments, runs, publication, data_mount, memory_bytes):
        self.database, self.experiments, self.runs, self.publication = (
            database,
            experiments,
            runs,
            publication,
        )
        self.executor = SupervisedResearchExecutor(data_mount, execution_memory_bytes=memory_bytes)

    def process_next(self, *, capacity, on_claim=None, emit=None):
        # The connection holds the claim through child exit. If a Worker dies,
        # PostgreSQL releases it, so recovery can identify an abandoned job.
        # Reassess blocked targets without executing them. Only a new explicit
        # refresh can move a previously blocked advance back into the queue.
        with self.database.transaction() as tx:
            tx.execute(
                "UPDATE daily_tracks.session_progressions SET provenance=jsonb_set(provenance,"
                "'{capacity_ready}',to_jsonb((provenance->>'required_bytes')::bigint<=%s)) "
                "WHERE status='blocked' AND provenance ? 'required_bytes' AND "
                "(provenance->>'capacity_ready')::boolean IS DISTINCT FROM "
                "((provenance->>'required_bytes')::bigint<=%s)",
                (capacity, capacity),
            )
        with self.database.transaction() as lease:
            jobs = lease.execute(
                "SELECT j.id,j.track_id FROM daily_tracks.session_progressions j "
                "JOIN daily_tracks.tracks t ON t.id=j.track_id WHERE t.first_session IS NOT NULL "
                "AND j.status IN ('queued','running','stopping') ORDER BY j.queue_position,j.id"
            ).fetchall()
            for job in jobs:
                locked = lease.execute(
                    "SELECT pg_try_advisory_xact_lock(hashtextextended(%s,0)) AS ok",
                    ("forward/job/" + job["id"],),
                ).fetchone()["ok"]
                if not locked:
                    continue
                with self.database.transaction() as tx:
                    track = tx.execute(
                        "SELECT * FROM daily_tracks.tracks WHERE id=%s FOR UPDATE",
                        (job["track_id"],),
                    ).fetchone()
                    row = tx.execute(
                        "SELECT * FROM daily_tracks.session_progressions WHERE id=%s FOR UPDATE",
                        (job["id"],),
                    ).fetchone()
                    if (
                        not track
                        or not row
                        or row["status"] not in {"queued", "running", "stopping"}
                    ):
                        continue
                    if row["status"] == "stopping" or track["status"] == "stopping":
                        self._cancel(tx, track, row)
                        return True
                    if row["status"] == "running":
                        self._block(
                            tx,
                            track,
                            row,
                            "TEMPORARILY_UNAVAILABLE",
                            "Previous tracking worker disconnected",
                        )
                        return True
                    tx.execute(
                        "UPDATE daily_tracks.session_progressions SET status='running' WHERE id=%s",
                        (row["id"],),
                    )
                    track["execution_fence"] = tx.execute(
                        "UPDATE daily_tracks.tracks SET execution_fence=execution_fence+1 "
                        "WHERE id=%s "
                        "RETURNING execution_fence",
                        (track["id"],),
                    ).fetchone()["execution_fence"]
                    self._advance_state(tx, track, row, "running")
                    predecessor = None
                    if track["result_ref"]:
                        predecessor = tx.execute(
                            "SELECT terminal_strategy_state,data_generation_id "
                            "FROM daily_tracks.session_checkpoints "
                            "WHERE track_id=%s AND manifest_sha256=%s",
                            (track["id"], track["result_ref"]),
                        ).fetchone()
                if on_claim:
                    on_claim(track["id"], row["id"])
                try:
                    self._execute(track, row, predecessor, capacity, emit or (lambda _: None))
                except (
                    ResearchExecutionError,
                    ResearchOperationError,
                    PublicationUnavailableError,
                ) as error:
                    with self.database.transaction() as tx:
                        current = tx.execute(
                            "SELECT * FROM daily_tracks.tracks WHERE id=%s FOR UPDATE",
                            (track["id"],),
                        ).fetchone()
                        if (
                            not current
                            or current["result_ref"] != track["result_ref"]
                            or current["execution_fence"] != track["execution_fence"]
                        ):
                            return True
                        if current["status"] == "stopping":
                            self._cancel(tx, current, row)
                        elif isinstance(error, (TrackingCapacity, ResearchExecutionMemoryExceeded)):
                            # An observed OOM proves the prior capacity was insufficient.
                            # A larger worker may try again after a new manual refresh.
                            required = (
                                error.required
                                if isinstance(error, TrackingCapacity)
                                else capacity + 1
                            )
                            tx.execute(
                                "UPDATE daily_tracks.session_progressions SET "
                                "provenance=provenance || %s WHERE id=%s",
                                (
                                    Jsonb({"capacity_ready": False, "required_bytes": required}),
                                    job["id"],
                                ),
                            )
                            self._block(tx, current, row, "QUOTA_EXCEEDED", str(error))
                        else:
                            code = (
                                "TEMPORARILY_UNAVAILABLE"
                                if isinstance(
                                    error,
                                    (
                                        ResearchExecutionResourceExhausted,
                                        PublicationUnavailableError,
                                    ),
                                )
                                else "EXECUTION_FAILED"
                            )
                            self._block(
                                tx,
                                current,
                                row,
                                code,
                                str(error)[:512] or "Strategy execution failed",
                            )
                return True
        return False

    def prepare_interval(self, track, job, capacity):
        origin = track["origin"]
        plan = deepcopy(origin["plan"])
        for name, parent, key, _ in signal_locations(plan["task"]):
            parent[key] = origin["resolved_signals"][name]["definition"]
        target = job["provenance"]["target"]
        request = ExperimentCommand(
            request_id=job["id"],
            plan=plan,
            run={
                "initial_state": origin["calculation_initial_state"],
                "data_ref": target["data_ref"],
                "period": {
                    "decision_from": target["from_session"],
                    "decision_to": target["through_session"],
                },
            },
        )
        command, frozen, snapshot = self.experiments.prepare_execution(
            ResearchActor.owner(track["researcher_id"]), request
        )
        if (
            frozen.plan_ref != origin["plan_ref"]
            or snapshot.generation_manifest_sha256 != job["planning_data_generation_id"]
        ):
            raise ResearchExecutionError("Tracking plan or market generation changed")
        if frozen.program_terms is None:
            command = command.model_copy(
                update={"config": {**command.config, "forward_plan_ref": frozen.plan_ref}}
            )
        else:
            frozen = frozen.model_copy(
                update={
                    "program_terms": {**frozen.program_terms, "forward_plan_ref": frozen.plan_ref}
                }
            )
        try:
            return self.runs.prepare_child_admission(
                track["researcher_id"],
                command,
                dataset=snapshot,
                research_plan=frozen,
                execution_memory_bytes=capacity,
            ).immutable_input
        except ResearchRunAdmissionRejected as error:
            cause = error.__cause__
            if isinstance(cause, ResearchChunkCapacityError) and cause.required_bytes:
                raise TrackingCapacity(cause.required_bytes) from error
            raise ResearchExecutionError(error.issues[0].message) from error

    def _execute(self, track, job, checkpoint, capacity, emit):
        previous = checkpoint["terminal_strategy_state"] if checkpoint else None
        if track["result_ref"] and (not previous or not previous.get("continuation")):
            raise ResearchExecutionError("Published tracking checkpoint is unavailable")
        immutable = self.prepare_interval(track, job, capacity)
        if immutable.execution_plan.estimated_peak_bytes > capacity:
            raise TrackingCapacity(immutable.execution_plan.estimated_peak_bytes)

        def cancelled():
            with self.database.transaction() as tx:
                state = tx.execute(
                    "SELECT status,execution_fence FROM daily_tracks.tracks WHERE id=%s",
                    (track["id"],),
                ).fetchone()
            return (
                not state
                or state["status"] != "active"
                or state["execution_fence"] != track["execution_fence"]
            )

        evidence = ResultEvidence(immutable)
        if previous:
            evidence.restore_closing_performance(previous["closing_performance"])
        execution = self.executor.execute(
            ResearchExecutionRequest(
                track["id"],
                job["id"],
                job["planning_data_generation_id"],
                immutable,
                forward_continuation={
                    "state": previous["continuation"],
                    "data_generation_id": checkpoint["data_generation_id"],
                }
                if previous
                else None,
            ),
            cancel_requested=cancelled,
            emit=emit,
        )
        try:
            with self.publication.staging():
                while True:
                    chunk = execution.chunk
                    evidence.append_forward_chunk(chunk, self.publication)
                    if chunk["final"]:
                        break
                    execution.advance(cancel_requested=cancelled)
                assembled = evidence.finish(chunk["final_values"], batch=False)
                payloads = dict(assembled.payloads)
                report = payloads["research_report"].value
                if previous:
                    report["previous_close_nav"] = previous["closing_nav"]
                    baseline = previous["benchmark_baseline"]
                    report["benchmark_baseline"] = baseline
                    basis = baseline["level"] if baseline else None
                    report["return_baseline"] = previous["return_baseline"]
                    last = report["benchmark_levels"].get(job["target_end_session"].isoformat())
                    start = track["first_session"].isoformat()
                    for metric in report["summary"]:
                        metric["period_from"] = start
                        if metric["metric_id"] == "total_return":
                            amount = Decimal(report["return_baseline"]["net_asset_value"])
                            nav = Decimal(
                                chunk["final_values"]["terminal_strategy_state"]["net_nav"]
                            )
                            metric["value"] = float(nav / amount - 1)
                        if metric["metric_id"] == "benchmark_return":
                            metric["value"] = (
                                float(Decimal(last) / Decimal(str(basis)) - 1)
                                if last and basis
                                else None
                            )
                            metric["reason"] = (
                                "benchmark_close_unavailable" if metric["value"] is None else None
                            )
                    report["coverage"]["window"]["from"] = start
                    for desc in report["tables"]:
                        if desc["name"] in {"portfolio_summary", "portfolio_daily_account"}:
                            desc["window"]["from"] = start
                report["tables"].append(
                    {
                        **report_tables()["input_versions"],
                        "window": report["coverage"]["window"],
                        "availability": "available",
                        "expires_at": None,
                        "evidence_ref": None,
                    }
                )
                payloads["research_report"] = JsonPayload(report)
                provenance = {
                    "forward_test_id": track["id"],
                    "advance_id": job["id"],
                    **job["provenance"]["target"],
                }
                prepared = self.publication.prepare(
                    kind="research.result", payloads=payloads, provenance=provenance
                )
                assembled.enforce_budget(prepared.exact_bytes)
                with self.database.transaction() as tx:
                    locked = tx.execute(
                        "SELECT status,result_ref,execution_fence FROM daily_tracks.tracks "
                        "WHERE id=%s FOR UPDATE",
                        (track["id"],),
                    ).fetchone()
                    if (
                        not locked
                        or locked["status"] != "active"
                        or locked["result_ref"] != track["result_ref"]
                        or locked["execution_fence"] != track["execution_fence"]
                    ):
                        raise ResearchExecutionCancelled("Tracking publication was fenced")
                    ref = record_result(
                        self.publication,
                        tx,
                        prepared,
                        job["provenance"]["target"]["data_ref"],
                        expiring_payloads=strategy_event_payload_names(payloads),
                    )
                    state = {
                        "continuation": chunk["continuation"],
                        "closing_performance": evidence.closing_performance(),
                        "return_baseline": report["return_baseline"],
                        "benchmark_baseline": report["benchmark_baseline"],
                        "closing_nav": chunk["final_values"]["terminal_strategy_state"][
                            "last_daily_observation"
                        ]["net_nav"],
                    }
                    tx.execute(
                        "INSERT INTO daily_tracks.session_checkpoints(manifest_sha256,track_id,"
                        "progression_id,"
                        "predecessor_manifest_sha256,boundary_session,terminal_strategy_state,"
                        "data_generation_id,provenance) "
                        "VALUES(%s,%s,%s,%s,%s,%s,%s,%s)",
                        (
                            ref.manifest_sha256,
                            track["id"],
                            job["id"],
                            track["result_ref"],
                            job["target_end_session"],
                            Jsonb(state),
                            job["planning_data_generation_id"],
                            Jsonb(provenance),
                        ),
                    )
                    tx.execute(
                        "UPDATE daily_tracks.session_progressions SET status='succeeded',"
                        "checkpoint_manifest_sha256=%s,"
                        "finished_at=now() WHERE id=%s",
                        (ref.manifest_sha256, job["id"]),
                    )
                    gap = job["provenance"]["after_target_gap"]
                    tx.execute(
                        "UPDATE daily_tracks.tracks SET decision_through=%s,result_ref=%s,"
                        "status=%s,blocked_reason=%s,"
                        "missing_input=%s WHERE id=%s",
                        (
                            job["target_end_session"],
                            ref.manifest_sha256,
                            "blocked" if gap else "active",
                            "INPUT_NOT_READY" if gap else None,
                            Jsonb(gap) if gap else None,
                            track["id"],
                        ),
                    )
                    self._advance_state(tx, track, job, "succeeded")
                execution.acknowledge(cancel_requested=lambda: False)
        finally:
            execution.close()

    @staticmethod
    def _advance_state(tx, track, job, state):
        advance = {
            "state": state,
            "target": job["provenance"]["target"],
            "updated_at": datetime.now(UTC).isoformat(),
        }
        tx.execute(
            "UPDATE daily_tracks.tracks SET last_advance=%s WHERE id=%s",
            (Jsonb(advance), track["id"]),
        )

    def _block(self, tx, track, job, code, message):
        tx.execute(
            "UPDATE daily_tracks.session_progressions SET status='blocked' WHERE id=%s AND "
            "status='running' RETURNING id",
            (job["id"],),
        )
        reason = {"code": code, "message": message, "retryable": True}
        tx.execute(
            "UPDATE daily_tracks.tracks SET status='blocked',execution_fence=execution_fence+1,"
            "blocked_progression_id=%s,"
            "blocked_reason=%s,"
            "missing_input=%s WHERE id=%s",
            (job["id"], code, Jsonb(reason), track["id"]),
        )
        self._advance_state(tx, track, job, "blocked")

    def _cancel(self, tx, track, job):
        tx.execute(
            "UPDATE daily_tracks.session_progressions SET status='cancelled',finished_at=now() "
            "WHERE id=%s",
            (job["id"],),
        )
        tx.execute("UPDATE daily_tracks.tracks SET status='stopped' WHERE id=%s", (track["id"],))
        self._advance_state(tx, track, job, "cancelled")
