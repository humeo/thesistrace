from __future__ import annotations

from datetime import date, datetime
from typing import Annotated, Literal

from pydantic import (
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    ValidationError,
    model_validator,
)

from thesistrace.alpha_language.models import DiagnosticDetails, SourceRange
from thesistrace.research_definition import (
    FrameworkConfiguration,
    FrameworkStrategyConfiguration,
    SimulationCosts,
    default_simulation_costs,
    python_module_selection_schema,
)
from thesistrace.research_kernel.direct_strategy import PythonProgram
from thesistrace.research_run.models import (
    Formula,
    InitialCash,
    NaturalDate,
    RequestId,
    ResearchHypothesis,
    ResearchName,
    ResearchNeutralization,
    ResearchUniverse,
)


def _normalized_item_key(value: object) -> object:
    return value.strip() if isinstance(value, str) else value


ItemKey = Annotated[
    str,
    BeforeValidator(_normalized_item_key),
    Field(strict=True, min_length=1, max_length=200),
]
type ResearchBatchKind = Literal["factor_evaluation", "strategy_sweep", "independent_strategies"]
RESEARCH_BATCH_KINDS: tuple[ResearchBatchKind, ...] = (
    "factor_evaluation",
    "strategy_sweep",
    "independent_strategies",
)
type ResearchBatchStatus = Literal[
    "queued",
    "running",
    "cancelling",
    "succeeded",
    "completed_with_failures",
    "failed",
    "cancelled",
]
MIN_RESEARCH_BATCH_ITEMS = 1
MAX_RESEARCH_BATCH_ITEMS = 20


