"""Atomic batches of experiments with one snapshot, decision interval and universe."""

from contextlib import contextmanager
from datetime import datetime
from hashlib import sha256

from psycopg import OperationalError
from psycopg_pool import PoolTimeout
from pydantic import BaseModel, ConfigDict, TypeAdapter, ValidationError, model_validator

from thesistrace.data.generation_store import GenerationStoreError
from thesistrace.publication.serialization import canonical_json_bytes
from thesistrace.research_access import ResearchScope
from thesistrace.research_authoring.experiments import ExperimentCommand, _request_fingerprint
from thesistrace.research_batch.models import ResearchBatchCancelCommand
from thesistrace.research_batch.service import (
    ResearchBatchAdmissionConflict,
    ResearchBatchAdmissionRejected,
    ResearchBatchCancelConflict,
    ResearchBatchCancelIdempotencyConflict,
    ResearchBatchTemporarilyUnavailable,
)
from thesistrace.research_contract import input_field_names, validate_tool_input
from thesistrace.research_definition import RESEARCH_UNIVERSES
from thesistrace.research_errors import (
    ErrorResponse,
    Issue,
    ResearchOperationError,
    ResourceId,
    json_pointer,
)
from thesistrace.research_folder.service import BATCH_RESEARCH_FOLDER_ID
from thesistrace.research_kernel.daily_strategy import decision_due
from thesistrace.research_run.lists import ExperimentPage
from thesistrace.research_run.service import (
    ResearchRunAdmissionRejected,
    ResearchRunTemporarilyUnavailable,
)
from thesistrace.researcher.quota import QuotaPolicyUnavailable

STATES = ("queued", "running", "succeeded", "failed", "cancelling", "cancelled")


def invalid_batch_input(arguments, location):
    safe = input_field_names("submit_research_batch")
    path = json_pointer([x if isinstance(x, int) or x in safe else "*" for x in location])
    key = None
    if len(location) > 1 and location[0] == "items" and isinstance(location[1], int):
        try:
            key = TypeAdapter(ResourceId).validate_python(
                arguments["items"][location[1]]["item_key"]
            )
        except (ValidationError, IndexError, KeyError, TypeError):
            pass
    message = "Batch request does not satisfy the input contract"
    return ErrorResponse.from_code(
        "INVALID_INPUT",
        message,
        path=path,
        issues=[
            Issue(code="INVALID_INPUT", message=message, path=path, item_key=key),
        ],
    )


class BatchCommand(BaseModel):
    model_config = ConfigDict(extra="forbid")
    request_id: ResourceId
    batch_kind: str
    scope: dict
    items: list[dict]

    @model_validator(mode="before")
    @classmethod
    def contract(cls, value):
        validate_tool_input("submit_research_batch", value)
        return value


