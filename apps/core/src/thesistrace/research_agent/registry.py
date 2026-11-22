from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Protocol
from uuid import UUID

from mcp.types import ToolAnnotations
from pydantic import BaseModel, TypeAdapter, ValidationError

from thesistrace.alpha_language.models import (
    FormulaContext,
    FormulaDiagnostics,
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
from thesistrace.research_agent.models import (
    CancelExperimentInput,
    ResearchAgentAuthority,
    ResearchAgentErrorCode,
    ResearchAgentInputIssue,
    ResearchAgentScope,
    ResearchAgentToolError,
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
from thesistrace.research_authoring.plans import PlanRequest, PlanValidation, ResearchPlans
from thesistrace.research_contract import tool_names, tool_schema, validate_tool_input
from thesistrace.research_errors import ResearchOperationError
from thesistrace.research_folder.service import ResearchFolderService
from thesistrace.research_management import FolderPage, PageQuery
from thesistrace.research_run import (
    CancelExperimentReceipt,
    ResearchRunCancelCommand,
)
from thesistrace.research_run.lists import ExperimentListQuery, ExperimentPage
from thesistrace.research_run.reports import EvidenceQuery, ResearchResults, ResultQuery, ResultRead


class AlphaAuthoringLanguage(Protocol):
    def diagnose(
        self, source: str, *, context: FormulaContext = "signal",
    ) -> FormulaDiagnostics: ...


@dataclass(frozen=True)
class ResearchAgentModules:
    catalog: ResearchCatalog
    plans: ResearchPlans
    experiments: ResearchExperiments
    results: ResearchResults
    research_folders: ResearchFolderService
    research_batches: ResearchBatches
    forward_tests: ForwardTests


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
        return tool_schema(self.name, "inputSchema")

    def output_schema(self) -> dict[str, object]:
        return tool_schema(self.name, "outputSchema")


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

RESEARCH_AGENT_TOOL_NAMES = tool_names()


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
        validated_arguments = validated.model_dump(exclude_unset=True)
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


    def cancel_experiment(
        self,
        id: str,
        request_id: str,
    ) -> CancelExperimentReceipt:
        return self._modules.experiments.cancel(
            self._authority, id, ResearchRunCancelCommand(request_id=request_id)
        )

    def list_research_batches(self, **params):
        return self._modules.research_batches.list(self._authority, BatchListQuery(**params))

    def get_research_batch(self, id):
        return self._modules.research_batches.get(self._authority, id)

    def cancel_research_batch(self, **params):
        return self._modules.research_batches.cancel(self._authority, BatchCancel(**params))

    def submit_research_batch(self, **params):
        return self._modules.research_batches.submit(self._authority, BatchCommand(**params))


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