class _ResearchBatchAdmissionBase(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    request_id: RequestId
    start_date: NaturalDate
    end_date: NaturalDate
    universe: ResearchUniverse

    @model_validator(mode="after")
    def validate_research_period(self) -> _ResearchBatchAdmissionBase:
        if self.start_date > self.end_date:
            raise ValueError("Research end date must not precede start date")
        return self


class FactorBatchItem(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    item_key: ItemKey
    name: ResearchName | None = None
    formula: Formula
    hypothesis: ResearchHypothesis | None = None


class FactorEvaluationBatchAdmissionCommand(_ResearchBatchAdmissionBase):
    batch_kind: Literal["factor_evaluation"]
    neutralization: ResearchNeutralization
    factors: list[FactorBatchItem] = Field(
        min_length=MIN_RESEARCH_BATCH_ITEMS,
        max_length=MAX_RESEARCH_BATCH_ITEMS,
    )


class StrategySweepAlpha(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    formula: Formula
    hypothesis: ResearchHypothesis | None = None


class StrategySweepItem(FrameworkConfiguration):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    item_key: ItemKey
    name: ResearchName | None = None


class DirectStrategySweepItem(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    item_key: ItemKey
    strategy_mode: Literal["direct"]
    name: ResearchName | None = None
    initial_cash_cny: InitialCash
    costs: SimulationCosts = Field(default_factory=default_simulation_costs)
    program: PythonProgram


class StrategySweepBatchAdmissionCommand(_ResearchBatchAdmissionBase):
    model_config = ConfigDict(json_schema_extra={"oneOf": [
        {
            "properties": {
                "strategies": {"items": {
                    "required": ["strategy_mode"],
                    "properties": {"strategy_mode": {"const": "direct"}},
                }},
                "alpha": {"type": "null"}, "neutralization": {"type": "null"},
            },
        },
        {
            "required": ["alpha", "neutralization"],
            "properties": {
                "strategies": {"items": {
                    "properties": {"strategy_mode": {"const": "framework"}},
                    "not": python_module_selection_schema("alpha"),
                }},
                "alpha": {"not": {"type": "null"}},
                "neutralization": {"not": {"type": "null"}},
            },
        },
        {
            "properties": {
                "strategies": {"items": {"allOf": [
                    {"properties": {"strategy_mode": {"const": "framework"}}},
                    python_module_selection_schema("alpha"),
                ]}},
                "alpha": {"type": "null"}, "neutralization": {"type": "null"},
            },
        },
    ]})

    batch_kind: Literal["strategy_sweep"]
    neutralization: ResearchNeutralization | None = None
    alpha: StrategySweepAlpha | None = Field(default=None, description=(
        "Required with neutralization when every item uses builtin Alpha; "
        "omit both for Python Signal or direct strategies. All items must use one strategy "
        "mode and one Alpha mode."
    ))
    strategies: list[StrategySweepItem | DirectStrategySweepItem] = Field(
        min_length=MIN_RESEARCH_BATCH_ITEMS,
        max_length=MAX_RESEARCH_BATCH_ITEMS,
    )

    @model_validator(mode="after")
    def shared_signal_matches_strategy_mode(self):
        modes = {item.strategy_mode for item in self.strategies}
        if len(modes) != 1:
            raise ValueError("A Strategy Sweep must use one strategy mode")
        if modes == {"direct"}:
            if self.alpha is not None or self.neutralization is not None:
                raise ValueError("Direct Strategy Sweep cannot contain shared Alpha settings")
        else:
            alpha_modes = {item.has_alpha for item in self.strategies}
            if len(alpha_modes) != 1:
                raise ValueError("A Strategy Sweep must use one Alpha mode")
            if True in alpha_modes:
                missing = [name for name in ("alpha", "neutralization")
                           if getattr(self, name) is None]
                if missing:
                    raise ValidationError.from_exception_data(type(self).__name__, [
                        {"type": "missing", "loc": (name,), "input": None} for name in missing
                    ])
            elif self.alpha is not None or self.neutralization is not None:
                raise ValueError("Python Signal Sweep cannot contain shared Alpha settings")
        return self


class IndependentFrameworkStrategyItem(FrameworkStrategyConfiguration):
    item_key: ItemKey
    name: ResearchName | None = None
    hypothesis: ResearchHypothesis | None = None


class IndependentDirectStrategyItem(DirectStrategySweepItem):
    hypothesis: ResearchHypothesis | None = None


class IndependentStrategyBatchAdmissionCommand(_ResearchBatchAdmissionBase):
    batch_kind: Literal["independent_strategies"]
    strategies: list[IndependentFrameworkStrategyItem | IndependentDirectStrategyItem] = Field(
        min_length=MIN_RESEARCH_BATCH_ITEMS,
        max_length=MAX_RESEARCH_BATCH_ITEMS,
        description=(
            "Explicit independent Strategy definitions sharing these dates and Universe. "
            "Each item owns its formula or Python program, settings and applicable neutralization; "
            "Framework and Direct may be mixed. No automatic combinations."
        ),
    )


type ResearchBatchAdmissionCommand = Annotated[
    FactorEvaluationBatchAdmissionCommand | StrategySweepBatchAdmissionCommand
    | IndependentStrategyBatchAdmissionCommand,
    Field(discriminator="batch_kind"),
]


class ResearchBatchCancelCommand(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    request_id: RequestId


class ResearchBatchAdmissionIssue(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    code: str
    field: str
    message: str
    item_key: str | None = None
    severity: Literal["error"] = "error"
    range: SourceRange | None = None
    details: DiagnosticDetails | None = None


class ResearchBatchAdmissionRejection(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    issues: list[ResearchBatchAdmissionIssue]


class ResearchBatchScope(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    start_date: date
    end_date: date
    universe: ResearchUniverse
    neutralization: ResearchNeutralization | None
    numeric_execution_contract: str
    semantic_versions: dict[str, str]
    data_through_session: date


class ResearchBatchStorageScope(ResearchBatchScope):
    source_grants: list[list[str]] = Field(default_factory=list)
    data_generation_id: str
    research_scope: dict | None = None


class ResearchBatchItemSummary(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    ordinal: int
    item_key: str
    research_run_id: str
    dependency_role: Literal["factor", "strategy"]
    status: Literal["queued", "running", "cancelling", "succeeded", "failed", "cancelled"]
    outcome: Literal["succeeded", "failed", "cancelled"] | None = None
    run_availability: Literal["available", "deleted"]
    task_attempt_count: int = Field(ge=0, le=3)
    diagnostic: ResearchBatchDiagnostic | None = None
    deleted_at: datetime | None = None


class ResearchBatchDiagnostic(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    code: str
    category: str
    message: str


class FactorEvaluationBatchProgress(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    completed_factor_tasks: int
    total_factor_tasks: int


class StrategySweepBatchProgress(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    shared_alpha_factor_status: Literal["pending", "running", "succeeded", "failed", "cancelled"]
    completed_strategy_tasks: int
    total_strategy_tasks: int


class IndependentStrategyBatchProgress(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    completed_strategy_tasks: int
    total_strategy_tasks: int


type ResearchBatchProgress = (
    FactorEvaluationBatchProgress | StrategySweepBatchProgress | IndependentStrategyBatchProgress
)


class ResearchBatchExecutionTiming(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    started_at: datetime | None
    finished_at: datetime | None
    elapsed_seconds: float | None
    is_final: bool


class ResearchBatchAttemptSummary(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    id: str
    number: int
    status: Literal["running", "succeeded", "failed", "cancelled"]
    started_at: datetime
    finished_at: datetime | None
    diagnostic: ResearchBatchDiagnostic | None = None


class ResearchBatchLiveProgress(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    attempt_number: int
    task_role: Literal["preparation", "factor", "shared_alpha_factor", "strategy"]
    item_key: str | None
    phase: Literal["preparing_data", "warmup", "research", "strategy", "finalizing"]
    completed_research_sessions: int | None
    total_research_sessions: int | None
    estimated_percentage: float = Field(ge=0, le=100)
    elapsed_seconds: float = Field(ge=0)
    remaining_duration_estimate_seconds: int | None = Field(default=None, ge=1)
    is_estimate: Literal[True] = True
    observed_at: datetime


class ResearchBatchSummary(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    id: str
    batch_kind: ResearchBatchKind
    status: ResearchBatchStatus
    created_at: datetime
    scope: ResearchBatchScope
    progress: ResearchBatchProgress
    execution_timing: ResearchBatchExecutionTiming


class ResearchBatchDetail(ResearchBatchSummary):
    attempt: ResearchBatchAttemptSummary | None
    live_progress: ResearchBatchLiveProgress | None
    items: list[ResearchBatchItemSummary]


def research_batch_retry_after_seconds(status: ResearchBatchStatus) -> int | None:
    return 2 if status in {"queued", "running", "cancelling"} else None


class ResearchBatchPollingItemSummary(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    ordinal: int
    item_key: str
    research_run_id: str
    dependency_role: Literal["factor", "strategy"]
    status: Literal["queued", "running", "cancelling", "succeeded", "failed", "cancelled"]
    outcome: Literal["succeeded", "failed", "cancelled"] | None = None
    run_availability: Literal["available", "deleted"]
    diagnostic: ResearchBatchDiagnostic | None = None
    deleted_at: datetime | None = None


class ResearchBatchPollingDetail(ResearchBatchSummary):
    diagnostic: ResearchBatchDiagnostic | None
    items: list[ResearchBatchPollingItemSummary]
    retry_after_seconds: Annotated[int, Field(strict=True, ge=1, le=60)] | None


def research_batch_polling_detail(
    detail: ResearchBatchDetail,
) -> ResearchBatchPollingDetail:
    return ResearchBatchPollingDetail(
        **{name: getattr(detail, name) for name in ResearchBatchSummary.model_fields},
        diagnostic=detail.attempt.diagnostic if detail.attempt is not None else None,
        items=[
            ResearchBatchPollingItemSummary.model_validate(
                item.model_dump(exclude={"task_attempt_count"})
            )
            for item in detail.items
        ],
        retry_after_seconds=research_batch_retry_after_seconds(detail.status),
    )


class ResearchBatchAdmissionAccepted(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    outcome: Literal["accepted"] = "accepted"
    batch: ResearchBatchDetail
    replayed: bool
    retry_after_seconds: Annotated[int, Field(strict=True, ge=1, le=60)] | None


class ResearchBatchAdmissionRejectedOutcome(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    outcome: Literal["rejected"] = "rejected"
    issues: Annotated[list[ResearchBatchAdmissionIssue], Field(min_length=1)]
    replayed: bool


type ResearchBatchAdmissionOutcome = Annotated[
    ResearchBatchAdmissionAccepted | ResearchBatchAdmissionRejectedOutcome,
    Field(discriminator="outcome"),
]


class ResearchBatchCancelOutcome(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    outcome: Literal["accepted"] = "accepted"
    batch: ResearchBatchDetail
    replayed: bool
    retry_after_seconds: Annotated[int, Field(strict=True, ge=1, le=60)] | None


class ResearchBatchList(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    items: list[ResearchBatchSummary]
    next_cursor: str | None
