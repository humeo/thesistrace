from __future__ import annotations

from collections.abc import Callable
from copy import deepcopy
from dataclasses import dataclass
from functools import lru_cache
from typing import Protocol
from uuid import UUID

from mcp.types import ToolAnnotations
from pydantic import BaseModel, TypeAdapter, ValidationError

from thesistrace.alpha_language.models import (
    FormulaContext,
    FormulaDiagnostics,
)
from thesistrace.daily_track import (
    DailyTrackInvalidCursor,
    DailyTrackList,
    DailyTrackPollingDetail,
    DailyTrackRefreshConflict,
    DailyTrackRefreshUnavailable,
    DailyTrackResultSectionInput,
    DailyTrackResultSectionResponse,
    DailyTrackResultUnavailable,
    DailyTrackRetryConflict,
    DailyTrackRetryUnavailable,
    DailyTrackStopConflict,
    DailyTrackStopUnavailable,
    DailyTrackTemporarilyUnavailable,
    RefreshDailyTrackCommand,
    RetryDailyTrackCommand,
    StopDailyTrackCommand,
)
from thesistrace.daily_track import (
    DailyTrackRefreshOutcome as DomainDailyTrackRefreshOutcome,
)
from thesistrace.daily_track import (
    DailyTrackRetryOutcome as DomainDailyTrackRetryOutcome,
)
from thesistrace.daily_track import (
    DailyTrackStopOutcome as DomainDailyTrackStopOutcome,
)
from thesistrace.daily_track.forward import (
    ForwardDetail,
    ForwardList,
    ForwardPage,
    ForwardReceipt,
    ForwardTests,
    GetForward,
    PublicationPage,
    StartForward,
    StopForward,
    StopReceipt,
)
from thesistrace.daily_track.forward_refresh import RefreshForward, RefreshReceipt
from thesistrace.daily_track.quota import TrackingSelectionError
from thesistrace.data.models import DataOverview
from thesistrace.data.overview import DatasetOverviewTemporarilyUnavailable
from thesistrace.research_agent.models import (
    CancelExperimentInput,
    DiagnoseAlphaFormulaInput,
    DiagnoseResearchSpecInput,
    FormulaSource,
    GetDailyTrackInput,
    GetResearchContextInput,
    GetResearchRunInput,
    ListDailyTracksInput,
    ListResearchRunsInput,
    RefreshDailyTrackInput,
    RefreshDailyTrackOutcome,
    ResearchAgentAuthority,
    ResearchAgentErrorCode,
    ResearchAgentInputIssue,
    ResearchAgentScope,
    ResearchAgentToolError,
    ResearchContext,
    ResearchContextFolders,
    RetryDailyTrackInput,
    RetryDailyTrackOutcome,
    StartDailyTrackInput,
    StartDailyTrackOutcome,
    StopDailyTrackInput,
    StopDailyTrackOutcome,
    SubmitResearchRunAccepted,
    SubmitResearchRunOutcome,
    SubmitResearchRunRejected,
)
from thesistrace.research_agent.pagination import InvalidPageCursor, ResearchAgentPagination
from thesistrace.research_agent.result_pages import (
    DailyTrackResultPageInput,
    GetDailyTrackResultInput,
    GetDailyTrackResultOutput,
    GetResearchRunResultInput,
    GetResearchRunResultOutput,
    ResearchRunResultPageInput,
)
from thesistrace.research_agent.safe_context import safe_tool_call_context
from thesistrace.research_agent.validation import input_issues
from thesistrace.research_authoring.batches import (
    BatchCancel,
    BatchCancelReceipt,
    BatchCommand,
    BatchDetail,
    BatchListQuery,
    BatchQuery,
    BatchReceipt,
    ResearchBatches,
    invalid_batch_input,
)
from thesistrace.research_authoring.catalog import (
    CatalogPage,
    CatalogQuery,
    ResearchCatalog,
)
from thesistrace.research_authoring.experiments import (
    ExperimentCommand,
    ExperimentDetail,
    ExperimentQuery,
    ExperimentReceipt,
    ResearchExperiments,
)
from thesistrace.research_authoring.models import ResearchAuthoringConstraints
from thesistrace.research_authoring.plans import PlanRequest, PlanValidation, ResearchPlans
from thesistrace.research_authoring.reference_models import (
    AuthoringGuide,
    AuthoringReference,
    AuthoringReferenceQuery,
    AuthoringTopic,
)
from thesistrace.research_batch import (
    ResearchBatchAdmissionCommand,
    ResearchBatchAdmissionOutcome,
    ResearchBatchCancelCommand,
    ResearchBatchList,
    ResearchBatchPollingDetail,
)
from thesistrace.research_batch import (
    ResearchBatchCancelOutcome as DomainResearchBatchCancelOutcome,
)
from thesistrace.research_contract import standalone_schema, tool_schema, validate_tool_input
from thesistrace.research_errors import ErrorResponse, ResearchOperationError
from thesistrace.research_folder.models import ResearchFolderList
from thesistrace.research_folder.service import ResearchFolderTemporarilyUnavailable
from thesistrace.research_management import FolderPage, PageQuery
from thesistrace.research_run import (
    CancelExperimentReceipt,
    CurrentDataRerunCommand,
    DailyTrackRerunSource,
    ResearchRunAdmissionAccepted,
    ResearchRunAdmissionConflict,
    ResearchRunAdmissionOutcome,
    ResearchRunCancelCommand,
    ResearchRunCancelConflict,
    ResearchRunInvalidCursor,
    ResearchRunList,
    ResearchRunPollingDetail,
    ResearchRunResultSectionIncompatible,
    ResearchRunResultSectionInput,
    ResearchRunResultSectionResponse,
    ResearchRunResultUnavailable,
    ResearchRunStartTrackingConflict,
    ResearchRunStartTrackingOutcome,
    ResearchRunSubmissionCommand,
    ResearchRunTemporarilyUnavailable,
    ResearchRunTrackingTemporarilyUnavailable,
    ResearchRunTrackingUnavailable,
    StartTrackingCommand,
)
from thesistrace.research_run.lists import ExperimentListQuery, ExperimentPage
from thesistrace.research_run.models import ResearchKind, ResearchSpec, ResearchSpecDiagnostics
from thesistrace.research_run.reports import EvidenceQuery, ResearchResults, ResultQuery, ResultRead


class DataOverviewReader(Protocol):
    def overview(self) -> DataOverview: ...


class ResearchFolderReader(Protocol):
    def context_folders(self, researcher_id: UUID) -> ResearchFolderList: ...
    def list(self, actor, query) -> FolderPage: ...


class AlphaAuthoringLanguage(Protocol):
    def diagnose(
        self, source: str, *, context: FormulaContext = "signal",
    ) -> FormulaDiagnostics: ...


class ResearchAuthoringReader(Protocol):
    def constraints(self) -> ResearchAuthoringConstraints: ...

    def guide(self) -> AuthoringGuide: ...

    def reference(
        self, topic: AuthoringTopic = "workflow", symbol: str | None = None,
    ) -> AuthoringReference: ...


class ResearchRunReader(Protocol):
    def diagnose_research_spec(self, spec: ResearchSpec) -> ResearchSpecDiagnostics: ...

    def list(
        self,
        researcher_id: UUID,
        *,
        folder_id: str | None = None,
        research_kind: ResearchKind | None = None,
        cursor: str | None = None,
        limit: int = 20,
        **query_fields: object,
    ) -> ResearchRunList: ...

    def get_polling_detail(
        self,
        researcher_id: UUID,
        run_id: str,
    ) -> ResearchRunPollingDetail | None: ...

    def cancel(
        self,
        researcher_id: UUID,
        run_id: str,
        command: ResearchRunCancelCommand,
    ) -> CancelExperimentReceipt | None: ...

    def get_result_section(
        self,
        researcher_id: UUID,
        query: ResearchRunResultSectionInput,
    ) -> ResearchRunResultSectionResponse | None: ...

    def admit_with_outcome(
        self,
        researcher_id: UUID,
        command: ResearchRunSubmissionCommand,
    ) -> ResearchRunAdmissionOutcome: ...

    def start_tracking_with_outcome(
        self,
        researcher_id: UUID,
        run_id: str,
        command: StartTrackingCommand,
    ) -> ResearchRunStartTrackingOutcome | None: ...


