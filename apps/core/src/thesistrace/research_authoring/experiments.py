"""Submit a frozen plan to the existing research worker and read its durable state."""

from __future__ import annotations

from datetime import datetime
from hashlib import sha256
from typing import Literal
from zoneinfo import ZoneInfo

from psycopg import OperationalError
from psycopg_pool import PoolTimeout
from pydantic import BaseModel, ConfigDict, Field, model_validator

from thesistrace.publication.serialization import canonical_json_bytes
from thesistrace.research_access import ResearchActor, ResearchScope
from thesistrace.research_authoring.catalog import cost_models
from thesistrace.research_authoring.plans import (
    CompleteValidation,
    PlanRequest,
    ResearchPlans,
    definition_ref,
    uses_definition_reference,
)
from thesistrace.research_contract import canonical_json_numbers, validate_tool_input
from thesistrace.research_errors import BusinessError, Issue, ResearchOperationError, ResourceId
from thesistrace.research_folder.service import DEFAULT_FOLDER_ID
from thesistrace.research_run.lists import (
    ExperimentListQuery,
    ExperimentPage,
    ListSnapshots,
    list_experiments,
)
from thesistrace.research_run.models import (
    DirectStrategyAdmissionCommand,
    FactorEvaluationAdmissionCommand,
    FrozenResearchPlan,
    PolicyStrategyAdmissionCommand,
    ResearchRunAdmissionRejectedOutcome,
    ResearchRunCancelCommand,
    ResearchRunStatus,
    StrategyBacktestAdmissionCommand,
    research_run_retry_after_seconds,
)
from thesistrace.research_run.service import (
    ResearchRunAdmissionConflict,
    ResearchRunCancelConflict,
    ResearchRunService,
    ResearchRunTemporarilyUnavailable,
)
from thesistrace.research_run.versions import ResearchReferences


