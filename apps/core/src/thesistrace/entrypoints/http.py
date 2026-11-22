from __future__ import annotations

import argparse
import json
import re
from collections.abc import AsyncIterator, Callable, Mapping, Sequence
from contextlib import asynccontextmanager
from datetime import datetime
from time import perf_counter_ns
from typing import Annotated, Literal
from uuid import UUID, uuid4

import uvicorn
from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request, status
from fastapi.exception_handlers import request_validation_exception_handler
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, PlainTextResponse
from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, ValidationError
from starlette.concurrency import run_in_threadpool
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.responses import Response
from starlette.routing import Route

from thesistrace._http_body import BoundedRequestBody
from thesistrace.alpha_language import AlphaAuthoringCatalog, alpha_language
from thesistrace.benchmark import (
    INTERNAL_STRATEGY_METRIC_PATH,
    InternalAnnualizedExcessRequest,
    InternalAnnualizedExcessResponse,
    StrategyComparisonError,
    StrategyComparisonFacts,
)
from thesistrace.daily_holding_queries import HoldingPageResponse, HoldingQueryInput
from thesistrace.daily_track import (
    DailyTrackComparison,
    DailyTrackDeleteConflict,
    DailyTrackDetail,
    DailyTrackDetailUnavailable,
    DailyTrackInvalidCursor,
    DailyTrackList,
    DailyTrackRefreshConflict,
    DailyTrackRefreshUnavailable,
    DailyTrackRetryConflict,
    DailyTrackRetryUnavailable,
    DailyTrackStopConflict,
    DailyTrackStopUnavailable,
    DailyTrackSummary,
    DailyTrackTemporarilyUnavailable,
    RefreshDailyTrackCommand,
    RetryDailyTrackCommand,
    StopDailyTrackCommand,
)
from thesistrace.daily_track.forward import (
    ForwardDetail,
    ForwardList,
    ForwardPage,
    ForwardReceipt,
    GetForward,
    PublicationPage,
    StartForward,
    StopForward,
    StopReceipt,
)
from thesistrace.daily_track.forward_refresh import RefreshForward, RefreshReceipt
from thesistrace.daily_track.models import (
    DailyTrackCommonInputObservationsResultSection,
    DailyTrackCommonInputObservationsResultSectionInput,
    DailyTrackResultSectionInput,
)
from thesistrace.daily_track.quota import TrackingSelectionError
from thesistrace.daily_track.service import DailyTrackResultReadFailed, DailyTrackResultUnavailable
from thesistrace.data import (
    DataOverview,
    DataRefreshError,
    DataRefreshInvalidCursor,
    DatasetOperationalStatus,
    DatasetOperationalStatusService,
    DatasetOverviewService,
    DatasetOverviewTemporarilyUnavailable,
    FinancialRefreshProgress,
    RefreshOutcome,
    validate_financial_refresh_request,
    validate_industry_refresh_request,
    validate_market_refresh_request,
    validate_refresh_action_request,
)
from thesistrace.entrypoints.alpha_http import install_alpha_http
from thesistrace.entrypoints.authentication import (
    AuthSessionUnavailable,
    CoreAuthVerifier,
    CoreHttpSettings,
    InvalidLoginSession,
    InvalidOperatorProof,
    OperatorAccessNotFound,
    OperatorAuthorizer,
    SessionVerifier,
)
from thesistrace.entrypoints.research_schema import install_public_research_schemas
from thesistrace.entrypoints.runtime import CoreRuntime, CoreSettings, open_core_runtime
from thesistrace.operational_events import (
    OperationalEvent,
    OperationalEventWriter,
    emit_operational_event,
    sanitized_exception_context,
)
from thesistrace.research_access import ResearchActor, ResearchScope
from thesistrace.research_agent import (
    ResearchAgentHTTPConfiguration,
    ResearchAgentModules,
    ResearchAgentProductionSettings,
    create_research_agent_http_transport,
)
from thesistrace.research_agent.http_server import ResearcherBoundTokenVerifier, delegated_actor
from thesistrace.research_authoring.batches import (
    BatchCancel,
    BatchCancelReceipt,
    BatchCommand,
    BatchDetail,
    BatchListQuery,
    BatchReceipt,
    invalid_batch_input,
)
from thesistrace.research_authoring.catalog import CatalogPage, CatalogQuery
from thesistrace.research_authoring.experiments import (
    ExperimentCommand,
    ExperimentDetail,
    ExperimentQuery,
    ExperimentReceipt,
)
from thesistrace.research_authoring.plans import PlanRequest, PlanValidation
from thesistrace.research_authoring.reference_models import (
    AuthoringReference,
    AuthoringReferenceQuery,
)
from thesistrace.research_batch import (
    ResearchBatchAdmissionIssue,
)
from thesistrace.research_contract import input_field_names, shared_rest_tool
from thesistrace.research_errors import (
    ErrorResponse,
    ResearchOperationError,
    ResourceId,
    json_pointer,
)
from thesistrace.research_folder import (
    ResearchFolderTemporarilyUnavailable,
)
from thesistrace.research_management import (
    FolderCommand,
    FolderPage,
    FolderReceipt,
    OrganizationReceipt,
    OrganizeCommand,
    OwnerCommand,
    PageQuery,
)
from thesistrace.research_run import (
    CancelExperimentReceipt,
    ResearchKind,
    ResearchRunAdmissionConflict,
    ResearchRunAdmissionRejected,
    ResearchRunAdmissionRejection,
    ResearchRunCancelCommand,
    ResearchRunCancelConflict,
    ResearchRunDetail,
    ResearchRunMetricFilters,
    ResearchRunPage,
    ResearchRunResultUnavailable,
    ResearchRunSortDirection,
    ResearchRunSortKey,
    ResearchRunStartTrackingConflict,
    ResearchRunSubmissionCommand,
    ResearchRunSummary,
    ResearchRunTemporarilyUnavailable,
    ResearchRunTrackingTemporarilyUnavailable,
    ResearchRunTrackingUnavailable,
    StartTrackingCommand,
)
from thesistrace.research_run.lists import ExperimentListQuery, ExperimentPage
from thesistrace.research_run.models import (
    CommonInputObservationsResultSection,
    CommonInputObservationsResultSectionInput,
    FactorObservationsResultSection,
    FactorObservationsResultSectionInput,
    FactorPeriodsResultSection,
    FactorPeriodsResultSectionInput,
    ResearchResourceId,
    ResearchRunResultSectionInput,
    ResearchSpec,
    ResearchSpecDiagnostics,
)
from thesistrace.research_run.reports import EvidenceQuery, ResultQuery, ResultRead
from thesistrace.research_run.service import (
    ResearchRunInvalidCursor,
    ResearchRunResultReadFailed,
    ResearchRunResultSectionIncompatible,
)
from thesistrace.researcher import ResearcherBootstrapResult, ResearcherIdentity
from thesistrace.strategy_evidence import StrategyEventPageResponse, StrategyEventQueryInput

CORE_HTTP_MAX_BODY_BYTES = 64 * 1024 * 1024
_HEALTH_PATHS = frozenset({"/health/live", "/health/ready"})
_JSON_CONTENT_TYPE = re.compile(
    r"""^\s*application/json\s*(?:;\s*[!#$%&'*+\-.^_`|~0-9A-Za-z]+\s*=\s*(?:[!#$%&'*+\-.^_`|~0-9A-Za-z]+|"(?:[^"\\\r\n]|\\.)*"))*\s*$""",
    re.ASCII | re.IGNORECASE,
)


class DataView(DataOverview):
    catalog: AlphaAuthoringCatalog