class ResearchBatchReader(Protocol):
    def list(
        self,
        researcher_id: UUID,
        *,
        cursor: str | None,
        limit: int,
    ) -> ResearchBatchList: ...

    def get_polling_detail(
        self,
        researcher_id: UUID,
        batch_id: str,
    ) -> ResearchBatchPollingDetail | None: ...

    def admit_with_outcome(
        self,
        researcher_id: UUID,
        command: ResearchBatchAdmissionCommand,
    ) -> ResearchBatchAdmissionOutcome: ...

    def cancel_with_outcome(
        self,
        researcher_id: UUID,
        batch_id: str,
        command: ResearchBatchCancelCommand,
    ) -> DomainResearchBatchCancelOutcome | None: ...


class DailyTrackReader(Protocol):
    def list(
        self,
        researcher_id: UUID,
        *,
        cursor: str | None,
        limit: int,
    ) -> DailyTrackList: ...

    def get_polling_detail(
        self,
        researcher_id: UUID,
        track_id: str,
    ) -> DailyTrackPollingDetail | None: ...

    def get_result_section(
        self,
        researcher_id: UUID,
        query: DailyTrackResultSectionInput,
    ) -> DailyTrackResultSectionResponse | None: ...

    def retry_with_outcome(
        self,
        researcher_id: UUID,
        track_id: str,
        command: RetryDailyTrackCommand,
    ) -> DomainDailyTrackRetryOutcome | None: ...

    def refresh_with_outcome(
        self,
        researcher_id: UUID,
        track_id: str,
        command: RefreshDailyTrackCommand,
    ) -> DomainDailyTrackRefreshOutcome | None: ...

    def stop_with_outcome(
        self,
        researcher_id: UUID,
        track_id: str,
        command: StopDailyTrackCommand,
    ) -> DomainDailyTrackStopOutcome | None: ...


@dataclass(frozen=True)
class ResearchAgentModules:
    catalog: ResearchCatalog
    plans: ResearchPlans
    experiments: ResearchExperiments
    results: ResearchResults
    pagination: ResearchAgentPagination
    data_overview: DataOverviewReader
    research_folders: ResearchFolderReader
    alpha_language: AlphaAuthoringLanguage
    research_authoring: ResearchAuthoringReader
    research_runs: ResearchRunReader
    research_batches: ResearchBatches
    forward_tests: ForwardTests
    daily_tracks: DailyTrackReader


@dataclass(frozen=True)
class ResearchAgentCapability:
    name: str
    description: str
    required_scope: ResearchAgentScope
    input_model: object
    output_model: object
    annotations: ToolAnnotations
    handler: Callable[..., BaseModel]

    def input_schema(self) -> dict[str, object]:
        if self.name in PUBLIC_RESEARCH_TOOLS:
            return tool_schema(self.name, "inputSchema")
        return deepcopy(_model_schema(self.input_model))

    def output_schema(self) -> dict[str, object]:
        if self.name in PUBLIC_RESEARCH_TOOLS:
            return tool_schema(self.name, "outputSchema")
        schema = deepcopy(_model_schema(self.output_model | ErrorResponse))  # type: ignore[operator]
        schema["$defs"].update(standalone_schema({"$ref": "#/$defs/ErrorResponse"})["$defs"])
        return schema


@lru_cache(maxsize=128)
def _model_schema(model: object) -> dict[str, object]:
    # Model contracts are process-static; authority and handlers remain request-local.
    schema = TypeAdapter(model).json_schema()
    schema["type"] = "object"
    return schema


@dataclass(frozen=True)
class ResearchAgentInvocation:
    result: BaseModel | None = None
    error: ResearchAgentToolError | None = None
    exception: Exception | None = None

    def __post_init__(self) -> None:
        if (self.result is None) == (self.error is None):
            raise ValueError("Research Agent invocation must have one outcome")
        if self.exception is not None and self.error is None:
            raise ValueError("Research Agent exception requires an error outcome")


class ResearchAgentForbidden(PermissionError):
    pass


class ResearchAgentExpectedFailure(RuntimeError):
    def __init__(
        self,
        code: ResearchAgentErrorCode,
        *,
        retryable: bool = False,
        retry_after_seconds: int | None = None,
        issues: list[ResearchAgentInputIssue] | None = None,
    ) -> None:
        super().__init__(code.value)
        self.code = code
        self.retryable = retryable
        self.retry_after_seconds = retry_after_seconds
        self.issues = issues or []


# Context repeats the complete Dataset families and current authoring constraints
# beside each folder page. Keep that fixed metadata within an explicit bound.
RESEARCH_CONTEXT_PAGE_BYTES = 64 * 1024

READ_ONLY_TOOL_ANNOTATIONS = ToolAnnotations(
    read_only_hint=True,
    destructive_hint=False,
    idempotent_hint=True,
    open_world_hint=False,
)
DETAIL_READ_TOOL_ANNOTATIONS = ToolAnnotations(
    read_only_hint=False,
    destructive_hint=False,
    idempotent_hint=False,
    open_world_hint=False,
)
EFFECTFUL_TOOL_ANNOTATIONS = ToolAnnotations(
    read_only_hint=False,
    destructive_hint=False,
    idempotent_hint=True,
    open_world_hint=False,
)
DESTRUCTIVE_TOOL_ANNOTATIONS = ToolAnnotations(
    read_only_hint=False,
    destructive_hint=True,
    idempotent_hint=True,
    open_world_hint=False,
)

PUBLIC_RESEARCH_TOOLS = {
    "refresh_forward_test", "stop_forward_test",
    "list_research_folders", "start_forward_test", "list_forward_tests", "get_forward_test",
    "run_experiment",
    "get_experiment",
    "list_experiments",
    "cancel_experiment",
    "lookup_catalog",
    "validate_plan",
    "read_result",
    "read_evidence",
    "submit_research_batch",
    "list_research_batches",
    "get_research_batch",
    "cancel_research_batch",
}

RESEARCH_AGENT_TOOL_NAMES = frozenset(
    {
        "get_research_context",
        "get_authoring_reference",
        *PUBLIC_RESEARCH_TOOLS,
        "diagnose_alpha_formula",
        "diagnose_research_spec",
        "list_research_runs",
        "get_research_run",
        "get_research_run_result",
        "list_research_batches",
        "get_research_batch",
        "submit_research_batch",
        "cancel_research_batch",
        "cancel_experiment",
        "submit_research_run",
        "list_daily_tracks",
        "get_daily_track",
        "get_daily_track_result",
        "start_daily_track",
        "refresh_daily_track",
        "retry_daily_track",
        "stop_daily_track",
    }
)