class ExperimentCommand(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    request_id: ResourceId
    plan: dict
    run: dict
    expected_compile_hash: str | None = None
    derived_from: dict | None = None
    folder_id: ResourceId = DEFAULT_FOLDER_ID
    hypothesis: str | None = None
    name: str | None = None

    def uses_sources(self):
        return bool(
            self.derived_from
            or self.run.get("initial_state", {}).get("kind") == "snapshot"
            or uses_definition_reference(self.plan)
        )

    @model_validator(mode="before")
    @classmethod
    def valid_wire_input(cls, value):
        validate_tool_input("run_experiment", value)
        return value


class ExperimentQuery(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    id: ResourceId
    include_plan: bool = False


class ExperimentReceipt(BaseModel):
    request_id: ResourceId
    replayed: bool
    experiment_id: ResourceId
    state: Literal["queued"] = "queued"
    plan_ref: ResourceId
    signals: dict[str, str]
    poll_after_ms: int
    evidence_policy: dict

    @classmethod
    def from_frozen(cls, run_id, request_id, frozen: FrozenResearchPlan, replayed: bool):
        return cls(
            request_id=request_id,
            replayed=replayed,
            experiment_id=run_id,
            plan_ref=frozen.plan_ref,
            signals=frozen.signals,
            poll_after_ms=research_run_retry_after_seconds("queued") * 1000,
            evidence_policy=frozen.evidence_policy,
        )


class ExperimentDetail(BaseModel):
    experiment_id: ResourceId
    state: ResearchRunStatus
    kind: Literal["factor_evaluation", "strategy_backtest"]
    folder_id: ResourceId
    hypothesis: str | None
    name: str
    created_at: datetime
    plan_ref: ResourceId
    result_ref: ResourceId | None
    metrics: list[dict]
    derived_from: dict | None
    signals: dict[str, str]
    run: dict
    progress: dict
    evidence_policy: dict
    error: BusinessError | None
    plan: dict | None = Field(default=None, exclude_if=lambda v: v is None)
    resolved_signals: dict | None = Field(default=None, exclude_if=lambda v: v is None)


def evidence_policy(task: dict, *, tracking: bool = False) -> dict:
    if task["kind"] == "factor_evaluation":
        tables = ["factor_summary", "factor_coverage"]
        if "mean_daily_rank_ic" in task["metrics"]:
            tables.append("factor_daily_stats")
        if "quintile_returns" in task["metrics"]:
            tables.append("factor_quantile_summary")
    else:
        tables = [
            "portfolio_summary",
            "portfolio_daily_account" if tracking else "portfolio_return_curve",
            "terminal_holdings",
            "execution_events",
        ]
    return {
        "level": "standard",
        "tables": [
            {
                "table": table,
                "retention_days": 7 if table == "execution_events" else None,
                "renewable": tracking and table == "execution_events",
            }
            for table in tables
        ],
    }


def _request_fingerprint(command: ExperimentCommand) -> str:
    # Normalize the caller's intent without consulting a live snapshot or source experiment.
    intent = canonical_json_numbers(command.model_dump(mode="json", exclude={"request_id"}))
    run = intent["run"]
    period = run["period"]
    zone = ZoneInfo("Asia/Shanghai")
    cutoff = period.get("observe_through")
    if cutoff is None:
        cutoff = period["decision_to"] + "T15:00:00+08:00"
    period["observe_through"] = datetime.fromisoformat(cutoff).astimezone(zone).isoformat()
    if "initial_state" not in run:
        run.setdefault("evidence_level", "standard")
    task = intent["plan"].get("task", {})
    if task.get("kind") == "factor_evaluation":
        task["label"]["holding_sessions"].sort()
        task["metrics"].sort()
    return sha256(canonical_json_bytes(intent)).hexdigest()


def _refuse_admission(outcome: ResearchRunAdmissionRejectedOutcome):
    reason = outcome.issues[0]
    if reason.code == "FOLDER_NOT_FOUND":
        raise ResearchOperationError("NOT_FOUND", "Folder was not found", path="/folder_id")
    if reason.code == "DAILY_RUN_QUOTA_EXCEEDED":
        raise ResearchOperationError("QUOTA_EXCEEDED", reason.message)
    issue = Issue(code=reason.code, path="/run", message=reason.message)
    raise ResearchOperationError("INVALID_PLAN", reason.message, path=issue.path, issues=[issue])


def strategy_command(
    frozen, common, observed, portfolio, benchmark_closes, program_input, scope_universe=None
):
    task, run = frozen.definition["task"], frozen.run
    strategy = task["strategy"]
    initial = run["initial_state"]
    config = {**strategy, "period": run["period"]}
    config.update(month_starts=observed["month_starts"], settled_at=observed["settled_at"])
    if observed.get("dynamic_cutoff"):
        config["dynamic_cutoff"] = config["settled_at"] = observed["dynamic_cutoff"]
    common["end_date"] = observed["end"]
    if portfolio is not None:
        config["starting_portfolio"] = portfolio
    if benchmark_closes is not None:
        config["benchmark_levels"] = benchmark_closes(
            portfolio["as_of"][:10] if portfolio else common["start_date"],
            common["end_date"],
        )
    initial_nav = portfolio["net_asset_value"] if portfolio else initial["amount"]
    cost_ref = strategy["execution"]["cost_model_ref"]
    costs = frozen.resolved_rules.get(cost_ref) or cost_models()[cost_ref]
    simulation = dict(initial_cash_cny=initial_nav, **common, costs=costs)
    if program_input is not None:
        command_type = (DirectStrategyAdmissionCommand
                        if strategy["policy"]["kind"] == "direct_python"
                        else StrategyBacktestAdmissionCommand)
        terms = {**config, "policy": {"kind": strategy["policy"]["kind"]}}
        frozen = frozen.model_copy(update={"program_terms": terms})
        inputs = program_input
    else:
        selection = frozen.resolved_signals.get("selection")
        signal_input = {"universe": scope_universe or "top3000"}
        if selection is not None:
            signal = selection["definition"]
            signal_input = {
                "formula": signal["expression"], "neutralization": signal["neutralization"],
                "universe": signal["universe_ref"],
            }
        command_type = PolicyStrategyAdmissionCommand
        inputs = {"strategy_mode": "policy", "config": config, **signal_input}
    executable = command_type.model_validate(
        {"research_kind": "strategy_backtest", **inputs, **simulation},
        context={"settled_assets": portfolio is not None},
    )
    return executable, frozen


class ResearchExperiments:
    def __init__(
        self, runs: ResearchRunService, plans: ResearchPlans,
        pages: ListSnapshots, references: ResearchReferences,
    ):
        self._runs = runs
        self._plans = plans
        self._references = references
        self._pages = pages

    def list(self, actor: ResearchActor, query: ExperimentListQuery) -> ExperimentPage:
        return list_experiments(actor, query, self._pages)

    def cancel(self, actor: ResearchActor, run_id: str, command: ResearchRunCancelCommand):
        actor.require(ResearchScope.RESEARCH_CANCEL)
        try:
            outcome = self._runs.cancel(actor.researcher_id, run_id, command)
        except ResearchRunCancelConflict as error:
            raise ResearchOperationError(error.code, str(error)) from error
        except ResearchRunTemporarilyUnavailable as error:
            raise ResearchOperationError(
                "TEMPORARILY_UNAVAILABLE",
                "Experiment cancellation is temporarily unavailable",
            ) from error
        if outcome is None:
            raise ResearchOperationError("NOT_FOUND", "Requested resource was not found")
        return outcome

    def organize(self, actor, run_id, command):
        return self._runs.organize(actor, run_id, command)

    def delete(self, actor, run_id, command):
        self._runs.delete(actor, run_id, command)

    def authorize_replay(self, actor, command, grants):
        # The authenticated fingerprint binds these exact inputs even after deletion.
        # Typed origins supply their own unambiguous scope. A surviving source
        # binds an opaque ref; its durable grant receipt authorizes a deleted one.
        if command.derived_from:
            actor.require_source(
                ResearchScope.RESEARCH_READ
                if command.derived_from["kind"] == "experiment"
                else ResearchScope.TRACKING_READ
            )
        # A submitted experiment can itself become the last remaining owner of
        # the plan hash. Its creation must not revoke the original grant path.
        recorded = actor.permits_recorded_sources(grants)
        unresolved = not recorded and self._plans.authorize_replay_definitions(actor, command.plan)
        initial = command.run.get("initial_state", {})
        if initial.get("kind") == "snapshot":
            ref = initial["account_ref"].removeprefix("account.")
            if self._references.published_experiment(actor.researcher_id, ref):
                actor.require_source(ResearchScope.RESEARCH_READ)
            elif self._references.published_forward(actor.researcher_id, ref):
                actor.require_source(ResearchScope.TRACKING_READ)
            else:
                unresolved = True
        if unresolved:
            actor.require_recorded_sources(grants)

    def submit(self, actor: ResearchActor, command: ExperimentCommand) -> ExperimentReceipt:
        actor.require(ResearchScope.RESEARCH_EXECUTE)
        owner = actor.researcher_id
        fingerprint = _request_fingerprint(command)
        try:
            previous = self._runs.experiment_receipt(owner, command.request_id, fingerprint)
        except ResearchRunAdmissionConflict as error:
            raise ResearchOperationError(
                "IDEMPOTENCY_CONFLICT", "Request identifies another experiment", path="/request_id"
            ) from error
        except (OperationalError, PoolTimeout) as error:
            raise ResearchOperationError(
                "TEMPORARILY_UNAVAILABLE", "Experiment receipt is unavailable"
            ) from error
        if previous is not None:
            if previous["outcome"]["outcome"] == "rejected":
                prior = previous["outcome"]
                if command.uses_sources():
                    self.authorize_replay(actor, command, prior["source_grants"])
                _refuse_admission(
                    ResearchRunAdmissionRejectedOutcome(
                        outcome="rejected", issues=prior["issues"], replayed=True
                    )
                )
            archived = previous.get("archived")
            if archived is not None:
                if command.uses_sources():
                    self.authorize_replay(actor, command, archived["source_grants"])
                return ExperimentReceipt(
                    experiment_id=previous["id"], request_id=command.request_id, replayed=True,
                    plan_ref=archived["plan_ref"], signals=archived["signals"],
                    evidence_policy=archived["evidence_policy"],
                    poll_after_ms=research_run_retry_after_seconds("queued") * 1000,
                )
            stored = FrozenResearchPlan.model_validate(previous["immutable_input"]["research_plan"])
            if command.uses_sources():
                self.authorize_replay(actor, command, stored.source_grants)
            return ExperimentReceipt.from_frozen(previous["id"], command.request_id, stored, True)
        executable, frozen, snapshot = self.prepare_execution(actor, command)

        def prepare():
            return self._runs.prepare_child_admission(
                owner,
                executable,
                dataset=snapshot,
                research_plan=frozen,
            )

        try:
            outcome = self._runs.admit_with_outcome(
                owner,
                executable,
                prepare=prepare,
                request_fingerprint=fingerprint,
                source_grants=frozen.source_grants,
            )
        except ResearchRunAdmissionConflict as error:
            raise ResearchOperationError(
                "IDEMPOTENCY_CONFLICT", "Request identifies another experiment", path="/request_id"
            ) from error
        except ResearchRunTemporarilyUnavailable as error:
            raise ResearchOperationError(
                "TEMPORARILY_UNAVAILABLE", "Experiment admission is unavailable"
            ) from error
        if isinstance(outcome, ResearchRunAdmissionRejectedOutcome):
            _refuse_admission(outcome)
        return ExperimentReceipt.from_frozen(
            outcome.run.id, command.request_id, frozen, outcome.replayed
        )

    def prepare_execution(self, actor, command, *, scope_universe=None, selected_data_ref=None):
        """Resolve a member with the same compiler used for an individual experiment."""
        actor = actor.recording_sources()
        owner = actor.researcher_id
        run = command.run
        if selected_data_ref is not None:
            run = {**run, "data_ref": selected_data_ref}
        compilation = self._plans.compile(
            actor,
            PlanRequest(plan=command.plan, context={"mode": "historical", "run": run}),
        )
        preview = compilation.preview.root
        if not isinstance(preview, CompleteValidation):
            issues = [
                issue.model_copy(update={"path": issue.path.removeprefix("/context")})
                for issue in preview.issues
            ]
            raise ResearchOperationError(
                "INVALID_PLAN", "Research plan cannot execute", path=issues[0].path, issues=issues
            )
        if command.expected_compile_hash and command.expected_compile_hash != preview.compile_hash:
            raise ResearchOperationError(
                "COMPILE_HASH_MISMATCH",
                "Preview differs from this run",
                path="/expected_compile_hash",
            )
        plan = compilation.plan
        run = compilation.context["run"]
        task = plan["task"]
        frozen = FrozenResearchPlan(
            plan_ref=definition_ref("plan", plan),
            definition=plan,
            run=run,
            resolved_signals=compilation.resolved_signals,
            resolved_rules=compilation.resolved_rules or {},
            compile_hash=preview.compile_hash,
            derived_from=command.derived_from,
            evidence_policy=evidence_policy(task),
        )
        common = dict(
            request_id=command.request_id,
            name=command.name,
            folder_id=command.folder_id,
            hypothesis=command.hypothesis,
            start_date=run["period"]["decision_from"],
            end_date=run["period"]["decision_to"],
        )
        if task["kind"] == "factor_evaluation":
            signal = frozen.resolved_signals["subject"]["definition"]
            executable = FactorEvaluationAdmissionCommand(
                research_kind="factor_evaluation", formula=signal["expression"],
                universe=signal["universe_ref"], neutralization=signal["neutralization"], **common,
            )
        else:
            executable, frozen = strategy_command(
                frozen, common, compilation.observation, compilation.starting_portfolio,
                compilation.snapshot.benchmark_closes, compilation.program_input, scope_universe,
            )

        if command.derived_from:
            origin = command.derived_from
            if origin["kind"] == "experiment":
                source = self._runs.experiment_row(owner, origin["experiment_id"])
                required = ResearchScope.RESEARCH_READ
            else:
                source = self._references.published_forward(owner, origin["result_ref"])
                required = ResearchScope.TRACKING_READ
            if source is None:
                raise ResearchOperationError("NOT_FOUND", "The research origin was not found")
            actor.require_source(required)
        return (
            executable,
            frozen.model_copy(update={"source_grants": actor.source_grants}),
            compilation.snapshot,
        )

    def get(self, actor: ResearchActor, query: ExperimentQuery) -> ExperimentDetail:
        try:
            row = self._runs.experiment_row(actor.researcher_id, query.id)
        except (OperationalError, PoolTimeout) as error:
            raise ResearchOperationError(
                "TEMPORARILY_UNAVAILABLE", "Experiment details are unavailable"
            ) from error
        if row is None:
            raise ResearchOperationError("NOT_FOUND", "Experiment was not found")
        actor.require(ResearchScope.RESEARCH_READ)
        immutable = row["immutable_input"]
        frozen = FrozenResearchPlan.model_validate(immutable["research_plan"])
        state = row["status"]
        return ExperimentDetail(
            experiment_id=row["id"],
            state=state,
            name=row["name"],
            hypothesis=row["hypothesis"],
            kind=immutable["research_kind"],
            created_at=row["created_at"],
            folder_id=row["folder_id"],
            plan_ref=frozen.plan_ref,
            signals=frozen.signals,
            derived_from=frozen.derived_from,
            result_ref=row["result_manifest_sha256"] if state == "succeeded" else None,
            error=BusinessError(
                code="EXECUTION_FAILED",
                message="Experiment execution failed",
                retryable=False,
                issues=[
                    {
                        "code": "OPEN_TIME_UNVERIFIABLE",
                        "path": "/run/period/observe_through",
                        "message": "The selected data cannot verify the opening time.",
                    }
                ]
                if row["failure_reason"] == "OPEN_TIME_UNVERIFIABLE"
                else [],
            )
            if state == "failed"
            else None,
            metrics=row["report_metrics"][:64],
            run=frozen.run,
            progress={
                "stage": "published" if state == "succeeded" else row["progress_phase"],
                "completed": row["completed_research_sessions"],
                "total": row["total_research_sessions"],
                "unit": "session",
            },
            evidence_policy=frozen.evidence_policy,
            plan=frozen.definition if query.include_plan else None,
            resolved_signals=frozen.resolved_signals if query.include_plan else None,
        )
