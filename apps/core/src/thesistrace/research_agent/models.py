from __future__ import annotations

from enum import StrEnum
from typing import Annotated, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from thesistrace.alpha_language.language import MAX_FORMULA_LENGTH
from thesistrace.alpha_language.models import (
    AlphaBuiltinCatalogEntry,
    AlphaFieldCatalogEntry,
    AlphaIndustryCatalogEntry,
    FormulaContext,
)
from thesistrace.data.models import DataOverview
from thesistrace.research_authoring.models import ResearchAuthoringConstraints
from thesistrace.research_authoring.reference_models import AuthoringGuide
from thesistrace.research_batch.models import (
    ResearchBatchAdmissionIssue,
    ResearchBatchStatus,
)
from thesistrace.research_errors import ErrorResponse, Issue, json_pointer
from thesistrace.research_folder.models import ResearchFolderSummary
from thesistrace.research_run.models import (
    RequestId,
    ResearchResourceId,
    ResearchRunAdmissionIssue,
    ResearchRunCancelCommand,
    ResearchRunQuery,
    ResearchRunStatus,
    ResearchSpec,
)


class ResearchAgentScope(StrEnum):
    RESEARCH_READ = "research:read"
    RESEARCH_EXECUTE = "research:execute"
    RESEARCH_CANCEL = "research:cancel"
    TRACKING_READ = "tracking:read"
    TRACKING_EXECUTE = "tracking:execute"
    TRACKING_STOP = "tracking:stop"


class ResearchAgentErrorCode(StrEnum):
    INVALID_INPUT = "INVALID_INPUT"
    NOT_FOUND = "NOT_FOUND"
    FORBIDDEN = "FORBIDDEN"
    STATE_CONFLICT = "STATE_CONFLICT"
    IDEMPOTENCY_CONFLICT = "IDEMPOTENCY_CONFLICT"
    TEMPORARILY_UNAVAILABLE = "TEMPORARILY_UNAVAILABLE"
    INTERNAL = "INTERNAL"


ResearchAgentSafeContextId = Annotated[
    str,
    Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9_-]{0,127}$"),
]