class ResearchAgentCapabilityRegistry:
    """Request-local authority and the complete public Research Agent tool contract."""

    def __init__(
        self,
        *,
        authority: ResearchAgentAuthority,
        modules: ResearchAgentModules,
        allowed_tools: frozenset[str] = RESEARCH_AGENT_TOOL_NAMES,
    ) -> None:
        unknown_tools = allowed_tools - RESEARCH_AGENT_TOOL_NAMES
        if unknown_tools:
            raise ValueError(
                f"unknown Research Agent deployment tools: {', '.join(sorted(unknown_tools))}"
            )
        self._authority = authority
        self._modules = modules
        self._allowed_tools = allowed_tools
        self._capabilities = (
            ResearchAgentCapability(
                name="get_research_context",
                description=(
                    "Start here when creating or editing research. Read current data readiness, "
                    "authoring constraints, a documentation guide and one folder page. "
                    "Read get_authoring_reference for complete formula syntax and Python SDK "
                    "semantics; use lookup_catalog for available fields and functions. "
                    "Constraints include executable Direct/Framework templates. Diagnose the "
                    "complete configuration with diagnose_research_spec before submitting. "
                    "Follow folders.next_cursor with folder_cursor; "
                    "folder_limit defaults to 20, at most 50."
                ),
                required_scope=ResearchAgentScope.RESEARCH_READ,
                input_model=GetResearchContextInput,
                output_model=ResearchContext,
                annotations=READ_ONLY_TOOL_ANNOTATIONS,
                handler=self.get_research_context,
            ),
            ResearchAgentCapability(
                name="get_authoring_reference",
                description=(
                    "Read the current authoring contract without creating research or requiring "
                    "a ready Dataset. topic selects workflow, formula, python_sdk or examples. "
                    "Omit "
                    "symbol for the topic overview and member index; pass an exact indexed symbol "
                    "for its full signature, parameters, behavior, object fields and examples. "
                    "Unknown symbols return found=false with the index, never guessed APIs. "
                    "Read relevant entries before writing unfamiliar formulas or Python. "
                    "Use lookup_catalog for currently available fields/functions, then "
                    "diagnose_research_spec for the complete configuration."
                ),
                required_scope=ResearchAgentScope.RESEARCH_READ,
                input_model=AuthoringReferenceQuery,
                output_model=AuthoringReference,
                annotations=READ_ONLY_TOOL_ANNOTATIONS,
                handler=self.get_authoring_reference,
            ),
            ResearchAgentCapability(
                name="lookup_catalog",
                description=(
                    "Search versioned fields, operators, rules and metrics by q or fetch their "
                    "definitions by ids. Select a published data_ref to see field coverage."
                ),
                required_scope=ResearchAgentScope.RESEARCH_READ,
                input_model=CatalogQuery,
                output_model=CatalogPage,
                annotations=READ_ONLY_TOOL_ANNOTATIONS,
                handler=self.lookup_catalog,
            ),
            ResearchAgentCapability(
                name="stop_forward_test",
                description="Stop a tracked strategy and preserve the last published account.",
                required_scope=ResearchAgentScope.TRACKING_STOP,
                input_model=StopForward, output_model=StopReceipt,
                annotations=EFFECTFUL_TOOL_ANNOTATIONS, handler=self.stop_forward_test,
            ),
            ResearchAgentCapability(
                name="refresh_forward_test",
                description="Advance a tracked strategy through the contiguous published sessions.",
                required_scope=ResearchAgentScope.TRACKING_EXECUTE,
                input_model=RefreshForward, output_model=RefreshReceipt,
                annotations=EFFECTFUL_TOOL_ANNOTATIONS, handler=self.refresh_forward_test,
            ),
            ResearchAgentCapability(
                name="start_forward_test",
                description="Register a strategy with a new cash account.",
                required_scope=ResearchAgentScope.TRACKING_EXECUTE,
                input_model=StartForward,
                output_model=ForwardReceipt,
                annotations=EFFECTFUL_TOOL_ANNOTATIONS,
                handler=self.start_forward_test,
            ),
            ResearchAgentCapability(
                name="list_forward_tests",
                description="List registered strategies and their published progress.",
                required_scope=ResearchAgentScope.TRACKING_READ,
                input_model=ForwardList,
                output_model=ForwardPage,
                annotations=READ_ONLY_TOOL_ANNOTATIONS,
                handler=self.list_forward_tests,
            ),
            ResearchAgentCapability(
                name="get_forward_test",
                description="Read a tracked strategy or its published report versions.",
                required_scope=ResearchAgentScope.TRACKING_READ,
                input_model=GetForward,
                output_model=ForwardDetail | PublicationPage,
                annotations=READ_ONLY_TOOL_ANNOTATIONS,
                handler=self.get_forward_test,
            ),
            ResearchAgentCapability(
                name="list_research_folders",
                description="List research folders with their names and system roles.",
                required_scope=ResearchAgentScope.RESEARCH_READ,
                input_model=PageQuery,
                output_model=FolderPage,
                annotations=READ_ONLY_TOOL_ANNOTATIONS,
                handler=self.list_research_folders,
            ),
            ResearchAgentCapability(
                name="read_result",
                description="Open a report or read a filtered page of one result table.",
                required_scope=ResearchAgentScope.RESEARCH_READ,
                input_model=ResultQuery, output_model=ResultRead,
                annotations=READ_ONLY_TOOL_ANNOTATIONS, handler=self.read_result,
            ),
            ResearchAgentCapability(
                name="read_evidence",
                description="Read a filtered page of evidence and its availability.",
                required_scope=ResearchAgentScope.RESEARCH_READ,
                input_model=EvidenceQuery, output_model=ResultRead,
                annotations=READ_ONLY_TOOL_ANNOTATIONS, handler=self.read_evidence,
            ),
            ResearchAgentCapability(
                name="run_experiment",
                description="Submit an experiment on a frozen dataset and return its receipt.",
                required_scope=ResearchAgentScope.RESEARCH_EXECUTE,
                input_model=ExperimentCommand, output_model=ExperimentReceipt,
                annotations=EFFECTFUL_TOOL_ANNOTATIONS, handler=self.run_experiment,
            ),
            ResearchAgentCapability(
                name="list_experiments",
                description="Filter or rank owned experiments by published metrics.",
                required_scope=ResearchAgentScope.RESEARCH_READ,
                input_model=ExperimentListQuery, output_model=ExperimentPage,
                annotations=READ_ONLY_TOOL_ANNOTATIONS, handler=self.list_experiments,
            ),
            ResearchAgentCapability(
                name="get_experiment",
                description="Read an owned experiment and optionally its reusable definitions.",
                required_scope=ResearchAgentScope.RESEARCH_READ,
                input_model=ExperimentQuery, output_model=ExperimentDetail,
                annotations=READ_ONLY_TOOL_ANNOTATIONS, handler=self.get_experiment,
            ),
            ResearchAgentCapability(
                name="validate_plan",
                description= "Compile a draft or complete research plan on a selected snapshot. "
                            "Return source diagnostics and a preview without admission.",
                required_scope=ResearchAgentScope.RESEARCH_READ,
                input_model=PlanRequest, output_model=PlanValidation,
                annotations=READ_ONLY_TOOL_ANNOTATIONS,
                handler=self.validate_plan,
            ),
            ResearchAgentCapability(
                name="diagnose_alpha_formula",
                description=(
                    "Diagnose an expression in signal or exposure context without creating a Run. "
                    "Exposure accepts constants or common daily numeric expressions, "
                    "producing 0 to 1; "
                    "stock fields, cross-sectional rank and account state are not allowed."
                ),
                required_scope=ResearchAgentScope.RESEARCH_READ,
                input_model=DiagnoseAlphaFormulaInput,
                output_model=FormulaDiagnostics,
                annotations=READ_ONLY_TOOL_ANNOTATIONS,
                handler=self.diagnose_alpha_formula,
            ),
            ResearchAgentCapability(
                name="diagnose_research_spec",
                description=(
                    "Validate a complete research configuration against current data, expression "
                    "dependencies and execution budget. Creates no Run or data reservation. "
                    "Submission revalidates independently; this is not a capacity reservation."
                ),
                required_scope=ResearchAgentScope.RESEARCH_READ,
                input_model=DiagnoseResearchSpecInput,
                output_model=ResearchSpecDiagnostics,
                annotations=READ_ONLY_TOOL_ANNOTATIONS,
                handler=self.diagnose_research_spec,
            ),
            ResearchAgentCapability(
                name="list_research_runs",
                description=(
                    "Find, filter or rank owned ResearchRuns. Filtering and numeric ordering "
                    "apply to "
                    "all matches before pagination; use this for keyword lookup and top-N queries. "
                    "For strategy rankings set research_kind=strategy_backtest, status=succeeded "
                    "and an explicit sort metric. All metric conditions are AND; 0.20 means 20%. "
                    "Missing metrics sort last and are not valid ranked values. Results include "
                    "compact metrics, comparison dates and Universe; "
                    "read details only for selected IDs. "
                    "Pages may contain fewer than limit rows due to byte budget; "
                    "follow next_cursor "
                    "with unchanged query fields until enough valid rows are collected "
                    "or the list ends. "
                    "Pages are a live view, not a frozen snapshot. Requires research:read; "
                    "reading never creates or reruns research."
                ),
                required_scope=ResearchAgentScope.RESEARCH_READ,
                input_model=ListResearchRunsInput,
                output_model=ResearchRunList,
                annotations=READ_ONLY_TOOL_ANNOTATIONS,
                handler=self.list_research_runs,
            ),
            ResearchAgentCapability(
                name="get_research_run",
                description=(
                    "Poll one durable ResearchRun without embedding its Result; requires "
                    "research:read and may recommend a retry delay while work is active."
                ),
                required_scope=ResearchAgentScope.RESEARCH_READ,
                input_model=GetResearchRunInput,
                output_model=ResearchRunPollingDetail,
                annotations=READ_ONLY_TOOL_ANNOTATIONS,
                handler=self.get_research_run,
            ),
            ResearchAgentCapability(
                name="get_research_run_result",
                description=(
                    "Read one bounded semantic Result section from a succeeded ResearchRun; "
                    "collection sections use stable pagination and require research:read. "
                    "Strategy event sections expose targets, orders, child orders, fills and "
                    "valuation adjustments, with supported date/instrument/parent-ID filters "
                    "and at most 50 rows. Cash reconciles using Research Settlement, not raw "
                    "notional. not_recorded differs from a recorded empty page."
                    " daily_holdings_status lists independent retention units without renewing. "
                    "daily_holdings requires an explicit unit_id and accepts date/instrument "
                    "filters. Each page scans at most eight partitions; an empty page with "
                    "next_cursor has not finished scanning. Each successful detail read renews "
                    "only that unit for seven days. "
                    "Expired/not_recorded differs from a recorded empty account; no automatic "
                    "rerun occurs. Holdings cursors remain on their original source. "
                    "Large sections return result_page: continue this tool with "
                    "section=result_page, query=original arguments and "
                    "result_cursor=next_result_cursor. Concatenate json_fragment in offset "
                    "order and verify checksum_sha256 before parsing the complete JSON."
                ),
                required_scope=ResearchAgentScope.RESEARCH_READ,
                input_model=GetResearchRunResultInput,
                output_model=GetResearchRunResultOutput,
                annotations=DETAIL_READ_TOOL_ANNOTATIONS,
                handler=self.get_research_run_result,
            ),
            ResearchAgentCapability(
                name="list_daily_tracks",
                description=(
                    "List durable DailyTracks newest first with stable opaque pagination; "
                    "requires tracking:read and returns compact summaries only."
                ),
                required_scope=ResearchAgentScope.TRACKING_READ,
                input_model=ListDailyTracksInput,
                output_model=DailyTrackList,
                annotations=READ_ONLY_TOOL_ANNOTATIONS,
                handler=self.list_daily_tracks,
            ),
            ResearchAgentCapability(
                name="get_daily_track",
                description=(
                    "Poll one durable DailyTrack lifecycle, progress, action eligibility, "
                    "timing, block reason, and available result sections; requires "
                    "tracking:read and embeds no observations, positions, or checkpoints."
                ),
                required_scope=ResearchAgentScope.TRACKING_READ,
                input_model=GetDailyTrackInput,
                output_model=DailyTrackPollingDetail,
                annotations=READ_ONLY_TOOL_ANNOTATIONS,
                handler=self.get_daily_track,
            ),
            ResearchAgentCapability(
                name="get_daily_track_result",
                description=(
                    "Read one bounded semantic DailyTrack Result section from its current "
                    "immutable checkpoint; observations and origin positions use stable "
                    "opaque pagination and require tracking:read. Strategy event sections "
                    "page targets, orders, child orders, fills and valuation adjustments "
                    "with supported date/instrument/parent-ID filters and at most 50 rows. "
                    "Event cursors pin their publication across Refresh; restart without "
                    "a cursor to see newly published events."
                    " daily_holdings_status lists independent retention units without renewing. "
                    "daily_holdings requires an explicit unit_id and accepts date/instrument "
                    "filters. Each page scans at most eight partitions; an empty page with "
                    "next_cursor has not finished scanning. Each successful detail read renews "
                    "only that unit for seven days. "
                    "Expired/not_recorded differs from a recorded empty account; no automatic "
                    "rerun occurs. Holdings cursors remain on their original source. "
                    "Large sections return result_page: continue this tool with "
                    "section=result_page, query=original arguments and "
                    "result_cursor=next_result_cursor. Concatenate json_fragment in offset "
                    "order and verify checksum_sha256 before parsing the complete JSON."
                ),
                required_scope=ResearchAgentScope.TRACKING_READ,
                input_model=GetDailyTrackResultInput,
                output_model=GetDailyTrackResultOutput,
                annotations=DETAIL_READ_TOOL_ANNOTATIONS,
                handler=self.get_daily_track_result,
            ),
            ResearchAgentCapability(
                name="start_daily_track",
                description=(
                    "Start one durable DailyTrack from a succeeded Strategy Backtest; "
                    "requires tracking:execute, is non-destructive and idempotent by "
                    "request_id, and continues after the MCP connection closes. Rejects "
                    "non-succeeded or non-Strategy origins, duplicate origins, and full "
                    "active capacity as state conflicts. After acceptance, poll "
                    "get_daily_track after retry_after_seconds."
                ),
                required_scope=ResearchAgentScope.TRACKING_EXECUTE,
                input_model=StartDailyTrackInput,
                output_model=StartDailyTrackOutcome,
                annotations=EFFECTFUL_TOOL_ANNOTATIONS,
                handler=self.start_daily_track,
            ),
            ResearchAgentCapability(
                name="refresh_daily_track",
                description=(
                    "Queue one explicit advance of an active, lagging, idle DailyTrack "
                    "to the latest available Dataset Head; requires tracking:execute, "
                    "is non-destructive and idempotent by request_id, and continues after "
                    "the MCP connection closes. A later Dataset Head requires another "
                    "Refresh. If TRACK_SELECTION_REQUIRED, send selected_track_ids "
                    "once to retain the permitted tracks. "
                    "Selections cannot rotate until Stop finishes. Poll "
                    "get_daily_track after retry_after_seconds."
                ),
                required_scope=ResearchAgentScope.TRACKING_EXECUTE,
                input_model=RefreshDailyTrackInput,
                output_model=RefreshDailyTrackOutcome,
                annotations=EFFECTFUL_TOOL_ANNOTATIONS,
                handler=self.refresh_daily_track,
            ),
            ResearchAgentCapability(
                name="retry_daily_track",
                description=(
                    "Retry one blocked DailyTrack; requires tracking:execute, is "
                    "non-destructive and idempotent by request_id, and may remain blocked "
                    "when the frozen target still cannot fit. Poll get_daily_track after "
                    "retry_after_seconds when status becomes active."
                ),
                required_scope=ResearchAgentScope.TRACKING_EXECUTE,
                input_model=RetryDailyTrackInput,
                output_model=RetryDailyTrackOutcome,
                annotations=EFFECTFUL_TOOL_ANNOTATIONS,
                handler=self.retry_daily_track,
            ),
            ResearchAgentCapability(
                name="stop_daily_track",
                description=(
                    "Irreversibly stop one active or blocked DailyTrack; requires the "
                    "independent tracking:stop scope, is destructive and idempotent by "
                    "request_id, and does not accept a confirmation token. Poll "
                    "get_daily_track after retry_after_seconds while status is stopping."
                ),
                required_scope=ResearchAgentScope.TRACKING_STOP,
                input_model=StopDailyTrackInput,
                output_model=StopDailyTrackOutcome,
                annotations=DESTRUCTIVE_TOOL_ANNOTATIONS,
                handler=self.stop_daily_track,
            ),
            ResearchAgentCapability(
                name="list_research_batches",
                description=(
                    "List durable Research Batches newest first with opaque pagination; "
                    "requires research:read and returns no child Results."
                ),
                required_scope=ResearchAgentScope.RESEARCH_READ,
                input_model=BatchListQuery, output_model=ExperimentPage,
                annotations=READ_ONLY_TOOL_ANNOTATIONS,
                handler=self.list_research_batches,
            ),
            ResearchAgentCapability(
                name="get_research_batch",
                description=(
                    'Read batch progress, counts and the ordered member states and result '
                    'references. '
                ),
                required_scope=ResearchAgentScope.RESEARCH_READ,
                input_model=BatchQuery, output_model=BatchDetail,
                annotations=READ_ONLY_TOOL_ANNOTATIONS,
                handler=self.get_research_batch,
            ),
            ResearchAgentCapability(
                name="cancel_research_batch",
                description=(
                    'Cancel unfinished batch members. Poll get_research_batch for final '
                    'member states. '
                ),
                required_scope=ResearchAgentScope.RESEARCH_CANCEL,
                input_model=BatchCancel, output_model=BatchCancelReceipt,
                annotations=DESTRUCTIVE_TOOL_ANNOTATIONS,
                handler=self.cancel_research_batch,
            ),
            ResearchAgentCapability(
                name="submit_research_batch",
                description=(
                    'Submit 1 to 20 experiments with a shared snapshot, period and universe. '
                    "Poll get_research_batch using the receipt's poll_after_ms. "
                ),
                required_scope=ResearchAgentScope.RESEARCH_EXECUTE,
                input_model=BatchCommand, output_model=BatchReceipt,
                annotations=EFFECTFUL_TOOL_ANNOTATIONS,
                handler=self.submit_research_batch,
            ),
            ResearchAgentCapability(
                name="cancel_experiment",
                description=(
                    "Cancel an owned historical experiment by id and request_id (research:cancel). "
                    "A published experiment keeps its result. Reusing the same key "
                    "returns the original cancellation receipt."
                ),
                required_scope=ResearchAgentScope.RESEARCH_CANCEL,
                input_model=CancelExperimentInput,
                output_model=CancelExperimentReceipt,
                annotations=DESTRUCTIVE_TOOL_ANNOTATIONS,
                handler=self.cancel_experiment,
            ),
            ResearchAgentCapability(
                name="submit_research_run",
                description=(
                    "Submit a fully specified Factor Evaluation or Strategy Backtest, or "
                    "explicitly "
                    "rerun an owned Strategy Run/Track with rerun_source and a new request_id. "
                    "A rerun uses current data and rules; results may differ. It preserves source "
                    "parameters and records rerun_origin without replacing the source. Track "
                    "sources require checkpoint_manifest_sha256 from provenance "
                    "and through_session; "
                    "they run from the original research start. Source reruns additionally require "
                    "research:read (Run) or tracking:read (Track). Reading expired holdings does "
                    "not submit a rerun. All submissions require "
                    "research:execute, is non-destructive, and is idempotent by request_id. "
                    "Invalid research returns a structured rejected outcome with isError=true "
                    "and actionable issues; after "
                    "acceptance, poll get_research_run using retry_after_seconds until terminal. "
                    "The accepted receipt is bounded; get_research_run returns the normalized "
                    "frozen input."
                ),
                required_scope=ResearchAgentScope.RESEARCH_EXECUTE,
                input_model=ResearchRunSubmissionCommand,
                output_model=SubmitResearchRunOutcome,
                annotations=EFFECTFUL_TOOL_ANNOTATIONS,
                handler=self.submit_research_run,
            ),
        )

    def _can_invoke(self, capability: ResearchAgentCapability) -> bool:
        if (capability.name in {"read_result", "read_evidence"}
                and self._authority.permits(ResearchAgentScope.TRACKING_READ)):
            return True
        return self._authority.permits(capability.required_scope)

    def accessible_capabilities(self) -> tuple[ResearchAgentCapability, ...]:
        return tuple(
            capability
            for capability in self._capabilities
            if capability.name in self._allowed_tools
            and self._can_invoke(capability)
        )

    @property
    def authority(self) -> ResearchAgentAuthority:
        return self._authority

    def invoke(
        self,
        name: str,
        arguments: dict[str, object],
        *,
        trace_id: str,
    ) -> ResearchAgentInvocation:
        capability: ResearchAgentCapability | None = None
        for capability in self._capabilities:
            if capability.name == name:
                break
        else:
            capability = None
        if capability is None:
            return ResearchAgentInvocation(
                error=self._tool_error(
                    ResearchAgentErrorCode.INVALID_INPUT,
                    arguments=arguments,
                    trace_id=trace_id,
                    tool_name=name,
                )
            )
        if capability.name not in self._allowed_tools:
            return ResearchAgentInvocation(
                error=self._tool_error(
                    ResearchAgentErrorCode.FORBIDDEN,
                    arguments=arguments,
                    trace_id=trace_id,
                    tool_name=capability.name,
                )
            )
        source_authorized = {"get_experiment", "read_result", "read_evidence"}
        if not self._can_invoke(capability) and name not in source_authorized:
            return ResearchAgentInvocation(
                error=self._tool_error(
                    ResearchAgentErrorCode.FORBIDDEN,
                    arguments=arguments,
                    trace_id=trace_id,
                    tool_name=capability.name,
                )
            )
        try:
            if capability.name in {"lookup_catalog", "cancel_experiment", "get_experiment"}:
                validate_tool_input(capability.name, arguments)
            validated = TypeAdapter(capability.input_model).validate_python(arguments)
        except ValidationError as error:
            if name == "submit_research_batch":
                diagnostic = invalid_batch_input(arguments, error.errors()[0]["loc"]).error
                failure = self._tool_error(
                    ResearchAgentErrorCode.INVALID_INPUT,
                    arguments=arguments,
                    trace_id=trace_id,
                    tool_name=name,
                )
                return ResearchAgentInvocation(
                    error=failure.model_copy(update={"diagnostic": diagnostic})
                )
            return ResearchAgentInvocation(
                error=self._tool_error(
                    ResearchAgentErrorCode.INVALID_INPUT,
                    arguments=arguments,
                    trace_id=trace_id,
                    tool_name=capability.name,
                    issues=input_issues(error, capability.input_schema()),
                )
            )
        if not isinstance(validated, BaseModel):
            return ResearchAgentInvocation(
                error=self._tool_error(
                    ResearchAgentErrorCode.INTERNAL,
                    arguments=arguments,
                    trace_id=trace_id,
                    tool_name=capability.name,
                ),
                exception=TypeError("Research Agent input contract must produce a model"),
            )
        validated_arguments = validated.model_dump(
            exclude_unset=capability.name in PUBLIC_RESEARCH_TOOLS
        )
        try:
            result = capability.handler(**validated_arguments)
            validated_result = TypeAdapter(capability.output_model).validate_python(result)
            if not isinstance(validated_result, BaseModel):
                raise TypeError("Research Agent output contract must produce a model")
            return ResearchAgentInvocation(result=validated_result)
        except ResearchOperationError as error:
            diagnostic = error.response.error
            return ResearchAgentInvocation(error=ResearchAgentToolError(
                code=ResearchAgentErrorCode(diagnostic.code), message=diagnostic.message[:200],
                retryable=diagnostic.retryable, trace_id=trace_id, diagnostic=diagnostic,
                retry_after_seconds=(None if diagnostic.retry_after_ms is None
                                     else (diagnostic.retry_after_ms + 999) // 1000),
                context=safe_tool_call_context(capability.name, validated_arguments,
                                               known_tool_names=RESEARCH_AGENT_TOOL_NAMES),
            ))
        except ResearchAgentExpectedFailure as error:
            return ResearchAgentInvocation(
                error=self._tool_error(
                    error.code,
                    arguments=validated_arguments,
                    trace_id=trace_id,
                    tool_name=capability.name,
                    retryable=error.retryable,
                    retry_after_seconds=error.retry_after_seconds,
                    issues=error.issues,
                )
            )
        except Exception as exception:
            return ResearchAgentInvocation(
                error=self._tool_error(
                    ResearchAgentErrorCode.INTERNAL,
                    arguments=validated_arguments,
                    trace_id=trace_id,
                    tool_name=capability.name,
                ),
                exception=exception,
            )

    def _tool_error(
        self,
        code: ResearchAgentErrorCode,
        *,
        arguments: dict[str, object],
        trace_id: str,
        tool_name: str,
        retryable: bool = False,
        retry_after_seconds: int | None = None,
        issues: list[ResearchAgentInputIssue] | None = None,
    ) -> ResearchAgentToolError:
        messages = {
            ResearchAgentErrorCode.INVALID_INPUT: "Tool input is invalid",
            ResearchAgentErrorCode.CURSOR_EXPIRED: "Page cursor has expired",
            ResearchAgentErrorCode.DATA_REF_UNAVAILABLE: "Requested dataset is unavailable",
            ResearchAgentErrorCode.FORBIDDEN: "Tool authority is insufficient",
            ResearchAgentErrorCode.NOT_FOUND: "Requested resource was not found",
            ResearchAgentErrorCode.STATE_CONFLICT: "Resource state does not allow this operation",
            ResearchAgentErrorCode.IDEMPOTENCY_CONFLICT: "Request identifier conflicts",
            ResearchAgentErrorCode.TEMPORARILY_UNAVAILABLE: "Tool is temporarily unavailable",
            ResearchAgentErrorCode.INTERNAL: "Tool execution failed",
        }
        message = messages.get(code)
        if message is None:
            raise ValueError(f"unsupported Research Agent error mapping: {code.value}")
        return ResearchAgentToolError(
            code=code,
            message=message,
            retryable=retryable,
            trace_id=trace_id,
            retry_after_seconds=retry_after_seconds,
            issues=issues or [],
            context=safe_tool_call_context(
                tool_name,
                arguments,
                known_tool_names=RESEARCH_AGENT_TOOL_NAMES,
            ),
        )

    def get_research_context(
        self,
        folder_cursor: str | None = None,
        folder_limit: int = 20,
    ) -> ResearchContext:
        self._require(ResearchAgentScope.RESEARCH_READ)
        request = GetResearchContextInput(folder_cursor=folder_cursor, folder_limit=folder_limit)
        try:
            overview = self._modules.data_overview.overview()
            folder_items = self._modules.research_folders.context_folders(
                self._authority.researcher_id
            ).items
        except (
            DatasetOverviewTemporarilyUnavailable,
            ResearchFolderTemporarilyUnavailable,
        ) as error:
            raise _temporarily_unavailable() from error
        constraints = self._modules.research_authoring.constraints()
        folders = sorted(
            folder_items,
            key=lambda item: (not item.is_default, item.created_at, item.id),
        )
        try:
            return self._modules.pagination.page(
                folders,
                identity=str(self._authority.researcher_id),
                query={"tool": "get_research_context"},
                cursor=request.folder_cursor,
                limit=request.folder_limit,
                byte_budget=RESEARCH_CONTEXT_PAGE_BYTES,
                build=lambda kept, next_cursor: ResearchContext(
                    data_overview=overview,
                    authoring_constraints=constraints,
                    authoring_guide=self._modules.research_authoring.guide(),
                    folders=ResearchContextFolders(items=kept, next_cursor=next_cursor),
                ),
            )
        except InvalidPageCursor as error:
            raise ResearchAgentExpectedFailure(ResearchAgentErrorCode.INVALID_INPUT) from error

    def get_authoring_reference(
        self, topic: AuthoringTopic = "workflow", symbol: str | None = None,
    ) -> AuthoringReference:
        self._require(ResearchAgentScope.RESEARCH_READ)
        request = AuthoringReferenceQuery(topic=topic, symbol=symbol)
        return self._modules.research_authoring.reference(request.topic, request.symbol)

    def lookup_catalog(self, **arguments: object) -> CatalogPage:
        self._require(ResearchAgentScope.RESEARCH_READ)
        return self._modules.catalog.lookup(
            self._authority.researcher_id, CatalogQuery.model_validate(arguments),
        )

    def read_evidence(self, **arguments) -> ResultRead:
        return self._modules.results.read(
            self._authority, EvidenceQuery.model_validate(arguments),
        )

    def read_result(self, **arguments) -> ResultRead:
        return self._modules.results.read(
            self._authority, ResultQuery.model_validate(arguments),
        )

    def run_experiment(self, **arguments) -> ExperimentReceipt:
        self._require(ResearchAgentScope.RESEARCH_EXECUTE)
        return self._modules.experiments.submit(
            self._authority, ExperimentCommand.model_validate(arguments),
        )

    def stop_forward_test(self, **params):
        return self._modules.forward_tests.stop(self._authority, StopForward(**params))

    def refresh_forward_test(self, **params):
        return self._modules.forward_tests.refresh(self._authority, RefreshForward(**params))

    def start_forward_test(self, **params):
        return self._modules.forward_tests.start(self._authority, StartForward(**params))

    def list_forward_tests(self, **params):
        return self._modules.forward_tests.list(self._authority, ForwardList(**params))

    def get_forward_test(self, **params):
        return self._modules.forward_tests.get(self._authority, GetForward(**params))

    def list_research_folders(self, **params):
        return self._modules.research_folders.list(self._authority, PageQuery(**params))

    def list_experiments(self, **arguments) -> ExperimentPage:
        return self._modules.experiments.list(self._authority, ExperimentListQuery(**arguments))

    def get_experiment(self, id: str, include_plan: bool = False) -> ExperimentDetail:
        return self._modules.experiments.get(
            self._authority, ExperimentQuery(id=id, include_plan=include_plan),
        )

    def validate_plan(self, plan: dict, context: dict) -> PlanValidation:
        self._require(ResearchAgentScope.RESEARCH_READ)
        return self._modules.plans.compile(
            self._authority, PlanRequest(plan=plan, context=context),
        ).preview

    def diagnose_alpha_formula(
        self, source: FormulaSource, context: FormulaContext = "signal",
    ) -> FormulaDiagnostics:
        self._require(ResearchAgentScope.RESEARCH_READ)
        request = DiagnoseAlphaFormulaInput(source=source, context=context)
        return self._modules.alpha_language.diagnose(request.source, context=request.context)

    def diagnose_research_spec(self, spec: ResearchSpec) -> ResearchSpecDiagnostics:
        self._require(ResearchAgentScope.RESEARCH_READ)
        request = DiagnoseResearchSpecInput(spec=spec)
        try:
            return self._modules.research_runs.diagnose_research_spec(request.spec)
        except ResearchRunTemporarilyUnavailable as error:
            raise _temporarily_unavailable() from error

    def list_research_runs(self, **query_fields: object) -> ResearchRunList:
        self._require(ResearchAgentScope.RESEARCH_READ)
        request = ListResearchRunsInput.model_validate(query_fields)
        try:
            return self._modules.research_runs.list(
                self._authority.researcher_id, **request.model_dump(),
            )
        except ResearchRunInvalidCursor as error:
            raise ResearchAgentExpectedFailure(ResearchAgentErrorCode.INVALID_INPUT, issues=[
                ResearchAgentInputIssue(path=["cursor"], code="invalid_cursor",
                    message="Cursor does not match this caller or query; restart without cursor.")
            ]) from error
        except ResearchRunTemporarilyUnavailable as error:
            raise _temporarily_unavailable() from error

    def get_research_run(self, run_id: str) -> ResearchRunPollingDetail:
        self._require(ResearchAgentScope.RESEARCH_READ)
        try:
            detail = self._modules.research_runs.get_polling_detail(
                self._authority.researcher_id,
                run_id,
            )
        except ResearchRunTemporarilyUnavailable as error:
            raise _temporarily_unavailable() from error
        if detail is None:
            raise ResearchAgentExpectedFailure(ResearchAgentErrorCode.NOT_FOUND)
        return detail

    def get_research_run_result(self, **query_fields: object) -> BaseModel:
        self._require(ResearchAgentScope.RESEARCH_READ)
        request = TypeAdapter(GetResearchRunResultInput).validate_python(query_fields)
        query = request.query if isinstance(request, ResearchRunResultPageInput) else request
        cursor = request.result_cursor if isinstance(request, ResearchRunResultPageInput) else None
        try:
            result = self._modules.research_runs.get_result_section(
                self._authority.researcher_id,
                query,
            )
        except ResearchRunInvalidCursor as error:
            raise ResearchAgentExpectedFailure(ResearchAgentErrorCode.INVALID_INPUT) from error
        except (
            ResearchRunResultSectionIncompatible,
            ResearchRunResultUnavailable,
        ) as error:
            raise ResearchAgentExpectedFailure(ResearchAgentErrorCode.STATE_CONFLICT) from error
        except ResearchRunTemporarilyUnavailable as error:
            raise _temporarily_unavailable() from error
        if result is None:
            raise ResearchAgentExpectedFailure(ResearchAgentErrorCode.NOT_FOUND)
        if not isinstance(result, BaseModel):
            raise TypeError("ResearchRun Result module returned an invalid section")
        result = TypeAdapter(ResearchRunResultSectionResponse).validate_python(result)
        return self._page_result(result, query=query, cursor=cursor, kind="research_run")

    def list_daily_tracks(
        self,
        cursor: str | None = None,
        limit: int = 20,
    ) -> DailyTrackList:
        self._require(ResearchAgentScope.TRACKING_READ)
        try:
            return self._modules.daily_tracks.list(
                self._authority.researcher_id,
                cursor=cursor,
                limit=limit,
            )
        except DailyTrackInvalidCursor as error:
            raise ResearchAgentExpectedFailure(ResearchAgentErrorCode.INVALID_INPUT) from error
        except DailyTrackTemporarilyUnavailable as error:
            raise _temporarily_unavailable() from error

    def get_daily_track(self, track_id: str) -> DailyTrackPollingDetail:
        self._require(ResearchAgentScope.TRACKING_READ)
        try:
            track = self._modules.daily_tracks.get_polling_detail(
                self._authority.researcher_id,
                track_id,
            )
        except DailyTrackTemporarilyUnavailable as error:
            raise _temporarily_unavailable() from error
        if track is None:
            raise ResearchAgentExpectedFailure(ResearchAgentErrorCode.NOT_FOUND)
        return track

    def get_daily_track_result(self, **query_fields: object) -> BaseModel:
        self._require(ResearchAgentScope.TRACKING_READ)
        request = TypeAdapter(GetDailyTrackResultInput).validate_python(query_fields)
        query = request.query if isinstance(request, DailyTrackResultPageInput) else request
        cursor = request.result_cursor if isinstance(request, DailyTrackResultPageInput) else None
        try:
            result = self._modules.daily_tracks.get_result_section(
                self._authority.researcher_id,
                query,
            )
        except DailyTrackInvalidCursor as error:
            raise ResearchAgentExpectedFailure(ResearchAgentErrorCode.INVALID_INPUT) from error
        except DailyTrackResultUnavailable as error:
            raise ResearchAgentExpectedFailure(ResearchAgentErrorCode.STATE_CONFLICT) from error
        except DailyTrackTemporarilyUnavailable as error:
            raise _temporarily_unavailable() from error
        if result is None:
            raise ResearchAgentExpectedFailure(ResearchAgentErrorCode.NOT_FOUND)
        if not isinstance(result, BaseModel):
            raise TypeError("DailyTrack Result module returned an invalid section")
        result = TypeAdapter(DailyTrackResultSectionResponse).validate_python(result)
        return self._page_result(result, query=query, cursor=cursor, kind="daily_track")

    def _page_result(
        self, result: BaseModel, *, query: BaseModel, cursor: str | None, kind: str,
    ) -> BaseModel:
        try:
            return self._modules.pagination.result_page(
                result, query=query, cursor=cursor,
                identity=f"{kind}:{self._authority.researcher_id}",
            )
        except InvalidPageCursor as error:
            raise ResearchAgentExpectedFailure(
                ResearchAgentErrorCode.INVALID_INPUT,
                issues=[ResearchAgentInputIssue(
                    path=["result_cursor"], code="invalid_cursor",
                    message="Result cursor does not match this caller, query or result; "
                            "restart the original section query without result_cursor.",
                )],
            ) from error

    def start_daily_track(
        self,
        run_id: str,
        request_id: str,
    ) -> StartDailyTrackOutcome:
        self._require(ResearchAgentScope.TRACKING_EXECUTE)
        try:
            outcome = self._modules.research_runs.start_tracking_with_outcome(
                self._authority.researcher_id,
                run_id,
                StartTrackingCommand(request_id=request_id),
            )
        except ResearchRunStartTrackingConflict as error:
            raise ResearchAgentExpectedFailure(
                ResearchAgentErrorCode.IDEMPOTENCY_CONFLICT
            ) from error
        except ResearchRunTrackingUnavailable as error:
            raise ResearchAgentExpectedFailure(ResearchAgentErrorCode.STATE_CONFLICT) from error
        except ResearchRunTrackingTemporarilyUnavailable as error:
            raise _temporarily_unavailable() from error
        if outcome is None:
            raise ResearchAgentExpectedFailure(ResearchAgentErrorCode.NOT_FOUND)
        return StartDailyTrackOutcome(
            track_id=outcome.track.id,
            status=outcome.status,
            replayed=outcome.replayed,
            retry_after_seconds=outcome.retry_after_seconds,
        )

    def retry_daily_track(
        self,
        track_id: str,
        request_id: str,
        selected_track_ids: list[str] | None = None,
    ) -> RetryDailyTrackOutcome:
        self._require(ResearchAgentScope.TRACKING_EXECUTE)
        try:
            outcome = self._modules.daily_tracks.retry_with_outcome(
                self._authority.researcher_id,
                track_id,
                RetryDailyTrackCommand(
                    request_id=request_id, selected_track_ids=selected_track_ids
                ),
            )
        except TrackingSelectionError as error:
            raise ResearchAgentExpectedFailure(
                ResearchAgentErrorCode.STATE_CONFLICT,
                issues=[ResearchAgentInputIssue(
                    path=["selected_track_ids"], code=error.code,
                    message=(f"Select up to {error.limit} tracks. Existing selected slots require "
                             "Stop to finish before replacement; use list_daily_tracks to choose."),
                )],
            ) from error
        except DailyTrackRetryConflict as error:
            raise ResearchAgentExpectedFailure(
                ResearchAgentErrorCode.IDEMPOTENCY_CONFLICT
            ) from error
        except DailyTrackRetryUnavailable as error:
            raise ResearchAgentExpectedFailure(ResearchAgentErrorCode.STATE_CONFLICT) from error
        except DailyTrackTemporarilyUnavailable as error:
            raise _temporarily_unavailable() from error
        if outcome is None:
            raise ResearchAgentExpectedFailure(ResearchAgentErrorCode.NOT_FOUND)
        return RetryDailyTrackOutcome(
            track_id=outcome.track.id,
            status=outcome.track.status,
            replayed=outcome.replayed,
            retry_after_seconds=outcome.retry_after_seconds,
        )

    def refresh_daily_track(
        self,
        track_id: str,
        request_id: str,
        selected_track_ids: list[str] | None = None,
    ) -> RefreshDailyTrackOutcome:
        self._require(ResearchAgentScope.TRACKING_EXECUTE)
        try:
            outcome = self._modules.daily_tracks.refresh_with_outcome(
                self._authority.researcher_id,
                track_id,
                RefreshDailyTrackCommand(
                    request_id=request_id, selected_track_ids=selected_track_ids
                ),
            )
        except TrackingSelectionError as error:
            raise ResearchAgentExpectedFailure(
                ResearchAgentErrorCode.STATE_CONFLICT,
                issues=[ResearchAgentInputIssue(
                    path=["selected_track_ids"], code=error.code,
                    message=(f"Select up to {error.limit} tracks. Existing selected slots require "
                             "Stop to finish before replacement; use list_daily_tracks to choose."),
                )],
            ) from error
        except DailyTrackRefreshConflict as error:
            raise ResearchAgentExpectedFailure(
                ResearchAgentErrorCode.IDEMPOTENCY_CONFLICT
            ) from error
        except DailyTrackRefreshUnavailable as error:
            raise ResearchAgentExpectedFailure(ResearchAgentErrorCode.STATE_CONFLICT) from error
        except DailyTrackTemporarilyUnavailable as error:
            raise _temporarily_unavailable() from error
        if outcome is None:
            raise ResearchAgentExpectedFailure(ResearchAgentErrorCode.NOT_FOUND)
        return RefreshDailyTrackOutcome(
            track_id=outcome.track.id,
            status=outcome.track.status,
            replayed=outcome.replayed,
            retry_after_seconds=outcome.retry_after_seconds,
        )

    def stop_daily_track(
        self,
        track_id: str,
        request_id: str,
    ) -> StopDailyTrackOutcome:
        self._require(ResearchAgentScope.TRACKING_STOP)
        try:
            outcome = self._modules.daily_tracks.stop_with_outcome(
                self._authority.researcher_id,
                track_id,
                StopDailyTrackCommand(request_id=request_id),
            )
        except DailyTrackStopConflict as error:
            raise ResearchAgentExpectedFailure(
                ResearchAgentErrorCode.IDEMPOTENCY_CONFLICT
            ) from error
        except DailyTrackStopUnavailable as error:
            raise ResearchAgentExpectedFailure(ResearchAgentErrorCode.STATE_CONFLICT) from error
        except DailyTrackTemporarilyUnavailable as error:
            raise _temporarily_unavailable() from error
        if outcome is None:
            raise ResearchAgentExpectedFailure(ResearchAgentErrorCode.NOT_FOUND)
        return StopDailyTrackOutcome(
            track_id=outcome.track.id,
            status=outcome.track.status,
            replayed=outcome.replayed,
            retry_after_seconds=outcome.retry_after_seconds,
        )

    def cancel_experiment(
        self,
        id: str,
        request_id: str,
    ) -> CancelExperimentReceipt:
        self._require(ResearchAgentScope.RESEARCH_CANCEL)
        try:
            outcome = self._modules.research_runs.cancel(
                self._authority.researcher_id,
                id,
                ResearchRunCancelCommand(request_id=request_id),
            )
        except ResearchRunCancelConflict as error:
            raise ResearchAgentExpectedFailure(ResearchAgentErrorCode(error.code)) from error
        except ResearchRunTemporarilyUnavailable as error:
            raise _temporarily_unavailable() from error
        if outcome is None:
            raise ResearchAgentExpectedFailure(ResearchAgentErrorCode.NOT_FOUND)
        return outcome

    def list_research_batches(self, **params):
        return self._modules.research_batches.list(self._authority, BatchListQuery(**params))

    def get_research_batch(self, id):
        return self._modules.research_batches.get(self._authority, id)

    def cancel_research_batch(self, **params):
        return self._modules.research_batches.cancel(self._authority, BatchCancel(**params))

    def submit_research_batch(self, **params):
        return self._modules.research_batches.submit(self._authority, BatchCommand(**params))

    def submit_research_run(self, **command_fields: object) -> BaseModel:
        self._require(ResearchAgentScope.RESEARCH_EXECUTE)
        command = TypeAdapter(ResearchRunSubmissionCommand).validate_python(command_fields)
        if isinstance(command, CurrentDataRerunCommand):
            source_scope = (ResearchAgentScope.TRACKING_READ
                            if isinstance(command.rerun_source, DailyTrackRerunSource)
                            else ResearchAgentScope.RESEARCH_READ)
            if not self._authority.permits(source_scope):
                raise ResearchAgentExpectedFailure(ResearchAgentErrorCode.FORBIDDEN)
        try:
            outcome = self._modules.research_runs.admit_with_outcome(
                self._authority.researcher_id,
                command,
            )
        except ResearchRunAdmissionConflict as error:
            raise ResearchAgentExpectedFailure(
                ResearchAgentErrorCode.IDEMPOTENCY_CONFLICT
            ) from error
        except ResearchRunTemporarilyUnavailable as error:
            raise _temporarily_unavailable() from error
        if isinstance(outcome, ResearchRunAdmissionAccepted):
            return SubmitResearchRunAccepted(
                run_id=outcome.run.id,
                status=outcome.run.status,
                replayed=outcome.replayed,
                retry_after_seconds=outcome.retry_after_seconds,
            )
        return SubmitResearchRunRejected(
            issues=outcome.issues,
            replayed=outcome.replayed,
        )

    def _require(self, scope: ResearchAgentScope) -> None:
        if not self._authority.permits(scope):
            raise ResearchAgentForbidden(
                f"{self._authority.subject} lacks required scope {scope.value}"
            )


def local_operator_authority(
    *,
    researcher_id: UUID,
    enable_research_cancel: bool = False,
    enable_tracking_stop: bool = False,
) -> ResearchAgentAuthority:
    scopes = {
        ResearchAgentScope.RESEARCH_READ,
        ResearchAgentScope.RESEARCH_EXECUTE,
        ResearchAgentScope.TRACKING_READ,
        ResearchAgentScope.TRACKING_EXECUTE,
    }
    if enable_research_cancel:
        scopes.add(ResearchAgentScope.RESEARCH_CANCEL)
    if enable_tracking_stop:
        scopes.add(ResearchAgentScope.TRACKING_STOP)
    return ResearchAgentAuthority(
        subject="local_operator",
        researcher_id=researcher_id,
        scopes=frozenset(scopes),
    )


def _temporarily_unavailable() -> ResearchAgentExpectedFailure:
    return ResearchAgentExpectedFailure(
        ResearchAgentErrorCode.TEMPORARILY_UNAVAILABLE,
        retryable=True,
        retry_after_seconds=2,
    )