class BatchQuery(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: ResourceId


class BatchCancel(BatchQuery):
    request_id: ResourceId


class BatchListQuery(BaseModel):
    model_config = ConfigDict(extra="forbid")
    filters: dict | None = None
    limit: int = 20
    cursor: str | None = None

    @model_validator(mode="before")
    @classmethod
    def contract(cls, value):
        validate_tool_input("list_research_batches", value)
        return value


class BatchReceipt(BaseModel):
    request_id: str
    replayed: bool
    batch_id: str
    state: str = "queued"
    items: list[dict]
    poll_after_ms: int = 2000


class BatchDetail(BaseModel):
    batch_id: str
    batch_kind: str
    state: str
    created_at: datetime
    scope: dict
    progress: dict
    counts: dict[str, int]
    items: list[dict]


class BatchCancelReceipt(BaseModel):
    request_id: str
    replayed: bool
    batch_id: str
    state: str


@contextmanager
def batch_errors():
    try:
        yield
    except ResearchBatchAdmissionConflict as error:
        raise ResearchOperationError(
            "IDEMPOTENCY_CONFLICT", "Request identifies a different batch"
        ) from error
    except ResearchBatchCancelIdempotencyConflict as error:
        raise ResearchOperationError("IDEMPOTENCY_CONFLICT", str(error)) from error
    except ResearchBatchCancelConflict as error:
        raise ResearchOperationError("STATE_CONFLICT", str(error)) from error
    except (ResearchRunAdmissionRejected, ResearchBatchAdmissionRejected) as error:
        issue = error.issues[0]
        if issue.code == "DAILY_RUN_QUOTA_EXCEEDED":
            raise ResearchOperationError("QUOTA_EXCEEDED", issue.message) from error
        raise ResearchOperationError("INVALID_PLAN", issue.message) from error
    except (
        OperationalError,
        PoolTimeout,
        QuotaPolicyUnavailable,
        GenerationStoreError,
        ResearchRunTemporarilyUnavailable,
        ResearchBatchTemporarilyUnavailable,
    ) as error:
        raise ResearchOperationError(
            "TEMPORARILY_UNAVAILABLE", "Batch storage is unavailable"
        ) from error


def member_error(error, item, index):
    diagnostic = error.response.error

    def path_for(path):
        if path in ("/run", "/run/data_ref"):
            return "/scope"
        if path.startswith("/run/period"):
            return "/scope" + path.removeprefix("/run")
        path = path.removeprefix("/run")
        if "plan_ref" in item["plan"] and path.startswith("/plan"):
            path = "/plan/plan_ref"
        return f"/items/{index}" + path

    path = path_for(diagnostic.path or "/plan")
    issues = [
        issue.model_copy(update={"path": path_for(issue.path), "item_key": item["item_key"]})
        for issue in diagnostic.issues
    ]
    return ResearchOperationError(
        diagnostic.code,
        diagnostic.message,
        path=path,
        issues=issues
        or [
            Issue(
                code=diagnostic.code,
                path=path,
                item_key=item["item_key"],
                message=diagnostic.message,
            )
        ],
    )


def member_command(scope, item):
    run = {"period": scope["period"]}
    run.update({k: item[k] for k in ("initial_state", "evidence_level") if k in item})
    return ExperimentCommand(
        request_id=item["item_key"],
        folder_id=BATCH_RESEARCH_FOLDER_ID,
        run=run,
        **{k: item[k] for k in ("plan", "name", "hypothesis", "derived_from") if k in item},
    )


def validate_member(kind, universe, executable, frozen, snapshot):
    task = frozen.definition["task"]
    expected = "factor_evaluation" if kind == "factor_evaluation" else "strategy_backtest"
    if task["kind"] != expected:
        raise ResearchOperationError(
            "INVALID_PLAN", "Member has the wrong task kind", path="/plan/task/kind"
        )
    if executable.universe != universe:
        raise ResearchOperationError(
            "INVALID_PLAN", "Member universe differs from the batch", path="/plan/task"
        )
    if task["kind"] == "factor_evaluation":
        return
    strategy = task["strategy"]
    policy = strategy["policy"]
    if policy["kind"] == "buy_notional":
        terms = executable.config
        dates = [
            d.isoformat()
            for d in snapshot.research_sessions
            if terms["period"]["decision_from"] <= d.isoformat() <= terms["period"]["decision_to"]
        ]
        sessions = {day for i, day in enumerate(dates) if decision_due(terms, day, i)}
        if not snapshot.asset_in_universe(universe, "equity:" + policy["asset"], sessions):
            raise ResearchOperationError(
                "INVALID_PLAN",
                "Asset membership is unverified on a decision day",
                path="/plan/task/strategy/policy/asset",
            )


class ResearchBatches:
    def __init__(self, lifecycle, experiments, runs, database, pages):
        self.lifecycle = lifecycle
        self.experiments = experiments
        self.runs = runs
        self.database = database
        self.pages = pages

    def submit(self, actor, command):
        actor.require(ResearchScope.RESEARCH_EXECUTE)
        owner = actor.researcher_id
        scope = command.scope
        universe = scope["universe_ref"]
        if universe not in RESEARCH_UNIVERSES:
            raise ResearchOperationError(
                "INVALID_PLAN", "Unknown batch universe", path="/scope/universe_ref"
            )
        children = [member_command(scope, item) for item in command.items]
        keys = [child.request_id for child in children]
        if len(keys) != len(set(keys)):
            index = next(i for i, k in enumerate(keys) if k in keys[:i])
            raise member_error(
                ResearchOperationError("INVALID_INPUT", "Duplicate member key", path="/item_key"),
                command.items[index],
                index,
            )
        fingerprint = sha256(
            canonical_json_bytes(
                [
                    command.batch_kind,
                    universe,
                    [
                        (k, _request_fingerprint(child))
                        for k, child in zip(keys, children, strict=True)
                    ],
                ]
            )
        ).hexdigest()
        with batch_errors():
            outcome = self.lifecycle.admission_receipt(owner, command.request_id, fingerprint)
            if outcome is None:
                prepared = []
                selection = None
                preview_ref = None
                for index, (item, child) in enumerate(zip(command.items, children, strict=True)):
                    try:
                        executable, frozen, snapshot = self.experiments.prepare_execution(
                            actor, child, scope_universe=universe, selected_data_ref=preview_ref
                        )
                        preview_ref = frozen.run["data_ref"]
                        validate_member(command.batch_kind, universe, executable, frozen, snapshot)
                        if command.batch_kind == "strategy_sweep":
                            policy = frozen.definition["task"]["strategy"]["policy"]
                            name = (
                                "selection"
                                if policy["kind"] == "top_k_equal_weight"
                                else policy.get("modules", {})
                                .get("alpha", {})
                                .get("params", {})
                                .get("signal")
                            )
                            signal = frozen.signals.get(name) if name else None
                            if not signal or selection is not None and signal != selection:
                                raise ResearchOperationError(
                                    "INVALID_PLAN",
                                    "Sweep members must share a signal",
                                    path="/plan/task/strategy/policy",
                                )
                            selection = signal
                        prepared.append(
                            self.runs.prepare_child_admission(
                                owner, executable, dataset=snapshot, research_plan=frozen
                            )
                        )
                    except ResearchOperationError as error:
                        raise member_error(error, item, index) from error
                    except ResearchRunAdmissionRejected as error:
                        issue = error.issues[0]
                        raise member_error(
                            ResearchOperationError("INVALID_PLAN", issue.message, path="/plan"),
                            item,
                            index,
                        ) from error
                outcome = self.lifecycle.admit_prepared(
                    owner,
                    command,
                    fingerprint,
                    snapshot,
                    keys,
                    prepared,
                    research_scope={
                        **scope, "data_ref": preview_ref, "period": frozen.run["period"],
                    },
                )
            if outcome.replayed and any(child.uses_sources() for child in children):
                with self.database.transaction() as tx:
                    row = tx.execute(
                        "SELECT scope->'source_grants' AS grants FROM research_batches.batches "
                        "WHERE researcher_id=%s AND id=%s",
                        (owner, outcome.batch.id),
                    ).fetchone()
                for child in children:
                    self.experiments.authorize_replay(actor, child, row["grants"])
            return BatchReceipt(
                request_id=command.request_id,
                batch_id=outcome.batch.id,
                replayed=outcome.replayed,
                items=[
                    {"item_key": i.item_key, "experiment_id": i.research_run_id}
                    for i in outcome.batch.items
                ],
            )

    def get(self, actor, batch_id):
        actor.require(ResearchScope.RESEARCH_READ)
        with batch_errors(), self.database.transaction() as tx:
            tx.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
            row = tx.execute(
                "SELECT id,batch_kind,status,created_at,scope->'research_scope' AS scope "
                "FROM research_batches.batches WHERE researcher_id=%s AND id=%s "
                "AND scope->>'research_scope' IS NOT NULL",
                (actor.researcher_id, batch_id),
            ).fetchone()
            if not row:
                raise ResearchOperationError("NOT_FOUND", "Batch was not found")
            rows = tx.execute(
                "SELECT i.item_key,i.research_run_id AS experiment_id,"
                "coalesce(r.status,i.outcome) AS state,"
                "coalesce(r.result_manifest_sha256, o.deleted_result_ref) AS result_ref "
                "FROM research_batches.items i LEFT JOIN research_runs.runs r "
                "ON r.id=i.research_run_id AND r.researcher_id=i.researcher_id "
                "JOIN research_runs.run_ownership o ON "
                "o.researcher_id=i.researcher_id AND o.run_id=i.research_run_id "
                "WHERE i.researcher_id=%s AND i.batch_id=%s ORDER BY i.ordinal",
                (actor.researcher_id, batch_id),
            ).fetchall()
            counts = dict.fromkeys(STATES, 0)
            for member in rows:
                counts[member["state"]] += 1
                member["error"] = (
                    {
                        "code": "EXECUTION_FAILED",
                        "message": "Member execution failed",
                        "retryable": False,
                    }
                    if member["state"] == "failed"
                    else None
                )
            return BatchDetail(
                batch_id=row["id"],
                batch_kind=row["batch_kind"],
                state=row["status"],
                created_at=row["created_at"],
                scope=row["scope"],
                counts=counts,
                items=rows,
                progress={
                    "stage": row["status"],
                    "unit": "item",
                    "total": len(rows),
                    "completed": sum(counts[s] for s in ("succeeded", "cancelled", "failed")),
                },
            )

    def list(self, actor, query):
        actor.require(ResearchScope.RESEARCH_READ)
        filters = dict(query.filters or {})
        params = [actor.researcher_id]
        conditions = ["b.researcher_id=%s", "scope->>'research_scope' IS NOT NULL"]
        if "data_ref" in filters:
            conditions.append("scope#>>'{research_scope,data_ref}'=%s")
            params.append(filters["data_ref"])
        for key, column in (("kinds", "batch_kind"), ("states", "status")):
            if key in filters:
                filters[key] = sorted(filters[key])
                conditions.append(f"b.{column}=ANY(%s)")
                params.append(filters[key])
        counts = ",".join(
            f"'{s}',count(*) FILTER(WHERE coalesce(r.status,i.outcome)='{s}')" for s in STATES
        )
        order = "b.created_at DESC,b.id ASC"
        statement = (
            f"SELECT row_number() OVER (ORDER BY {order}) ordinal,jsonb_build_object("
            "'batch_id',b.id,'batch_kind',b.batch_kind,'state',b.status,'created_at',b.created_at,"
            f"'counts',jsonb_build_object({counts})) value FROM research_batches.batches b "
            "JOIN research_batches.items i ON i.batch_id=b.id LEFT JOIN research_runs.runs r "
            "ON r.id=i.research_run_id AND r.researcher_id=b.researcher_id WHERE "
            + " AND ".join(conditions)
            + f" GROUP BY b.id ORDER BY {order}"
        )
        return self.pages.read(
            identity=f"{actor.researcher_id}/batches",
            query=filters,
            limit=query.limit,
            cursor=query.cursor,
            statement=statement,
            params=params,
            page_type=ExperimentPage,
        )

    def cancel(self, actor, request):
        actor.require(ResearchScope.RESEARCH_CANCEL)
        with batch_errors():
            result = self.lifecycle.cancel_with_outcome(
                actor.researcher_id,
                request.id,
                ResearchBatchCancelCommand(request_id=request.request_id),
            )
            if result is None:
                raise ResearchOperationError("NOT_FOUND", "Batch was not found")
            return BatchCancelReceipt(
                request_id=request.request_id,
                batch_id=result.batch.id,
                state=result.batch.status,
                replayed=result.replayed,
            )