class ResearchAgentToolErrorContext(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    tool_name: ResearchAgentSafeContextId
    run_id: ResearchAgentSafeContextId | None = None
    batch_id: ResearchAgentSafeContextId | None = None
    track_id: ResearchAgentSafeContextId | None = None
    request_id: ResearchAgentSafeContextId | None = None


class ResearchAgentInputIssue(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    path: Annotated[list[str | int], Field(max_length=16, description=(
        "Input field path; '*' denotes a union branch or an unrecognized field name."
    ))]
    code: Annotated[str, Field(max_length=100)]
    message: Annotated[str, Field(min_length=1, max_length=200)]


class ResearchAgentToolError(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    code: ResearchAgentErrorCode
    message: Annotated[str, Field(min_length=1, max_length=200)]
    retryable: bool
    trace_id: Annotated[
        str,
        Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9_-]{0,127}$"),
    ]
    retry_after_seconds: Annotated[int, Field(ge=1, le=60)] | None = None
    context: ResearchAgentToolErrorContext
    issues: list[ResearchAgentInputIssue] = Field(
        default_factory=list, max_length=20, exclude_if=lambda value: not value,
        description="Up to 20 safe input diagnostics; values and unknown field names are omitted.",
    )

    def response(self) -> ErrorResponse:
        issues = [
            Issue(code=issue.code, message=issue.message, path=json_pointer(issue.path))
            for issue in self.issues
        ]
        return ErrorResponse.from_code(
            "EXECUTION_FAILED" if self.code == ResearchAgentErrorCode.INTERNAL else self.code.value,
            self.message, path=issues[0].path if issues else None, issues=issues,
            retry_after_ms=self.retry_after_seconds * 1000 if self.retry_after_seconds else None,
            trace_id=self.trace_id,
        )

    @model_validator(mode="after")
    def validate_retry_contract(self) -> ResearchAgentToolError:
        temporarily_unavailable = self.code is ResearchAgentErrorCode.TEMPORARILY_UNAVAILABLE
        if self.retryable != temporarily_unavailable:
            raise ValueError("Research Agent error retryability must match its code")
        if self.retry_after_seconds is not None and not self.retryable:
            raise ValueError("Permanent Research Agent errors cannot have a retry delay")
        return self


class ResearchAgentAuthority(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    subject: Annotated[str, Field(min_length=1, max_length=200)]
    researcher_id: UUID
    scopes: frozenset[ResearchAgentScope]

    def permits(self, scope: ResearchAgentScope) -> bool:
        return scope in self.scopes


class ResearchContextFolders(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    items: list[ResearchFolderSummary]
    next_cursor: str | None


class ResearchContext(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    data_overview: DataOverview
    folders: ResearchContextFolders
    authoring_constraints: ResearchAuthoringConstraints
    authoring_guide: AuthoringGuide


AlphaCatalogIdentifier = Annotated[
    str,
    Field(strict=True, min_length=1, max_length=100, pattern=r"^[a-z][a-z0-9_]*$"),
]
AlphaCatalogIdentifiers = Annotated[
    list[AlphaCatalogIdentifier],
    Field(min_length=1, max_length=50),
]
type AlphaCatalogKind = Literal["all", "fields", "functions"]
FormulaSource = Annotated[str, Field(strict=True, max_length=MAX_FORMULA_LENGTH)]


class GetResearchContextInput(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    folder_cursor: Annotated[str, Field(strict=True, min_length=1, max_length=1024)] | None = None
    folder_limit: Annotated[int, Field(strict=True, ge=1, le=50)] = 20


class GetAlphaCatalogInput(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    identifiers: AlphaCatalogIdentifiers | None = None
    kind: AlphaCatalogKind = "all"
    query: Annotated[str, Field(strict=True, min_length=1, max_length=200)] | None = None
    cursor: Annotated[str, Field(strict=True, min_length=1, max_length=1024)] | None = None
    limit: Annotated[int, Field(strict=True, ge=1, le=50)] = 20

    @field_validator("query")
    @classmethod
    def normalize_query(cls, value: str | None) -> str | None:
        if value is None:
            return None
        value = value.strip().casefold()
        if not value:
            raise ValueError("Catalog query must contain a search term")
        return value


class DiagnoseAlphaFormulaInput(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    source: FormulaSource
    context: FormulaContext = "signal"


class DiagnoseResearchSpecInput(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    spec: ResearchSpec


class AlphaCatalogView(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    generation_manifest_sha256: Annotated[
        str, Field(min_length=64, max_length=64, pattern=r"^[0-9a-f]{64}$")
    ] | None
    fields: list[AlphaFieldCatalogEntry]
    builtins: list[AlphaBuiltinCatalogEntry]
    industries: Annotated[list[AlphaIndustryCatalogEntry], Field(max_length=31)]
    unknown_identifiers: list[str]
    next_cursor: str | None


ResearchRunId = Annotated[str, Field(strict=True, min_length=1, max_length=200)]
ResearchRunCursor = Annotated[str, Field(strict=True, min_length=1, max_length=1024)]
ResearchBatchId = Annotated[str, Field(strict=True, min_length=1, max_length=200)]
ResearchBatchCursor = Annotated[str, Field(strict=True, min_length=1, max_length=1024)]
DailyTrackId = Annotated[str, Field(strict=True, min_length=1, max_length=200)]
DailyTrackCursor = Annotated[str, Field(strict=True, min_length=1, max_length=1024)]


class ListResearchRunsInput(ResearchRunQuery):
    cursor: ResearchRunCursor | None = Field(default=None, description=(
        "Return next_cursor unchanged with the same query; live pages are not a frozen snapshot."
    ))
    limit: Annotated[int, Field(strict=True, ge=1, le=50)] = Field(default=20, description=(
        "Maximum rows, possibly fewer due to byte budget. Continue next_cursor if needed."
    ))

    @model_validator(mode="after")
    def metric_kind(self):
        metrics = {item.metric for item in self.metric_filters}
        if self.sort_by != "created_at":
            metrics.add(self.sort_by)
        if metrics:
            allowed = ({"annualized_excess_return", "sharpe", "maximum_drawdown"}
                       if self.research_kind == "strategy_backtest" else
                       {"one_session_rank_ic", "five_session_rank_ic", "twenty_session_rank_ic"})
            if self.research_kind is None or not metrics <= allowed:
                raise ValueError("Metric queries require the matching explicit research_kind")
        return self


class GetResearchRunInput(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    run_id: ResearchRunId


class CancelExperimentInput(ResearchRunCancelCommand):
    id: ResearchResourceId


class ListResearchBatchesInput(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    cursor: ResearchBatchCursor | None = None
    limit: Annotated[int, Field(strict=True, ge=1, le=50)] = 20


class GetResearchBatchInput(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    batch_id: ResearchBatchId


class CancelResearchBatchInput(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    batch_id: ResearchBatchId
    request_id: RequestId


class CancelResearchBatchOutcome(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    outcome: Literal["accepted"] = "accepted"
    batch_id: ResearchBatchId
    status: ResearchBatchStatus
    next_tool: Literal["get_research_batch"] = "get_research_batch"
    replayed: bool
    retry_after_seconds: Annotated[int, Field(strict=True, ge=1, le=60)] | None


class ListDailyTracksInput(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    cursor: DailyTrackCursor | None = None
    limit: Annotated[int, Field(strict=True, ge=1, le=50)] = 20


class GetDailyTrackInput(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    track_id: DailyTrackId


class StartDailyTrackInput(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    run_id: ResearchRunId
    request_id: RequestId


class StartDailyTrackOutcome(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    outcome: Literal["accepted"] = "accepted"
    track_id: DailyTrackId
    status: Literal["active"]
    replayed: bool
    retry_after_seconds: Annotated[int, Field(strict=True, ge=1, le=60)]
    next_tool: Literal["get_daily_track"] = "get_daily_track"


class RetryDailyTrackInput(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    track_id: DailyTrackId
    request_id: RequestId
    selected_track_ids: Annotated[list[DailyTrackId], Field(max_length=50)] | None = None


class RefreshDailyTrackInput(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    track_id: DailyTrackId
    request_id: RequestId
    selected_track_ids: Annotated[list[DailyTrackId], Field(max_length=50)] | None = None


class RefreshDailyTrackOutcome(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    outcome: Literal["accepted"] = "accepted"
    track_id: DailyTrackId
    status: Literal["active"]
    replayed: bool
    retry_after_seconds: Annotated[int, Field(strict=True, ge=1, le=60)]
    next_tool: Literal["get_daily_track"] = "get_daily_track"


class RetryDailyTrackOutcome(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    outcome: Literal["accepted"] = "accepted"
    track_id: DailyTrackId
    status: Literal["active", "blocked"]
    replayed: bool
    retry_after_seconds: Annotated[int, Field(strict=True, ge=1, le=60)] | None
    next_tool: Literal["get_daily_track"] = "get_daily_track"


class StopDailyTrackInput(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    track_id: DailyTrackId
    request_id: RequestId


class StopDailyTrackOutcome(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    outcome: Literal["accepted"] = "accepted"
    track_id: DailyTrackId
    status: Literal["stopping", "stopped"]
    replayed: bool
    retry_after_seconds: Annotated[int, Field(strict=True, ge=1, le=60)] | None
    next_tool: Literal["get_daily_track"] = "get_daily_track"


class SubmitResearchBatchAccepted(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    outcome: Literal["accepted"] = "accepted"
    batch_id: ResearchBatchId
    status: ResearchBatchStatus
    replayed: bool
    retry_after_seconds: Annotated[int, Field(strict=True, ge=1, le=60)] | None
    next_tool: Literal["get_research_batch"] = "get_research_batch"


class SubmitResearchBatchRejected(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    outcome: Literal["rejected"] = "rejected"
    issues: Annotated[list[ResearchBatchAdmissionIssue], Field(min_length=1)]
    replayed: bool


type SubmitResearchBatchOutcome = Annotated[
    SubmitResearchBatchAccepted | SubmitResearchBatchRejected,
    Field(discriminator="outcome"),
]


class SubmitResearchRunAccepted(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    outcome: Literal["accepted"] = "accepted"
    run_id: ResearchRunId
    status: ResearchRunStatus
    replayed: bool
    retry_after_seconds: Annotated[int, Field(strict=True, ge=1, le=60)] | None
    next_tool: Literal["get_research_run"] = "get_research_run"


class SubmitResearchRunRejected(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    outcome: Literal["rejected"] = "rejected"
    issues: Annotated[list[ResearchRunAdmissionIssue], Field(min_length=1)]
    replayed: bool


type SubmitResearchRunOutcome = Annotated[
    SubmitResearchRunAccepted | SubmitResearchRunRejected,
    Field(discriminator="outcome"),
]