class DatasetRefreshSubmission(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    as_of: str = Field(min_length=1, max_length=128)
    idempotency_key: str = Field(min_length=1, max_length=512)
    proof: str = Field(min_length=80, max_length=80)


class DatasetRefreshOperation(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    as_of: datetime
    attempt_count: int = Field(ge=0)
    data_through_session: str | None
    failure_code: str | None
    idempotency_key: str
    kind: Literal["dataset"]
    phase: str | None
    completed_stages: tuple[str, ...]
    last_failure_code: str | None
    last_refresh_at: datetime | None
    outcome: Literal["published", "no_change"] | None
    status: Literal["accepted", "running", "succeeded", "failed", "cancelled"]


class FinancialRefreshSubmission(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    idempotency_key: str = Field(min_length=1, max_length=512)
    observation_through_session: str = Field(min_length=10, max_length=10)
    proof: str = Field(min_length=80, max_length=80)


class FinancialRefreshOperation(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    accepted_instrument_count: int | None = Field(default=None, ge=0)
    attempt_count: int = Field(ge=0)
    checked_no_structured_change_count: int | None = Field(default=None, ge=0)
    data_through_session: str | None
    discovery_gap_count: int | None = Field(default=None, ge=0)
    failed_instrument_count: int | None = Field(default=None, ge=0)
    failure_code: str | None
    financial_complete_through_session: str | None
    idempotency_key: str
    kind: Literal["financial"]
    last_failure_code: str | None
    last_refresh_at: datetime | None
    matched_trigger_count: int | None = Field(default=None, ge=0)
    observation_through_session: str
    outcome: (
        Literal[
            "published",
            "no_change",
            "degraded",
            "business_rejected",
            "infrastructure_failed",
        ]
        | None
    )
    pending_instrument_count: int | None = Field(default=None, ge=0)
    progress: FinancialRefreshProgress | None = None
    status: Literal["accepted", "running", "succeeded", "failed"]


class IndustryRefreshSubmission(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    idempotency_key: str = Field(min_length=1, max_length=512)
    observation_through_session: str = Field(min_length=10, max_length=10)
    proof: str = Field(min_length=80, max_length=80)


class IndustryRefreshOperation(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    attempt_count: int = Field(ge=0)
    data_through_session: str | None
    failure_code: str | None
    idempotency_key: str
    kind: Literal["industry"]
    last_failure_code: str | None
    last_refresh_at: datetime | None
    observation_through_session: str
    outcome: (
        Literal[
            "published",
            "no_change",
            "business_rejected",
            "infrastructure_failed",
        ]
        | None
    )
    status: Literal["accepted", "running", "succeeded", "failed"]


DataRefreshKind = Literal["market", "financial", "industry", "dataset"]


class DataRefreshCancelCommand(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    kind: Literal["dataset"]
    proof: str = Field(min_length=80, max_length=80)
    source_idempotency_key: str = Field(min_length=1, max_length=512)
    target: str = Field(min_length=1, max_length=128)


class DataRefreshRetryCommand(DataRefreshCancelCommand):
    new_idempotency_key: str = Field(min_length=1, max_length=512)


class DataRefreshActionReceipt(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    as_of: datetime | None
    idempotency_key: str
    kind: DataRefreshKind
    observation_through_session: str | None
    status: Literal["accepted", "cancelled"]


def research_session_actor(request: Request) -> ResearchActor:
    delegated = getattr(request.state, "delegated_actor", None)
    return delegated if delegated is not None else ResearchActor.owner(_researcher_id(request))


SessionActor = Annotated[ResearchActor, Depends(research_session_actor)]


def create_app(
    settings: CoreSettings | None = None,
    *,
    auth_verifier: SessionVerifier | None = None,
    operator_authorizer: OperatorAuthorizer | None = None,
    event_sink: OperationalEventWriter | None = None,
    http_request_id_factory: Callable[[], str] | None = None,
    monotonic_ns: Callable[[], int] | None = None,
    public_origin: str | None = None,
    enable_research_agent_http: bool = False,
    research_agent_http: ResearchAgentHTTPConfiguration | None = None,
) -> FastAPI:
    if enable_research_agent_http != (research_agent_http is not None):
        raise ValueError(
            "Research Agent HTTP must be explicitly enabled with a token verifier configuration"
        )
    selected_event_sink = emit_operational_event if event_sink is None else event_sink
    selected_request_id_factory = (
        _new_http_request_id if http_request_id_factory is None else http_request_id_factory
    )
    selected_monotonic_ns = perf_counter_ns if monotonic_ns is None else monotonic_ns

    research_agent_transport = None
    delegated_tokens = (
        ResearcherBoundTokenVerifier(research_agent_http.token_verifier)
        if research_agent_http
        else None
    )

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        selected_settings = settings or CoreSettings.from_environment()
        http_settings: CoreHttpSettings | None = None
        selected_verifier = auth_verifier
        selected_operator_authorizer = operator_authorizer
        selected_public_origin = public_origin
        owned_verifier: CoreAuthVerifier | None = None
        if selected_verifier is None or selected_public_origin is None:
            http_settings = CoreHttpSettings.from_environment()
        if selected_verifier is None:
            assert http_settings is not None
            owned_verifier = CoreAuthVerifier(http_settings.auth_internal_origin)
            selected_verifier = owned_verifier
        if selected_operator_authorizer is None and isinstance(
            selected_verifier,
            CoreAuthVerifier,
        ):
            selected_operator_authorizer = selected_verifier
        if selected_public_origin is None:
            assert http_settings is not None
            selected_public_origin = http_settings.public_origin
        app.state.auth_verifier = selected_verifier
        app.state.operator_authorizer = selected_operator_authorizer
        app.state.public_origin = selected_public_origin
        try:
            with open_core_runtime(
                selected_settings,
                auth_readiness_origin=(
                    None if http_settings is None else http_settings.auth_internal_origin
                ),
            ) as runtime:
                app.state.core_runtime = runtime
                if research_agent_transport is None:
                    yield
                else:
                    app.state.research_agent_modules = ResearchAgentModules(
                        catalog=runtime.catalog,
                        plans=runtime.plans,
                        experiments=runtime.experiments,
                        results=runtime.results,
                        pagination=runtime.pagination,
                        data_overview=runtime.data_overview,
                        research_folders=runtime.research_folders,
                        alpha_language=alpha_language,
                        research_authoring=runtime.research_authoring,
                        research_runs=runtime.research_runs,
                        research_batches=runtime.batches,
                        forward_tests=runtime.forward_tests,
                        daily_tracks=runtime.daily_tracks,
                    )
                    async with research_agent_transport.session_manager.run():
                        yield
        finally:
            if owned_verifier is not None:
                await owned_verifier.aclose()

    app = FastAPI(title="ThesisTrace Core", lifespan=lifespan)
    app.add_middleware(
        BoundedRequestBody, max_bytes=CORE_HTTP_MAX_BODY_BYTES, timeout_seconds=60,
        accepts=lambda scope: scope["type"] == "http" and scope.get("path", "").startswith("/api/"),
        error_response=lambda code, message: JSONResponse({"detail": message}, status_code=code),
    )
    if auth_verifier is not None:
        app.state.auth_verifier = auth_verifier
    if operator_authorizer is not None:
        app.state.operator_authorizer = operator_authorizer
    if public_origin is not None:
        app.state.public_origin = public_origin

    @app.middleware("http")
    async def authenticate_api_request(request: Request, call_next):  # type: ignore[no-untyped-def]
        if not request.url.path.startswith("/api/"):
            return await call_next(request)
        expected_origin = getattr(request.app.state, "public_origin", None)
        if not isinstance(expected_origin, str):
            return JSONResponse(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                content={"detail": "Authentication unavailable"},
            )
        # Only the shared research operations accept a scoped agent credential.
        scheme, _, bearer = request.headers.get("authorization", "").partition(" ")
        if scheme.lower() == "bearer":
            try:
                delegated = (
                    await delegated_tokens.verify_token(bearer)
                    if delegated_tokens and bearer
                    else None
                )
            except StarletteHTTPException:
                return _auth_unavailable_response()
            if delegated is None:
                return JSONResponse({"detail": "Authentication required"}, status_code=401)
            tool = shared_rest_tool(request.method, request.url.path)
            if tool is None or tool not in research_agent_http.deployment_tool_allowlist:
                denied = ErrorResponse.from_code(
                    "FORBIDDEN", "Operation unavailable to this credential"
                )
                return JSONResponse(denied.model_dump(mode="json"), status_code=403)
            request.state.delegated_actor = delegated_actor(
                delegated, research_agent_http.supported_scopes
            )
        elif request.url.path.startswith("/api/operator/"):
            authorizer = _operator_authorizer(request)
            if authorizer is None:
                return _auth_unavailable_response()
            try:
                await authorizer.authorize_operator(request.headers.get("cookie"))
            except OperatorAccessNotFound:
                return Response(status_code=status.HTTP_404_NOT_FOUND)
            except AuthSessionUnavailable:
                return _auth_unavailable_response()
        else:
            verifier = getattr(request.app.state, "auth_verifier", None)
            if verifier is None:
                return JSONResponse(
                    status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                    content={"detail": "Authentication unavailable"},
                )
            try:
                researcher = await verifier.verify(request.headers.get("cookie"))
            except InvalidLoginSession:
                return JSONResponse(
                    status_code=status.HTTP_401_UNAUTHORIZED,
                    content={"detail": "Authentication required"},
                )
            except AuthSessionUnavailable:
                return JSONResponse(
                    status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                    content={"detail": "Authentication unavailable"},
                )
            request.state.researcher = researcher
        if request.method in {"POST", "PATCH", "DELETE"}:
            if scheme.lower() != "bearer" and request.headers.get("origin") != expected_origin:
                return JSONResponse(
                    status_code=status.HTTP_403_FORBIDDEN,
                    content={"detail": "Origin not allowed"},
                )
            if _request_has_body(request) and not _request_is_json(request):
                return JSONResponse(
                    status_code=status.HTTP_415_UNSUPPORTED_MEDIA_TYPE,
                    content={"detail": "JSON request required"},
                )
        return await call_next(request)

    if research_agent_http is not None:

        def research_agent_modules() -> ResearchAgentModules:
            return app.state.research_agent_modules

        research_agent_transport = create_research_agent_http_transport(
            research_agent_http,
            modules=research_agent_modules,
            event_sink=selected_event_sink,
            monotonic_ns=selected_monotonic_ns,
        )
        app.router.routes.extend(research_agent_transport.metadata_routes)
        app.router.routes.append(
            Route(
                "/mcp",
                endpoint=research_agent_transport.app,
                name="research_agent_mcp",
                include_in_schema=False,
            )
        )

    @app.middleware("http")
    async def observe_http_request(request: Request, call_next):  # type: ignore[no-untyped-def]
        if request.url.path in _HEALTH_PATHS:
            return await call_next(request)

        http_request_id = _trusted_http_request_id(
            request.headers.get("x-request-id"),
            selected_request_id_factory,
        )
        started = selected_monotonic_ns()
        try:
            response = await call_next(request)
        except Exception as error:
            route = _normalized_route(request)
            selected_event_sink(
                OperationalEvent(
                    level="ERROR",
                    component="core_api",
                    event="http_request_failed",
                    context={
                        "http_request_id": http_request_id,
                        "method": request.method,
                        "route": route,
                        "status_code": status.HTTP_500_INTERNAL_SERVER_ERROR,
                        **sanitized_exception_context(error),
                    },
                )
            )
            response = PlainTextResponse(
                "Internal Server Error",
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            )

        response.headers["X-Request-ID"] = http_request_id
        selected_event_sink(
            OperationalEvent(
                level="INFO",
                component="core_api",
                event="http_request_completed",
                context={
                    "http_request_id": http_request_id,
                    "method": request.method,
                    "route": _normalized_route(request),
                    "status_code": response.status_code,
                    "duration_ms": (selected_monotonic_ns() - started) // 1_000_000,
                },
            )
        )
        return response

    @app.exception_handler(ResearchOperationError)
    async def research_refusal(_request: Request, error: ResearchOperationError):
        status_codes = {
            "INVALID_INPUT": 422, "INVALID_PLAN": 422, "REF_KIND_MISMATCH": 422,
            "FORBIDDEN": 403, "NOT_FOUND": 404, "DATA_REF_UNAVAILABLE": 409,
            "IDEMPOTENCY_CONFLICT": 409, "COMPILE_HASH_MISMATCH": 409, "STATE_CONFLICT": 409,
            "SELECTION_REQUIRED": 409, "CURSOR_EXPIRED": 410, "ROW_TOO_LARGE": 413,
            "QUOTA_EXCEEDED": 429, "TEMPORARILY_UNAVAILABLE": 503,
        }
        return JSONResponse(status_code=status_codes[error.response.error.code],
                            content=error.response.model_dump(mode="json"))

    @app.exception_handler(RequestValidationError)
    async def admission_validation_error(
        request: Request,
        error: RequestValidationError,
    ):
        research_tools = {
            "/api/catalog/entries": "lookup_catalog",
            "/api/research-plans/validate": "validate_plan",
            "/api/experiments": "list_experiments" if request.method == "GET" else "run_experiment",
        }
        tool = research_tools.get(request.url.path)
        if request.url.path.startswith("/api/forward-tests"):
            tool = (
                "get_forward_test"
                if request.url.path != "/api/forward-tests"
                else "list_forward_tests"
                if request.method == "GET"
                else "start_forward_test"
            )
        if request.url.path.startswith("/api/research-folders"):
            tool = "list_research_folders"
        if request.url.path == "/api/research-batches":
            tool = "submit_research_batch" if request.method == "POST" else "list_research_batches"
        if request.url.path.startswith("/api/research-batches/"):
            tool = "cancel_research_batch" if request.method == "POST" else "get_research_batch"
        if request.url.path.startswith("/api/experiments/"):
            tool = "cancel_experiment" if request.method == "POST" else "get_experiment"
        if request.url.path.startswith("/api/evidence/"):
            tool = "read_evidence"
        if request.url.path.startswith("/api/results/"):
            tool = "read_result"
        if tool == "submit_research_batch":
            response = invalid_batch_input(error.body, error.errors()[0]["loc"][1:])
            return JSONResponse(status_code=422, content=response.model_dump(mode="json"))
        if tool:
            known = input_field_names(tool) | {"ref"}
            parts = error.errors()[0]["loc"][1:]
            path = json_pointer([p if isinstance(p, int) or p in known else "*" for p in parts])
            return JSONResponse(status_code=422, content=ErrorResponse.from_code(
                "INVALID_INPUT", "Research request is invalid", path=path,
            ).model_dump(mode="json"))
        if request.url.path in {
            "/api/operator/data/refreshes/dataset",
            "/api/operator/data/refreshes/financial",
        }:
            return JSONResponse(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                content={"code": "OPERATOR_REQUEST_INVALID"},
            )
        return await request_validation_exception_handler(request, error)

    @app.exception_handler(DatasetOverviewTemporarilyUnavailable)
    @app.exception_handler(ResearchFolderTemporarilyUnavailable)
    async def discovery_temporarily_unavailable(
        _request: Request,
        _error: RuntimeError,
    ) -> JSONResponse:
        return JSONResponse(
            status_code=503,
            content={"detail": "Research discovery is unavailable"},
        )

    @app.get("/api/catalog/entries", response_model=CatalogPage,
             responses={code: {"model": ErrorResponse} for code in (403, 404, 409, 410, 422, 503)})
    def lookup_catalog(
        request: Request, query: Annotated[CatalogQuery, Query()], actor: SessionActor
    ):
        actor.require(ResearchScope.RESEARCH_READ)
        return _runtime(request).catalog.lookup(actor.researcher_id, query)

    @app.post("/api/research-plans/validate", response_model=PlanValidation,
              responses={code: {"model": ErrorResponse} for code in (403, 404, 409, 422, 503)})
    def validate_plan(request: Request, command: PlanRequest, actor: SessionActor):
        actor.require(ResearchScope.RESEARCH_READ)
        return _runtime(request).plans.compile(actor, command).preview

    @app.post("/api/experiments", response_model=ExperimentReceipt, status_code=202,
              responses={code: {"model": ErrorResponse} for code in (403, 404, 409, 422, 429, 503)})
    def run_experiment(request: Request, command: ExperimentCommand, actor: SessionActor):
        return _runtime(request).experiments.submit(actor, command)

    @app.get("/api/experiments", response_model=ExperimentPage,
             responses={code: {"model": ErrorResponse} for code in (403, 410, 413, 422, 503)})
    def list_experiments(request: Request, actor: SessionActor, filters: str | None = None,
                         metric: str | None = None, order_by: str | None = None,
                         select: Annotated[list[str] | None, Query()] = None,
                         limit: int = 20, cursor: str | None = None):
        args = list_query_arguments(request, select, limit, cursor,
                                    filters=filters, metric=metric, order_by=order_by)
        try:
            query = ExperimentListQuery.model_validate(args)
        except ValidationError as error:
            path = json_pointer(error.errors()[0]["loc"])
            raise ResearchOperationError(
                "INVALID_INPUT", "Invalid experiment query", path=path
            ) from error
        return _runtime(request).experiments.list(actor, query)

    def list_query_arguments(request, select, limit, cursor, **objects):
        if set(request.query_params) - {"select", "limit", "cursor", *objects}:
            raise ResearchOperationError("INVALID_INPUT", "Unknown list query parameter")
        args = {"limit": limit}
        if cursor is not None:
            args["cursor"] = cursor
        if select is not None:
            args["select"] = select
        for name, raw in objects.items():
            if raw is not None:
                try:
                    args[name] = json.loads(raw)
                except ValueError as error:
                    raise ResearchOperationError(
                        "INVALID_INPUT", "Expected JSON", path="/" + name
                    ) from error
        return args

    @app.post(
        "/api/forward-tests",
        status_code=201,
        response_model=ForwardReceipt,
        responses={code: {"model": ErrorResponse} for code in (403, 404, 409, 422, 429, 503)},
    )
    def start_forward_test(request: Request, command: StartForward, actor: SessionActor):
        return _runtime(request).forward_tests.start(actor, command)

    @app.get(
        "/api/forward-tests",
        response_model=ForwardPage,
        responses={code: {"model": ErrorResponse} for code in (403, 410, 413, 422, 503)},
    )
    def list_forward_tests(
        request: Request,
        actor: SessionActor,
        filters: str | None = None,
        select: Annotated[list[str] | None, Query()] = None,
        limit: int = 20,
        cursor: str | None = None,
    ):
        args = list_query_arguments(request, select, limit, cursor, filters=filters)
        try:
            query = ForwardList.model_validate(args)
        except ValidationError as error:
            raise ResearchOperationError(
                "INVALID_INPUT",
                "Invalid tracking list query",
                path=json_pointer(error.errors()[0]["loc"]),
            ) from error
        return _runtime(request).forward_tests.list(actor, query)

    @app.post(
        "/api/forward-tests/{id}/refresh",
        response_model=RefreshReceipt,
        responses={code: {"model": ErrorResponse} for code in (403, 404, 409, 422, 429, 503)},
    )
    def refresh_forward_test(request: Request, id: ResourceId, command: dict, actor: SessionActor):
        try:
            if "id" in command:
                raise ResearchOperationError(
                    "INVALID_INPUT", "Track ID belongs in the path", path="/id"
                )
            args = RefreshForward.model_validate({**command, "id": id})
        except ValidationError as error:
            raise ResearchOperationError(
                "INVALID_INPUT",
                "Invalid tracking refresh",
                path=json_pointer(error.errors()[0]["loc"]),
            ) from error
        return _runtime(request).forward_tests.refresh(actor, args)

    @app.post("/api/forward-tests/{id}/stop", response_model=StopReceipt)
    def stop_forward_test(
        request: Request, id: ResourceId, command: OwnerCommand, actor: SessionActor
    ):
        return _runtime(request).forward_tests.stop(
            actor, StopForward(id=id, request_id=command.request_id)
        )

    @app.delete("/api/forward-tests/{id}", status_code=204)
    def delete_forward_test(
        request: Request,
        id: ResourceId,
        actor: SessionActor,
        key: Annotated[ResourceId, Header(alias="Idempotency-Key")],
    ) -> None:
        _runtime(request).forward_tests.delete(actor, id, OwnerCommand(request_id=key))

    @app.get(
        "/api/forward-tests/{id}",
        response_model=ForwardDetail | PublicationPage,
        responses={code: {"model": ErrorResponse} for code in (403, 404, 410, 413, 422, 503)},
    )
    def get_forward_test(
        request: Request,
        id: ResourceId,
        actor: SessionActor,
        view: str = "detail",
        include_plan: bool = False,
        limit: int = 20,
        cursor: str | None = None,
    ):
        values = {"view": view, "include_plan": include_plan, "limit": limit, "cursor": cursor}
        try:
            query = GetForward.model_validate(
                {"id": id, **{k: values.get(k) for k in request.query_params}}
            )
        except ValidationError as error:
            raise ResearchOperationError(
                "INVALID_INPUT",
                "Invalid tracking view",
                path=json_pointer(error.errors()[0]["loc"]),
            ) from error
        return _runtime(request).forward_tests.get(actor, query)

    @app.get("/api/experiments/{id}", response_model=ExperimentDetail,
             responses={code: {"model": ErrorResponse} for code in (403, 404, 422, 503)})
    def get_experiment(request: Request, id: ResourceId, actor: SessionActor,
                       include_plan: bool = False):
        if set(request.query_params) - {"include_plan"}:
            raise ResearchOperationError("INVALID_INPUT", "Unknown experiment query parameter")
        query = ExperimentQuery(id=id, include_plan=include_plan)
        return _runtime(request).experiments.get(actor, query)

    @app.get("/api/results/{ref}", response_model=ResultRead,
             responses={code: {"model": ErrorResponse} for code in (403, 404, 422, 503)})
    def result_manifest(request: Request, ref: ResourceId, actor: SessionActor):
        if request.query_params:
            raise ResearchOperationError("INVALID_INPUT", "Select a result table to query rows")
        return _runtime(request).results.read(actor, ResultQuery(result_ref=ref))

    @app.get("/api/results/{ref}/tables/{table}", response_model=ResultRead,
             responses={code: {"model": ErrorResponse} for code in (403, 404, 413, 422, 503)})
    def result_table(request: Request, ref: ResourceId, table: str, actor: SessionActor,
                     select: Annotated[list[str] | None, Query()] = None,
                     where: Annotated[str | None, Query(description="JSON filter")] = None,
                     limit: int = 20, cursor: str | None = None):
        return read_rows(request, actor, ResultQuery, {"result_ref": ref, "table": table},
                         select, where, limit, cursor)

    @app.get("/api/evidence/{ref}", response_model=ResultRead,
             responses={code: {"model": ErrorResponse} for code in (403, 404, 413, 422, 503)})
    def evidence_table(request: Request, ref: ResourceId, actor: SessionActor,
                       select: Annotated[list[str] | None, Query()] = None,
                       where: str | None = None, limit: int = 20, cursor: str | None = None):
        return read_rows(request, actor, EvidenceQuery, {"evidence_ref": ref},
                         select, where, limit, cursor)

    def read_rows(request, actor, model, identity, select, where, limit, cursor):
        if set(request.query_params) - {"select", "where", "limit", "cursor"}:
            raise ResearchOperationError("INVALID_INPUT", "Unknown result query parameter")
        try:
            filters = json.loads(where) if where is not None else None
            if where is not None and not isinstance(filters, dict):
                raise ValueError("Expected a JSON object")
        except ValueError as error:
            raise ResearchOperationError(
                "INVALID_INPUT", "Invalid result filter", path="/where"
            ) from error
        try:
            query = model.model_validate({
                **identity, "limit": limit,
                **{k: v for k, v in (("select", select), ("where", filters), ("cursor", cursor))
                   if v is not None},
            })
        except ValidationError as error:
            raise ResearchOperationError("INVALID_INPUT", "Invalid result table query") from error
        return _runtime(request).results.read(actor, query)

    install_alpha_http(app)

    @app.get("/api/research/authoring-reference", response_model=AuthoringReference)
    def get_authoring_reference(
        request: Request, query: Annotated[AuthoringReferenceQuery, Query()],
    ) -> AuthoringReference:
        return _runtime(request).research_authoring.reference(query.topic, query.symbol)

    @app.get("/health/live", include_in_schema=False)
    def liveness() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/health/ready", include_in_schema=False)
    def readiness(request: Request) -> JSONResponse:
        snapshot = _runtime(request).readiness.snapshot()
        return JSONResponse(
            status_code=(
                status.HTTP_200_OK
                if snapshot["status"] == "ready"
                else status.HTTP_503_SERVICE_UNAVAILABLE
            ),
            content=snapshot,
        )

    @app.post(
        INTERNAL_STRATEGY_METRIC_PATH,
        response_model=InternalAnnualizedExcessResponse,
        include_in_schema=False,
    )
    def calculate_annualized_excess(
        request: Request,
        facts: InternalAnnualizedExcessRequest,
    ) -> InternalAnnualizedExcessResponse:
        try:
            metric = _runtime(request).annualized_excess_calculator.annualized_excess_return(
                StrategyComparisonFacts(
                    entry_session=facts.entry_session,
                    terminal_session=facts.terminal_session,
                    session_interval_count=facts.session_interval_count,
                    initial_cash_cny=facts.initial_cash_cny,
                    terminal_net_nav=facts.terminal_net_nav,
                )
            )
        except StrategyComparisonError as error:
            raise HTTPException(status_code=422, detail=str(error)) from error
        return InternalAnnualizedExcessResponse(
            annualized_excess_return=metric,
        )

    @app.get("/api/data", response_model=DataView)
    def data_overview(request: Request) -> DataView:
        overview = _data_overview(request).overview()
        return DataView(
            **overview.model_dump(),
            catalog=alpha_language.catalog(
                available_field_ids=frozenset(overview.available_field_ids),
                generation_manifest_sha256=overview.generation_manifest_sha256,
            ),
        )

    @app.get(
        "/api/operator/data/status",
        response_model=DatasetOperationalStatus,
    )
    def operator_data_status(
        request: Request,
        cursor: str | None = None,
    ) -> DatasetOperationalStatus | Response:
        try:
            return _data_operational_status(request).status(cursor=cursor)
        except DataRefreshInvalidCursor:
            return JSONResponse(
                status_code=status.HTTP_400_BAD_REQUEST,
                content={"code": "DATA_REFRESH_CURSOR_INVALID"},
            )

    @app.post(
        "/api/operator/data/refreshes/cancel",
        response_model=DataRefreshActionReceipt,
    )
    async def cancel_data_refresh(
        request: Request,
        command: DataRefreshCancelCommand,
    ) -> DataRefreshActionReceipt | Response:
        try:
            source_key, _ = validate_refresh_action_request(
                source_idempotency_key=command.source_idempotency_key,
                kind=command.kind,
                target=command.target,
            )
        except DataRefreshError:
            return JSONResponse(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                content={"code": "OPERATOR_REQUEST_INVALID"},
            )
        authorizer = _operator_authorizer(request)
        if authorizer is None:
            return _auth_unavailable_response()
        try:
            await authorizer.consume_data_refresh_cancel_proof(
                request.headers.get("cookie"),
                idempotency_key=source_key,
                kind=command.kind,
                proof=command.proof,
                target=command.target,
            )
        except OperatorAccessNotFound:
            return Response(status_code=status.HTTP_404_NOT_FOUND)
        except InvalidOperatorProof:
            return JSONResponse(
                status_code=status.HTTP_400_BAD_REQUEST,
                content={"code": "OPERATOR_PROOF_INVALID"},
            )
        except AuthSessionUnavailable:
            return _auth_unavailable_response()
        try:
            outcome = await run_in_threadpool(
                _runtime(request).data_refreshes.cancel,
                idempotency_key=source_key,
                kind=command.kind,
                target=command.target,
            )
        except DataRefreshError as error:
            return _data_refresh_action_error(error)
        return _data_refresh_action_receipt(outcome)

    @app.post(
        "/api/operator/data/refreshes/retry",
        response_model=DataRefreshActionReceipt,
        status_code=status.HTTP_202_ACCEPTED,
    )
    async def retry_data_refresh(
        request: Request,
        command: DataRefreshRetryCommand,
    ) -> DataRefreshActionReceipt | Response:
        try:
            source_key, new_key = validate_refresh_action_request(
                source_idempotency_key=command.source_idempotency_key,
                kind=command.kind,
                target=command.target,
                new_idempotency_key=command.new_idempotency_key,
            )
        except DataRefreshError:
            return JSONResponse(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                content={"code": "OPERATOR_REQUEST_INVALID"},
            )
        assert new_key is not None
        authorizer = _operator_authorizer(request)
        if authorizer is None:
            return _auth_unavailable_response()
        try:
            await authorizer.consume_data_refresh_retry_proof(
                request.headers.get("cookie"),
                idempotency_key=source_key,
                kind=command.kind,
                new_idempotency_key=new_key,
                proof=command.proof,
                target=command.target,
            )
        except OperatorAccessNotFound:
            return Response(status_code=status.HTTP_404_NOT_FOUND)
        except InvalidOperatorProof:
            return JSONResponse(
                status_code=status.HTTP_400_BAD_REQUEST,
                content={"code": "OPERATOR_PROOF_INVALID"},
            )
        except AuthSessionUnavailable:
            return _auth_unavailable_response()
        try:
            outcome = await run_in_threadpool(
                _runtime(request).data_refreshes.retry,
                source_idempotency_key=source_key,
                idempotency_key=new_key,
                kind=command.kind,
                target=command.target,
            )
        except DataRefreshError as error:
            return _data_refresh_action_error(error)
        return _data_refresh_action_receipt(outcome)

    @app.post(
        "/api/operator/data/refreshes/dataset",
        response_model=DatasetRefreshOperation,
        status_code=status.HTTP_202_ACCEPTED,
    )
    async def submit_dataset_refresh(
        request: Request,
        command: DatasetRefreshSubmission,
    ) -> DatasetRefreshOperation | Response:
        try:
            idempotency_key, as_of = validate_market_refresh_request(
                idempotency_key=command.idempotency_key,
                as_of=command.as_of,
            )
        except DataRefreshError:
            return JSONResponse(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                content={"code": "OPERATOR_REQUEST_INVALID"},
            )
        authorizer = _operator_authorizer(request)
        if authorizer is None:
            return _auth_unavailable_response()
        try:
            await authorizer.consume_dataset_refresh_proof(
                request.headers.get("cookie"),
                as_of=command.as_of,
                idempotency_key=idempotency_key,
                proof=command.proof,
            )
        except OperatorAccessNotFound:
            return Response(status_code=status.HTTP_404_NOT_FOUND)
        except InvalidOperatorProof:
            return JSONResponse(
                status_code=status.HTTP_400_BAD_REQUEST,
                content={"code": "OPERATOR_PROOF_INVALID"},
            )
        except AuthSessionUnavailable:
            return _auth_unavailable_response()
        try:
            outcome = await run_in_threadpool(
                _runtime(request).data_refreshes.submit_dataset,
                idempotency_key=idempotency_key,
                as_of=as_of,
            )
        except DataRefreshError as error:
            if error.code == "IDEMPOTENCY_KEY_CONFLICT":
                return JSONResponse(
                    status_code=status.HTTP_409_CONFLICT,
                    content={"code": error.code},
                )
            if error.code == "DATA_NOT_READY":
                return JSONResponse(
                    status_code=status.HTTP_409_CONFLICT,
                    content={"code": error.code},
                )
            return JSONResponse(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                content={"code": "OPERATOR_REQUEST_INVALID"},
            )
        return _dataset_refresh_operation(outcome)

    @app.get(
        "/api/operator/data/refreshes/dataset",
        response_model=DatasetRefreshOperation,
    )
    def inspect_dataset_refresh(
        request: Request,
        idempotency_key: str = Query(min_length=1, max_length=512),
        as_of: str = Query(min_length=1, max_length=128),
    ) -> DatasetRefreshOperation | Response:
        try:
            normalized_key, normalized_as_of = validate_market_refresh_request(
                idempotency_key=idempotency_key,
                as_of=as_of,
            )
            outcome = _runtime(request).data_refreshes.inspect(normalized_key)
        except DataRefreshError as error:
            if error.code == "REFRESH_NOT_FOUND":
                return Response(status_code=status.HTTP_404_NOT_FOUND)
            return JSONResponse(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                content={"code": "OPERATOR_REQUEST_INVALID"},
            )
        if outcome.kind != "dataset" or outcome.as_of != normalized_as_of.isoformat():
            return JSONResponse(
                status_code=status.HTTP_409_CONFLICT,
                content={"code": "IDEMPOTENCY_KEY_CONFLICT"},
            )
        return _dataset_refresh_operation(outcome)

    @app.get(
        "/api/operator/data/refreshes/financial",
        response_model=FinancialRefreshOperation,
    )
    def inspect_financial_refresh(
        request: Request,
        idempotency_key: str = Query(min_length=1, max_length=512),
        observation_through_session: str = Query(min_length=10, max_length=10),
    ) -> FinancialRefreshOperation | Response:
        try:
            normalized_key, target = validate_financial_refresh_request(
                idempotency_key=idempotency_key,
                observation_through_session=observation_through_session,
            )
            outcome, progress = _runtime(request).data_refreshes.inspect_financial(normalized_key)
        except DataRefreshError as error:
            if error.code == "REFRESH_NOT_FOUND":
                return Response(status_code=status.HTTP_404_NOT_FOUND)
            return JSONResponse(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                content={"code": "OPERATOR_REQUEST_INVALID"},
            )
        if outcome.kind != "financial" or outcome.observation_through_session != target:
            return JSONResponse(
                status_code=status.HTTP_409_CONFLICT,
                content={"code": "IDEMPOTENCY_KEY_CONFLICT"},
            )
        return _financial_refresh_operation(outcome).model_copy(
            update={
                "progress": progress,
            }
        )

    @app.get(
        "/api/operator/data/refreshes/industry",
        response_model=IndustryRefreshOperation,
    )
    def inspect_industry_refresh(
        request: Request,
        idempotency_key: str = Query(min_length=1, max_length=512),
        observation_through_session: str = Query(min_length=10, max_length=10),
    ) -> IndustryRefreshOperation | Response:
        try:
            normalized_key, target = validate_industry_refresh_request(
                idempotency_key=idempotency_key,
                observation_through_session=observation_through_session,
            )
            outcome = _runtime(request).data_refreshes.inspect(normalized_key)
        except DataRefreshError as error:
            if error.code == "REFRESH_NOT_FOUND":
                return Response(status_code=status.HTTP_404_NOT_FOUND)
            return JSONResponse(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                content={"code": "OPERATOR_REQUEST_INVALID"},
            )
        if outcome.kind != "industry" or outcome.observation_through_session != target:
            return JSONResponse(
                status_code=status.HTTP_409_CONFLICT,
                content={"code": "IDEMPOTENCY_KEY_CONFLICT"},
            )
        return _industry_refresh_operation(outcome)

    @app.post(
        "/api/researcher/bootstrap",
        response_model=ResearcherBootstrapResult,
    )
    def bootstrap_researcher(request: Request) -> ResearcherBootstrapResult:
        return _runtime(request).researchers.bootstrap(_researcher(request))

    @app.get("/api/research-folders", response_model=FolderPage)
    def list_research_folders(
        request: Request,
        actor: SessionActor,
        limit: int = Query(20, ge=1, le=100),
        cursor: str | None = Query(None, min_length=1, max_length=4096),
    ):
        if set(request.query_params) - {"limit", "cursor"}:
            raise ResearchOperationError("INVALID_INPUT", "Unknown folder list parameter")
        return _runtime(request).research_folders.list(actor, PageQuery(limit=limit, cursor=cursor))

    @app.post("/api/research-folders", status_code=201, response_model=FolderReceipt)
    def create_folder(request: Request, command: FolderCommand, actor: SessionActor):
        return _runtime(request).research_folders.create(actor, command)

    @app.patch("/api/research-folders/{id}", response_model=FolderReceipt)
    def rename_folder(
        request: Request, id: ResourceId, command: FolderCommand, actor: SessionActor
    ):
        return _runtime(request).research_folders.rename(actor, id, command)

    @app.delete("/api/research-folders/{id}", status_code=204)
    def delete_folder(
        request: Request,
        id: ResourceId,
        actor: SessionActor,
        key: Annotated[ResourceId, Header(alias="Idempotency-Key")],
    ) -> None:
        _runtime(request).research_folders.delete(actor, id, OwnerCommand(request_id=key))

    @app.patch("/api/experiments/{id}", response_model=OrganizationReceipt)
    def organize_experiment(
        request: Request, id: ResourceId, command: OrganizeCommand, actor: SessionActor
    ):
        return _runtime(request).experiments.organize(actor, id, command)

    @app.delete("/api/experiments/{id}", status_code=204)
    def delete_experiment(
        request: Request,
        id: ResourceId,
        actor: SessionActor,
        key: Annotated[ResourceId, Header(alias="Idempotency-Key")],
    ) -> None:
        _runtime(request).experiments.delete(actor, id, OwnerCommand(request_id=key))

    @app.post(
        "/api/research-batches",
        status_code=202,
        response_model=BatchReceipt,
        responses={code: {"model": ErrorResponse} for code in (403, 404, 409, 422, 429, 503)},
    )
    def submit_batch(request: Request, command: BatchCommand, actor: SessionActor):
        return _runtime(request).batches.submit(actor, command)

    @app.get(
        "/api/research-batches",
        response_model=ExperimentPage,
        responses={code: {"model": ErrorResponse} for code in (403, 410, 413, 422, 503)},
    )
    def list_batches(
        request: Request,
        actor: SessionActor,
        filters: str | None = None,
        limit: int = 20,
        cursor: str | None = None,
    ):
        args = list_query_arguments(request, None, limit, cursor, filters=filters)
        if "select" in request.query_params:
            raise ResearchOperationError("INVALID_INPUT","Unknown batch list parameter")
        try:
            query = BatchListQuery.model_validate(args)
        except ValidationError as error:
            raise ResearchOperationError("INVALID_INPUT", "Invalid batch filter") from error
        return _runtime(request).batches.list(actor,query)

    @app.get(
        "/api/research-batches/{id}",
        response_model=BatchDetail,
        responses={code: {"model": ErrorResponse} for code in (403, 404, 422, 503)},
    )
    def batch_detail(request: Request, id: ResourceId, actor: SessionActor):
        if request.query_params:
            raise ResearchOperationError("INVALID_INPUT", "Unknown batch detail parameter")
        return _runtime(request).batches.get(actor,id)

    @app.post(
        "/api/research-batches/{id}/cancel",
        response_model=BatchCancelReceipt,
        responses={code: {"model": ErrorResponse} for code in (403, 404, 409, 422, 503)},
    )
    def cancel_batch(
        request: Request, id: ResourceId, command: ResearchRunCancelCommand, actor: SessionActor
    ):
        return _runtime(request).batches.cancel(
            actor, BatchCancel(id=id, request_id=command.request_id)
        )

    @app.post("/api/research/diagnostics", response_model=ResearchSpecDiagnostics)
    def diagnose_research_spec(request: Request, spec: ResearchSpec) -> ResearchSpecDiagnostics:
        _researcher_id(request)
        try:
            return _runtime(request).research_runs.diagnose_research_spec(spec)
        except ResearchRunTemporarilyUnavailable as error:
            raise HTTPException(
                status_code=503,
                detail="Research specification diagnosis temporarily unavailable",
                headers={"Retry-After": "1"},
            ) from error

    @app.post(
        "/api/research-runs",
        response_model=ResearchRunSummary,
        status_code=status.HTTP_202_ACCEPTED,
    )
    def admit_research_run(
        request: Request,
        command: ResearchRunSubmissionCommand,
    ) -> ResearchRunSummary | JSONResponse:
        try:
            return _runtime(request).research_runs.admit(_researcher_id(request), command)
        except ResearchRunAdmissionConflict as error:
            raise HTTPException(status_code=409, detail=str(error)) from error
        except ResearchRunAdmissionRejected as error:
            rejection = ResearchRunAdmissionRejection(issues=error.issues)
            return JSONResponse(
                status_code=422,
                content=rejection.model_dump(mode="json"),
            )
        except ResearchRunTemporarilyUnavailable as error:
            raise HTTPException(
                status_code=503,
                detail="ResearchRun admission temporarily unavailable",
                headers={"Retry-After": "1"},
            ) from error

    @app.get("/api/research-runs", response_model=ResearchRunPage)
    def list_research_runs(
        request: Request,
        folder_id: str | None = None,
        research_kind: ResearchKind | None = None,
        page: int = Query(default=1, ge=1),
        page_size: int = Query(default=20, ge=1, le=50),
        sort_by: ResearchRunSortKey = "created_at",
        sort_direction: ResearchRunSortDirection = "descending",
        metric_filters: str | None = Query(default=None, max_length=4096),
        search: str | None = Query(default=None, max_length=1024),
    ) -> ResearchRunPage:
        try:
            filters = (
                TypeAdapter(ResearchRunMetricFilters).validate_json(metric_filters)
                if metric_filters is not None
                else []
            )
        except ValidationError as error:
            raise HTTPException(
                status_code=422, detail="Invalid Research metric filters"
            ) from error
        try:
            return _runtime(request).research_runs.list_page(
                _researcher_id(request),
                folder_id=folder_id,
                research_kind=research_kind,
                page=page,
                page_size=page_size,
                sort_by=sort_by,
                sort_direction=sort_direction,
                metric_filters=filters,
                search=search,
            )
        except ResearchRunTemporarilyUnavailable as error:
            raise HTTPException(
                status_code=503,
                detail="ResearchRun history temporarily unavailable",
            ) from error

    @app.get(
        "/api/research-runs/{run_id}",
        response_model=ResearchRunDetail,
    )
    def get_research_run(request: Request, run_id: str) -> ResearchRunDetail:
        try:
            run = _runtime(request).research_runs.get_detail(_researcher_id(request), run_id)
        except ResearchRunResultUnavailable as error:
            raise HTTPException(
                status_code=503,
                detail="ResearchRun Result unavailable",
            ) from error
        if run is None:
            raise HTTPException(status_code=404, detail="ResearchRun not found")
        return run

    @app.get(
        "/api/research-runs/{run_id}/factor-periods",
        response_model=FactorPeriodsResultSection,
    )
    def get_run_factor_periods(
        request: Request,
        run_id: str,
        horizon: int = Query(...),
        granularity: str = Query(...),
        cursor: str | None = Query(default=None, min_length=1, max_length=1024),
        limit: int = Query(default=20, ge=1, le=50),
    ) -> FactorPeriodsResultSection:
        try:
            result = _runtime(request).research_runs.get_result_section(
                _researcher_id(request),
                FactorPeriodsResultSectionInput(
                    run_id=run_id,
                    section="factor_periods",
                    horizon=horizon,
                    granularity=granularity,
                    cursor=cursor,
                    limit=limit,
                ),
            )
        except ValidationError as error:
            raise HTTPException(status_code=422, detail="Invalid Factor query") from error
        except ResearchRunResultSectionIncompatible as error:
            raise HTTPException(
                status_code=400, detail="Factor section requires Factor Evaluation"
            ) from error
        except ResearchRunInvalidCursor as error:
            raise HTTPException(status_code=400, detail="Invalid result cursor") from error
        except ResearchRunResultUnavailable as error:
            raise HTTPException(
                status_code=409, detail="ResearchRun result is not available"
            ) from error
        except (ResearchRunResultReadFailed, ResearchRunTemporarilyUnavailable) as error:
            raise HTTPException(
                status_code=503, detail="ResearchRun result is unavailable"
            ) from error
        if result is None:
            raise HTTPException(status_code=404, detail="ResearchRun not found")
        return result

    @app.get(
        "/api/research-runs/{run_id}/factor-observations",
        response_model=FactorObservationsResultSection,
    )
    def get_run_factor_observations(
        request: Request,
        run_id: str,
        horizon: int = Query(...),
        start_session: str | None = Query(default=None),
        end_session: str | None = Query(default=None),
        cursor: str | None = Query(default=None, min_length=1, max_length=1024),
        limit: int = Query(default=20, ge=1, le=50),
    ) -> FactorObservationsResultSection:
        try:
            result = _runtime(request).research_runs.get_result_section(
                _researcher_id(request),
                FactorObservationsResultSectionInput(
                    run_id=run_id,
                    section="factor_observations",
                    horizon=horizon,
                    start_session=start_session,
                    end_session=end_session,
                    cursor=cursor,
                    limit=limit,
                ),
            )
        except ValidationError as error:
            raise HTTPException(status_code=422, detail="Invalid Factor query") from error
        except ResearchRunResultSectionIncompatible as error:
            raise HTTPException(
                status_code=400, detail="Factor section requires Factor Evaluation"
            ) from error
        except ResearchRunInvalidCursor as error:
            raise HTTPException(status_code=400, detail="Invalid result cursor") from error
        except ResearchRunResultUnavailable as error:
            raise HTTPException(
                status_code=409, detail="ResearchRun result is not available"
            ) from error
        except (ResearchRunResultReadFailed, ResearchRunTemporarilyUnavailable) as error:
            raise HTTPException(
                status_code=503, detail="ResearchRun result is unavailable"
            ) from error
        if result is None:
            raise HTTPException(status_code=404, detail="ResearchRun not found")
        return result

    @app.post(
        "/api/research-runs/{run_id}/events/query",
        response_model=StrategyEventPageResponse,
    )
    def query_run_events(request: Request, run_id: str, query: StrategyEventQueryInput):
        owned = TypeAdapter(ResearchRunResultSectionInput).validate_python(
            {
                **query.model_dump(),
                "run_id": run_id,
            }
        )
        try:
            result = _runtime(request).research_runs.get_result_section(
                _researcher_id(request),
                owned,
            )
        except ResearchRunResultSectionIncompatible as error:
            raise HTTPException(
                status_code=400,
                detail="Events require Strategy Backtest",
            ) from error
        except ResearchRunInvalidCursor as error:
            raise HTTPException(status_code=400, detail="Invalid result cursor") from error
        except ResearchRunResultUnavailable as error:
            raise HTTPException(status_code=409, detail="Result is not available") from error
        except (ResearchRunResultReadFailed, ResearchRunTemporarilyUnavailable) as error:
            raise HTTPException(status_code=503, detail="Result is unavailable") from error
        if result is None:
            raise HTTPException(status_code=404, detail="ResearchRun not found")
        return result

    @app.post(
        "/api/research-runs/{run_id}/holdings/query",
        response_model=HoldingPageResponse,
    )
    def query_run_holdings(request: Request, run_id: str, query: HoldingQueryInput):
        owned = TypeAdapter(ResearchRunResultSectionInput).validate_python(
            {
                **query.model_dump(),
                "run_id": run_id,
            }
        )
        try:
            result = _runtime(request).research_runs.get_result_section(
                _researcher_id(request),
                owned,
            )
        except ResearchRunResultSectionIncompatible as error:
            raise HTTPException(
                status_code=400,
                detail="Holdings require Strategy Backtest",
            ) from error
        except ResearchRunInvalidCursor as error:
            raise HTTPException(status_code=400, detail="Invalid result cursor") from error
        except ResearchRunResultUnavailable as error:
            raise HTTPException(status_code=409, detail="Result is not available") from error
        except (ResearchRunResultReadFailed, ResearchRunTemporarilyUnavailable) as error:
            raise HTTPException(status_code=503, detail="Result is unavailable") from error
        if result is None:
            raise HTTPException(status_code=404, detail="ResearchRun not found")
        return result

    @app.get(
        "/api/research-runs/{run_id}/common-input-observations",
        response_model=CommonInputObservationsResultSection,
    )
    def get_run_common_inputs(
        request: Request,
        run_id: str,
        cursor: str | None = Query(default=None, min_length=1, max_length=1024),
        limit: int = Query(default=20, ge=1, le=50),
    ) -> CommonInputObservationsResultSection:
        try:
            result = _runtime(request).research_runs.get_result_section(
                _researcher_id(request),
                CommonInputObservationsResultSectionInput(
                    run_id=run_id,
                    section="common_input_observations",
                    cursor=cursor,
                    limit=limit,
                ),
            )
        except ResearchRunInvalidCursor as error:
            raise HTTPException(status_code=400, detail="Invalid result cursor") from error
        except ResearchRunResultUnavailable as error:
            raise HTTPException(
                status_code=409, detail="ResearchRun result is not available"
            ) from error
        except (ResearchRunResultReadFailed, ResearchRunTemporarilyUnavailable) as error:
            raise HTTPException(
                status_code=503, detail="ResearchRun result is unavailable"
            ) from error
        if result is None:
            raise HTTPException(status_code=404, detail="ResearchRun not found")
        return result

    @app.post(
        "/api/experiments/{id}/cancel",
        response_model=CancelExperimentReceipt,
        responses={code: {"model": ErrorResponse} for code in (403, 404, 409, 422, 503)},
    )
    def cancel_experiment(
        request: Request,
        id: ResearchResourceId,
        command: ResearchRunCancelCommand,
        actor: SessionActor,
    ) -> CancelExperimentReceipt | JSONResponse:
        actor.require(ResearchScope.RESEARCH_CANCEL)
        try:
            outcome = _runtime(request).research_runs.cancel(actor.researcher_id, id, command)
        except ResearchRunCancelConflict as error:
            return JSONResponse(status_code=409, content=ErrorResponse.from_code(
                error.code, str(error)
            ).model_dump(mode="json"))
        except ResearchRunTemporarilyUnavailable:
            return JSONResponse(status_code=503, content=ErrorResponse.from_code(
                "TEMPORARILY_UNAVAILABLE", "Experiment cancellation is temporarily unavailable",
                retry_after_ms=2000,
            ).model_dump(mode="json"))
        if outcome is None:
            return JSONResponse(status_code=404, content=ErrorResponse.from_code(
                "NOT_FOUND", "Requested resource was not found",
            ).model_dump(mode="json"))
        return outcome

    @app.post(
        "/api/research-runs/{run_id}/daily-tracks",
        response_model=DailyTrackSummary,
        status_code=status.HTTP_201_CREATED,
    )
    def start_tracking(
        request: Request,
        run_id: str,
        command: StartTrackingCommand,
    ) -> DailyTrackSummary:
        try:
            track = _runtime(request).research_runs.start_tracking(
                _researcher_id(request), run_id, command
            )
        except ResearchRunStartTrackingConflict as error:
            raise HTTPException(status_code=409, detail={"code": error.code}) from error
        except ResearchRunTrackingUnavailable as error:
            raise HTTPException(
                status_code=409,
                detail={"code": error.code, "limit": error.limit},
            ) from error
        except ResearchRunTrackingTemporarilyUnavailable as error:
            raise HTTPException(status_code=503, detail=str(error)) from error
        except ValueError as error:
            raise HTTPException(status_code=422, detail=str(error)) from error
        if track is None:
            raise HTTPException(status_code=404, detail="ResearchRun not found")
        return track

    @app.get("/api/billing/usage")
    def billing_usage(request: Request):
        runtime, researcher_id = _runtime(request), _researcher_id(request)
        return {**runtime.research_runs.quota_usage(researcher_id),
                "tracking": runtime.daily_tracks.quota_usage(researcher_id)}

    @app.get("/api/daily-tracks", response_model=DailyTrackList)
    def list_daily_tracks(
        request: Request,
        cursor: str | None = Query(default=None, min_length=1, max_length=1024),
        limit: int = Query(default=20, ge=1, le=50),
    ) -> DailyTrackList:
        try:
            return _runtime(request).daily_tracks.list(
                _researcher_id(request),
                cursor=cursor,
                limit=limit,
            )
        except DailyTrackInvalidCursor as error:
            raise HTTPException(status_code=400, detail=str(error)) from error
        except DailyTrackTemporarilyUnavailable as error:
            raise HTTPException(
                status_code=503,
                detail="DailyTrack listing is temporarily unavailable",
            ) from error

    @app.get("/api/daily-tracks/comparison", response_model=DailyTrackComparison)
    def compare_daily_tracks(
        request: Request,
        track_id: Annotated[
            list[Annotated[str, Field(min_length=1, max_length=128)]],
            Query(min_length=1, max_length=20),
        ],
    ) -> DailyTrackComparison:
        try:
            return _runtime(request).daily_tracks.compare(_researcher_id(request), track_id)
        except ValueError as error:
            raise HTTPException(status_code=422, detail=str(error)) from error

    @app.get("/api/daily-tracks/{track_id}", response_model=DailyTrackDetail)
    def get_daily_track(request: Request, track_id: str) -> DailyTrackDetail:
        try:
            track = _runtime(request).daily_tracks.get(_researcher_id(request), track_id)
        except DailyTrackDetailUnavailable as error:
            raise HTTPException(
                status_code=503,
                detail="DailyTrack detail is unavailable",
            ) from error
        if track is None:
            raise HTTPException(status_code=404, detail="DailyTrack not found")
        return track

    @app.post(
        "/api/daily-tracks/{track_id}/events/query",
        response_model=StrategyEventPageResponse,
    )
    def query_track_events(request: Request, track_id: str, query: StrategyEventQueryInput):
        owned = TypeAdapter(DailyTrackResultSectionInput).validate_python(
            {
                **query.model_dump(),
                "track_id": track_id,
            }
        )
        try:
            result = _runtime(request).daily_tracks.get_result_section(
                _researcher_id(request),
                owned,
            )
        except DailyTrackInvalidCursor as error:
            raise HTTPException(status_code=400, detail="Invalid result cursor") from error
        except DailyTrackResultUnavailable as error:
            raise HTTPException(status_code=409, detail="Result is not available") from error
        except (DailyTrackResultReadFailed, DailyTrackTemporarilyUnavailable) as error:
            raise HTTPException(status_code=503, detail="Result is unavailable") from error
        if result is None:
            raise HTTPException(status_code=404, detail="DailyTrack not found")
        return result

    @app.post(
        "/api/daily-tracks/{track_id}/holdings/query",
        response_model=HoldingPageResponse,
    )
    def query_track_holdings(request: Request, track_id: str, query: HoldingQueryInput):
        owned = TypeAdapter(DailyTrackResultSectionInput).validate_python(
            {
                **query.model_dump(),
                "track_id": track_id,
            }
        )
        try:
            result = _runtime(request).daily_tracks.get_result_section(
                _researcher_id(request),
                owned,
            )
        except DailyTrackInvalidCursor as error:
            raise HTTPException(status_code=400, detail="Invalid result cursor") from error
        except DailyTrackResultUnavailable as error:
            raise HTTPException(status_code=409, detail="Result is not available") from error
        except (DailyTrackResultReadFailed, DailyTrackTemporarilyUnavailable) as error:
            raise HTTPException(status_code=503, detail="Result is unavailable") from error
        if result is None:
            raise HTTPException(status_code=404, detail="DailyTrack not found")
        return result

    @app.get(
        "/api/daily-tracks/{track_id}/common-input-observations",
        response_model=DailyTrackCommonInputObservationsResultSection,
    )
    def get_track_common_inputs(
        request: Request,
        track_id: str,
        cursor: str | None = Query(default=None, min_length=1, max_length=1024),
        limit: int = Query(default=20, ge=1, le=50),
    ) -> DailyTrackCommonInputObservationsResultSection:
        try:
            result = _runtime(request).daily_tracks.get_result_section(
                _researcher_id(request),
                DailyTrackCommonInputObservationsResultSectionInput(
                    track_id=track_id,
                    section="common_input_observations",
                    cursor=cursor,
                    limit=limit,
                ),
            )
        except DailyTrackInvalidCursor as error:
            raise HTTPException(status_code=400, detail="Invalid or stale result cursor") from error
        except DailyTrackResultUnavailable as error:
            raise HTTPException(
                status_code=409, detail="DailyTrack result is not available"
            ) from error
        except (DailyTrackResultReadFailed, DailyTrackTemporarilyUnavailable) as error:
            raise HTTPException(
                status_code=503, detail="DailyTrack result is unavailable"
            ) from error
        if result is None:
            raise HTTPException(status_code=404, detail="DailyTrack not found")
        return result

    @app.delete(
        "/api/daily-tracks/{track_id}",
        status_code=status.HTTP_204_NO_CONTENT,
    )
    def delete_daily_track(request: Request, track_id: str) -> None:
        try:
            deleted = _runtime(request).daily_tracks.delete(_researcher_id(request), track_id)
        except DailyTrackDeleteConflict as error:
            raise HTTPException(status_code=409, detail=str(error)) from error
        if not deleted:
            raise HTTPException(status_code=404, detail="DailyTrack not found")

    @app.post(
        "/api/daily-tracks/{track_id}/refresh",
        response_model=DailyTrackSummary,
        status_code=status.HTTP_202_ACCEPTED,
    )
    def refresh_daily_track(
        request: Request,
        track_id: str,
        command: RefreshDailyTrackCommand,
    ) -> DailyTrackSummary:
        try:
            track = _runtime(request).daily_tracks.refresh(
                _researcher_id(request), track_id, command
            )
        except TrackingSelectionError as error:
            raise HTTPException(status_code=409, detail={
                "code": error.code, "limit": error.limit,
                "selected_track_ids": error.selected,
            }) from error
        except DailyTrackRefreshConflict as error:
            raise HTTPException(status_code=409, detail=str(error)) from error
        except DailyTrackRefreshUnavailable as error:
            raise HTTPException(status_code=409, detail=str(error)) from error
        except DailyTrackTemporarilyUnavailable as error:
            raise HTTPException(status_code=503, detail=str(error)) from error
        except ValueError as error:
            raise HTTPException(status_code=422, detail=str(error)) from error
        if track is None:
            raise HTTPException(status_code=404, detail="DailyTrack not found")
        return track

    @app.post(
        "/api/daily-tracks/{track_id}/retry",
        response_model=DailyTrackSummary,
        status_code=status.HTTP_202_ACCEPTED,
    )
    def retry_daily_track(
        request: Request,
        track_id: str,
        command: RetryDailyTrackCommand,
    ) -> DailyTrackSummary:
        try:
            track = _runtime(request).daily_tracks.retry(_researcher_id(request), track_id, command)
        except TrackingSelectionError as error:
            raise HTTPException(status_code=409, detail={
                "code": error.code, "limit": error.limit,
                "selected_track_ids": error.selected,
            }) from error
        except DailyTrackRetryConflict as error:
            raise HTTPException(status_code=409, detail=str(error)) from error
        except DailyTrackRetryUnavailable as error:
            raise HTTPException(status_code=409, detail=str(error)) from error
        except DailyTrackTemporarilyUnavailable as error:
            raise HTTPException(status_code=503, detail=str(error)) from error
        except ValueError as error:
            raise HTTPException(status_code=422, detail=str(error)) from error
        if track is None:
            raise HTTPException(status_code=404, detail="DailyTrack not found")
        return track

    @app.post(
        "/api/daily-tracks/{track_id}/stop",
        response_model=DailyTrackSummary,
        status_code=status.HTTP_202_ACCEPTED,
    )
    def stop_daily_track(
        request: Request,
        track_id: str,
        command: StopDailyTrackCommand,
    ) -> DailyTrackSummary:
        try:
            track = _runtime(request).daily_tracks.stop(_researcher_id(request), track_id, command)
        except DailyTrackStopConflict as error:
            raise HTTPException(status_code=409, detail=str(error)) from error
        except DailyTrackStopUnavailable as error:
            raise HTTPException(status_code=409, detail=str(error)) from error
        except DailyTrackTemporarilyUnavailable as error:
            raise HTTPException(status_code=503, detail=str(error)) from error
        except ValueError as error:
            raise HTTPException(status_code=422, detail=str(error)) from error
        if track is None:
            raise HTTPException(status_code=404, detail="DailyTrack not found")
        return track

    install_public_research_schemas(app)
    return app


def _batch_admission_validation_issues(
    error: RequestValidationError,
) -> list[ResearchBatchAdmissionIssue]:
    body = error.body if isinstance(error.body, Mapping) else {}
    return [
        ResearchBatchAdmissionIssue(
            code="INVALID_BATCH_INPUT",
            field=_batch_validation_field(issue.get("loc", ())),
            item_key=_batch_validation_item_key(body, issue.get("loc", ())),
            message=str(issue.get("msg", "Research Batch input is invalid")),
        )
        for issue in error.errors()
    ]


def _batch_validation_field(location: object) -> str:
    components = _batch_validation_components(location)
    field = ""
    for component in components:
        if isinstance(component, int):
            field = f"{field}[{component}]"
        elif isinstance(component, str):
            field = f"{field}.{component}" if field else component
    return field or "batch"


def _batch_validation_item_key(
    body: Mapping[object, object],
    location: object,
) -> str | None:
    components = _batch_validation_components(location)
    for array_name in ("factors", "strategies"):
        if array_name not in components:
            continue
        position = components.index(array_name)
        ordinal = (
            components[position + 1]
            if position + 1 < len(components) and isinstance(components[position + 1], int)
            else 20
        )
        items = body.get(array_name)
        if not isinstance(items, list) or not 0 <= ordinal < len(items):
            return None
        item = items[ordinal]
        if not isinstance(item, Mapping):
            return None
        item_key = item.get("item_key")
        if not isinstance(item_key, str) or not item_key.strip():
            return None
        return item_key.strip()
    return None


def _batch_validation_components(location: object) -> list[str | int]:
    if not isinstance(location, Sequence) or isinstance(location, (str, bytes)):
        return []
    return [
        component
        for component in location
        if isinstance(component, (str, int))
        and component not in {
            "body", "factor_evaluation", "strategy_sweep", "independent_strategies",
        }
    ]


def _runtime(request: Request) -> CoreRuntime:
    return request.app.state.core_runtime


def _operator_authorizer(request: Request) -> OperatorAuthorizer | None:
    return getattr(request.app.state, "operator_authorizer", None)


def _auth_unavailable_response() -> JSONResponse:
    return JSONResponse(
        status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
        content={"code": "AUTH_SERVICE_UNAVAILABLE"},
    )


def _data_refresh_action_error(error: DataRefreshError) -> JSONResponse:
    if error.code == "REFRESH_NOT_FOUND":
        return JSONResponse(
            status_code=status.HTTP_409_CONFLICT,
            content={"code": error.code},
        )
    if error.code in {
        "IDEMPOTENCY_KEY_CONFLICT",
        "REFRESH_NOT_CANCELLABLE",
        "REFRESH_NOT_RETRYABLE",
        "REFRESH_TARGET_CONFLICT",
    }:
        return JSONResponse(
            status_code=status.HTTP_409_CONFLICT,
            content={"code": error.code},
        )
    return JSONResponse(
        status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
        content={"code": "OPERATOR_REQUEST_INVALID"},
    )


def _data_refresh_action_receipt(outcome: RefreshOutcome) -> DataRefreshActionReceipt:
    target_is_valid = (
        outcome.kind in {"market", "dataset"}
        and outcome.as_of is not None
        and outcome.observation_through_session is None
    ) or (
        outcome.kind in {"financial", "industry"}
        and outcome.as_of is None
        and outcome.observation_through_session is not None
    )
    if (
        outcome.kind not in {"market", "financial", "industry", "dataset"}
        or outcome.status not in {"accepted", "cancelled"}
        or not target_is_valid
    ):
        raise DataRefreshError("REFRESH_RECEIPT_INVALID")
    return DataRefreshActionReceipt(
        as_of=outcome.as_of,
        idempotency_key=outcome.idempotency_key,
        kind=outcome.kind,  # type: ignore[arg-type]
        observation_through_session=outcome.observation_through_session,
        status=outcome.status,  # type: ignore[arg-type]
    )


def _dataset_refresh_operation(outcome: RefreshOutcome) -> DatasetRefreshOperation:
    return DatasetRefreshOperation(
        as_of=outcome.as_of,
        attempt_count=outcome.attempt_count,
        data_through_session=outcome.data_through_session,
        failure_code=outcome.failure_code,
        idempotency_key=outcome.idempotency_key,
        kind="dataset",
        phase=outcome.phase,
        completed_stages=outcome.completed_stages,
        last_failure_code=outcome.last_failure_code,
        last_refresh_at=outcome.last_refresh_at,
        outcome=outcome.outcome,  # type: ignore[arg-type]
        status=outcome.status,  # type: ignore[arg-type]
    )


def _financial_refresh_operation(outcome: RefreshOutcome) -> FinancialRefreshOperation:
    if outcome.kind != "financial" or outcome.observation_through_session is None:
        raise DataRefreshError("REFRESH_RECEIPT_INVALID")
    return FinancialRefreshOperation(
        accepted_instrument_count=outcome.accepted_instrument_count,
        attempt_count=outcome.attempt_count,
        checked_no_structured_change_count=(outcome.checked_no_structured_change_count),
        data_through_session=outcome.data_through_session,
        discovery_gap_count=outcome.discovery_gap_count,
        failed_instrument_count=outcome.failed_instrument_count,
        failure_code=outcome.failure_code,
        financial_complete_through_session=(outcome.financial_complete_through_session),
        idempotency_key=outcome.idempotency_key,
        kind="financial",
        last_failure_code=outcome.last_failure_code,
        last_refresh_at=outcome.last_refresh_at,
        matched_trigger_count=outcome.matched_trigger_count,
        observation_through_session=outcome.observation_through_session,
        outcome=outcome.outcome,  # type: ignore[arg-type]
        pending_instrument_count=outcome.pending_instrument_count,
        status=outcome.status,  # type: ignore[arg-type]
    )


def _industry_refresh_operation(outcome: RefreshOutcome) -> IndustryRefreshOperation:
    if outcome.kind != "industry" or outcome.observation_through_session is None:
        raise DataRefreshError("REFRESH_RECEIPT_INVALID")
    return IndustryRefreshOperation(
        attempt_count=outcome.attempt_count,
        data_through_session=outcome.data_through_session,
        failure_code=outcome.failure_code,
        idempotency_key=outcome.idempotency_key,
        kind="industry",
        last_failure_code=outcome.last_failure_code,
        last_refresh_at=outcome.last_refresh_at,
        observation_through_session=outcome.observation_through_session,
        outcome=outcome.outcome,  # type: ignore[arg-type]
        status=outcome.status,  # type: ignore[arg-type]
    )


def _researcher(request: Request) -> ResearcherIdentity:
    return request.state.researcher


def _researcher_id(request: Request) -> UUID:
    return _researcher(request).researcher_id


def _request_has_body(request: Request) -> bool:
    content_length = request.headers.get("content-length")
    if content_length is not None:
        try:
            return int(content_length) > 0
        except ValueError:
            return True
    return request.headers.get("transfer-encoding") is not None


def _request_is_json(request: Request) -> bool:
    return _JSON_CONTENT_TYPE.fullmatch(request.headers.get("content-type", "")) is not None


def _data_overview(request: Request) -> DatasetOverviewService:
    overview = _runtime(request).data_overview
    if overview is None:
        raise RuntimeError("Data Overview is unavailable outside the API runtime")
    return overview


def _data_operational_status(request: Request) -> DatasetOperationalStatusService:
    operational_status = _runtime(request).data_operational_status
    if operational_status is None:
        raise RuntimeError("Dataset operational status is unavailable outside the API runtime")
    return operational_status


def _normalized_route(request: Request) -> str:
    route = request.scope.get("route")
    path = getattr(route, "path", None)
    return path if isinstance(path, str) else "unmatched"


def _new_http_request_id() -> str:
    return str(uuid4())


def _trusted_http_request_id(
    candidate: str | None,
    fallback: Callable[[], str],
) -> str:
    if candidate is not None:
        normalized = candidate.lower()
        try:
            parsed = UUID(normalized)
        except ValueError:
            parsed = None
        if parsed is not None and parsed.version is not None and str(parsed) == normalized:
            return normalized
    return fallback()


def create_production_app() -> FastAPI:
    research_agent = ResearchAgentProductionSettings.from_environment()
    from dataclasses import replace

    from thesistrace.research_agent.external_oauth import McpTokenVerifier

    configuration = research_agent.http_configuration()
    http_settings = CoreHttpSettings.from_environment()
    configuration = replace(
        configuration,
        token_verifier=McpTokenVerifier(
            internal=configuration.token_verifier,
            auth_origin=http_settings.auth_internal_origin,
            resource=research_agent.resource_server_url,
        ),
    )
    return create_app(
        enable_research_agent_http=True,
        research_agent_http=configuration,
    )


def main() -> None:
    parser = argparse.ArgumentParser(description="Run the canonical ThesisTrace Core HTTP adapter")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8100)
    arguments = parser.parse_args()
    uvicorn.run(
        create_production_app(),
        host=arguments.host,
        port=arguments.port,
        log_level="warning",
        access_log=False,
    )


if __name__ == "__main__":
    main()
