from __future__ import annotations

import os
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory

import boto3

from thesistrace._postgres import PostgresDatabase
from thesistrace.alpha_language import alpha_language
from thesistrace.benchmark import (
    AnnualizedExcessCalculator,
    RemoteAnnualizedExcessCalculator,
    StrategyComparisonService,
    validate_independent_benchmark_mount,
)
from thesistrace.daily_track import DailyTrackService, SessionCoordinateRepository
from thesistrace.daily_track.planning import DEFAULT_TRACKING_EXECUTION_MEMORY_BYTES
from thesistrace.data import (
    DataRefreshService,
    DatasetAdmissionService,
    DatasetLifecycle,
    DatasetOperationalStatusService,
    DatasetOverviewService,
    MountedGenerationStore,
)
from thesistrace.data.benchmark_snapshot import PublishedBenchmarkSnapshots
from thesistrace.entrypoints.quota_policy import quota_policy_lookup
from thesistrace.entrypoints.readiness import CoreReadiness
from thesistrace.entrypoints.schema import verify_core_schema
from thesistrace.operational_events import emit_operational_event_data
from thesistrace.publication import (
    Publication,
    publication_request_config,
)
from thesistrace.publication.payload_retention import PayloadRetention
from thesistrace.research_agent.pagination import ResearchAgentPagination
from thesistrace.research_authoring import ResearchAuthoringService
from thesistrace.research_authoring.batches import ResearchBatches
from thesistrace.research_authoring.catalog import ResearchCatalog
from thesistrace.research_authoring.experiments import ResearchExperiments
from thesistrace.research_authoring.forward import ForwardTests
from thesistrace.research_authoring.forward_worker import ForwardWorker
from thesistrace.research_authoring.plans import ResearchPlans
from thesistrace.research_batch import (
    ResearchBatchService,
    preserve_deleted_run_history,
    project_batch_run_execution,
)
from thesistrace.research_batch.execution import SupervisedResearchBatchExecutor
from thesistrace.research_folder import ResearchFolderService
from thesistrace.research_kernel.capacity import DEFAULT_MAX_CHUNK_SESSIONS
from thesistrace.research_run import (
    ResearchRunService,
    research_result_manifest_is_referenced,
)
from thesistrace.research_run.execution import SupervisedResearchExecutor
from thesistrace.research_run.lists import ListSnapshots
from thesistrace.research_run.planning import DEFAULT_RESEARCH_EXECUTION_MEMORY_BYTES
from thesistrace.research_run.reports import ResearchResults
from thesistrace.research_run.result import read_semantic_result_section
from thesistrace.research_run.versions import ResearchReferences
from thesistrace.researcher import ResearcherService

CORE_ENVIRONMENT_NAMES = (
    "THESISTRACE_DATABASE_URL",
    "THESISTRACE_S3_ENDPOINT_URL",
    "THESISTRACE_S3_ACCESS_KEY_ID",
    "THESISTRACE_S3_SECRET_ACCESS_KEY",
    "THESISTRACE_S3_BUCKET",
    "THESISTRACE_DATA_MOUNT",
    "THESISTRACE_BENCHMARK_MOUNT",
    "THESISTRACE_BATCH_ATTEMPT_CONTROL_DIRECTORY",
)


@dataclass(frozen=True)
class CoreSettings:
    database_url: str
    s3_endpoint_url: str
    s3_access_key_id: str
    s3_secret_access_key: str
    s3_bucket: str
    data_mount: Path
    benchmark_mount: Path
    batch_attempt_control_directory: Path
    s3_region: str = "us-east-1"
    research_execution_memory_bytes: int = DEFAULT_RESEARCH_EXECUTION_MEMORY_BYTES
    research_max_chunk_sessions: int = DEFAULT_MAX_CHUNK_SESSIONS
    tracking_execution_memory_bytes: int = DEFAULT_TRACKING_EXECUTION_MEMORY_BYTES

    @classmethod
    def from_environment(cls) -> CoreSettings:
        names = {
            "database_url": "THESISTRACE_DATABASE_URL",
            "s3_endpoint_url": "THESISTRACE_S3_ENDPOINT_URL",
            "s3_access_key_id": "THESISTRACE_S3_ACCESS_KEY_ID",
            "s3_secret_access_key": "THESISTRACE_S3_SECRET_ACCESS_KEY",
            "s3_bucket": "THESISTRACE_S3_BUCKET",
            "data_mount": "THESISTRACE_DATA_MOUNT",
            "benchmark_mount": "THESISTRACE_BENCHMARK_MOUNT",
            "batch_attempt_control_directory": ("THESISTRACE_BATCH_ATTEMPT_CONTROL_DIRECTORY"),
        }
        values: dict[str, str] = {}
        missing: list[str] = []
        for field, name in names.items():
            value = os.environ.get(name, "").strip()
            if value:
                values[field] = value
            else:
                missing.append(name)
        if missing:
            raise RuntimeError(f"missing Core configuration: {', '.join(missing)}")
        research_execution_memory_bytes = int(
            os.environ.get(
                "THESISTRACE_RESEARCH_WORKER_EXECUTION_MEMORY_BYTES",
                str(DEFAULT_RESEARCH_EXECUTION_MEMORY_BYTES),
            )
        )
        if research_execution_memory_bytes <= 0:
            raise RuntimeError("Research execution memory must be positive")
        research_max_chunk_sessions = int(
            os.environ.get(
                "THESISTRACE_RESEARCH_WORKER_MAX_CHUNK_SESSIONS",
                str(DEFAULT_MAX_CHUNK_SESSIONS),
            )
        )
        if research_max_chunk_sessions <= 0:
            raise RuntimeError("Research Chunk maximum must be positive")
        tracking_execution_memory_bytes = int(
            os.environ.get(
                "THESISTRACE_TRACKING_WORKER_EXECUTION_MEMORY_BYTES",
                str(DEFAULT_TRACKING_EXECUTION_MEMORY_BYTES),
            )
        )
        if tracking_execution_memory_bytes <= 0:
            raise RuntimeError("Tracking execution memory must be positive")
        data_mount = Path(values["data_mount"])
        try:
            benchmark_mount = validate_independent_benchmark_mount(
                data_mount,
                values["benchmark_mount"],
            )
        except ValueError as error:
            raise RuntimeError(str(error)) from error
        batch_attempt_control_directory = Path(values["batch_attempt_control_directory"])
        if batch_attempt_control_directory.resolve().is_relative_to(data_mount.resolve()):
            raise RuntimeError(
                "THESISTRACE_BATCH_ATTEMPT_CONTROL_DIRECTORY must be outside THESISTRACE_DATA_MOUNT"
            )
        return cls(
            database_url=values["database_url"],
            s3_endpoint_url=values["s3_endpoint_url"],
            s3_access_key_id=values["s3_access_key_id"],
            s3_secret_access_key=values["s3_secret_access_key"],
            s3_bucket=values["s3_bucket"],
            data_mount=data_mount,
            benchmark_mount=benchmark_mount,
            batch_attempt_control_directory=batch_attempt_control_directory,
            s3_region=os.environ.get("THESISTRACE_S3_REGION", "us-east-1"),
            research_execution_memory_bytes=research_execution_memory_bytes,
            research_max_chunk_sessions=research_max_chunk_sessions,
            tracking_execution_memory_bytes=tracking_execution_memory_bytes,
        )


def core_environment_is_configured(
    environment: Mapping[str, str] | None = None,
) -> bool:
    selected = os.environ if environment is None else environment
    return all(selected.get(name, "").strip() for name in CORE_ENVIRONMENT_NAMES)


@dataclass(frozen=True)
class CoreRuntime:
    catalog: ResearchCatalog
    plans: ResearchPlans
    batches: ResearchBatches
    experiments: ResearchExperiments
    results: ResearchResults
    pagination: ResearchAgentPagination
    database: PostgresDatabase
    data_overview: DatasetOverviewService | None
    data_operational_status: DatasetOperationalStatusService | None
    data_refreshes: DataRefreshService
    researchers: ResearcherService
    research_authoring: ResearchAuthoringService
    research_folders: ResearchFolderService
    research_batches: ResearchBatchService
    research_runs: ResearchRunService
    daily_tracks: DailyTrackService
    forward_tests: ForwardTests
    forward_worker: ForwardWorker
    daily_track_sessions: SessionCoordinateRepository
    publication: Publication
    readiness: CoreReadiness
    annualized_excess_calculator: AnnualizedExcessCalculator


@contextmanager
def open_core_runtime(
    settings: CoreSettings,
    *,
    auth_readiness_origin: str | None = None,
) -> Iterator[CoreRuntime]:
    comparison = StrategyComparisonService(
        PublishedBenchmarkSnapshots(settings.benchmark_mount, settings.data_mount)
    )
    with _open_runtime(
        settings,
        annualized_excess_calculator=comparison,
        strategy_comparison=comparison,
        include_data_overview=True,
        auth_readiness_origin=auth_readiness_origin,
    ) as runtime:
        yield runtime


@contextmanager
def open_worker_runtime(
    settings: CoreSettings,
    *,
    internal_api_origin: str,
) -> Iterator[CoreRuntime]:
    with _open_runtime(
        settings,
        annualized_excess_calculator=RemoteAnnualizedExcessCalculator(internal_api_origin),
        strategy_comparison=None,
        include_data_overview=False,
        auth_readiness_origin=None,
    ) as runtime:
        yield runtime


@contextmanager
def _open_runtime(
    settings: CoreSettings,
    *,
    annualized_excess_calculator: AnnualizedExcessCalculator,
    strategy_comparison: StrategyComparisonService | None,
    include_data_overview: bool,
    auth_readiness_origin: str | None,
) -> Iterator[CoreRuntime]:
    working_cache = TemporaryDirectory(prefix="thesistrace-core-working-cache-")
    database = PostgresDatabase(settings.database_url)
    try:
        database.open()
        verify_core_schema(database)
        s3 = boto3.client(
            "s3",
            endpoint_url=settings.s3_endpoint_url,
            aws_access_key_id=settings.s3_access_key_id,
            aws_secret_access_key=settings.s3_secret_access_key,
            region_name=settings.s3_region,
            config=publication_request_config(),
        )
        s3.list_buckets()
        publication = Publication(database, s3, bucket=settings.s3_bucket)
        dataset_admission = DatasetAdmissionService(
            database, settings.data_mount, settings.benchmark_mount
        )
        dataset_lifecycle = DatasetLifecycle(database, settings.data_mount)
        dataset_lifecycle.current_pointer()
        data_overview: DatasetOverviewService | None = None
        data_operational_status: DatasetOperationalStatusService | None = None
        if include_data_overview:
            data_overview = DatasetOverviewService(
                database,
                settings.data_mount,
                settings.benchmark_mount,
            )
            data_overview.validate_startup()
            data_operational_status = DatasetOperationalStatusService(
                database,
                data_overview,
            )
        generation_store = MountedGenerationStore(settings.data_mount)
        daily_tracks = DailyTrackService(
            database,
            quota_policy=quota_policy_lookup(os.environ.get("THESISTRACE_AUTH_INTERNAL_ORIGIN")),
            publication=publication,
            dataset_lifecycle=dataset_lifecycle,
            generation_store=generation_store,
            read_semantic_result_section=read_semantic_result_section,
            working_cache_root=Path(working_cache.name) / "daily-tracks",
            research_references_result=research_result_manifest_is_referenced,
            execution_memory_bytes=settings.tracking_execution_memory_bytes,
            lifecycle_event=emit_operational_event_data,
            strategy_comparison=strategy_comparison,
        )
        research_runs = ResearchRunService(
            database,
            quota_policy=quota_policy_lookup(os.environ.get("THESISTRACE_AUTH_INTERNAL_ORIGIN")),
            dataset_lifecycle=dataset_lifecycle,
            generation_store=generation_store,
            publication=publication,
            activate_track=daily_tracks.activate,
            read_track_research_source=daily_tracks.read_research_source,
            compile_formula=alpha_language.compile,
            current_dataset=dataset_admission.current,
            track_references_result=daily_tracks.references_result_manifest,
            preserve_dependent_run_history=preserve_deleted_run_history,
            project_batch_run_execution=project_batch_run_execution,
            execution=SupervisedResearchExecutor(
                settings.data_mount,
                execution_memory_bytes=settings.research_execution_memory_bytes,
            ),
            execution_memory_bytes=settings.research_execution_memory_bytes,
            lifecycle_event=emit_operational_event_data,
            max_chunk_sessions=settings.research_max_chunk_sessions,
            annualized_excess_calculator=annualized_excess_calculator,
            strategy_comparison=strategy_comparison,
        )
        research_batches = ResearchBatchService(
            database,
            research_runs=research_runs,
            dataset_lifecycle=dataset_lifecycle,
            publication=publication,
            attempt_control_directory=settings.batch_attempt_control_directory,
            execution=SupervisedResearchBatchExecutor(
                settings.data_mount,
                attempt_control_directory=settings.batch_attempt_control_directory,
                execution_memory_bytes=settings.research_execution_memory_bytes,
            ),
        )
        pagination = ResearchAgentPagination.from_database(database)
        references = ResearchReferences(database)
        results = ResearchResults(references, publication, pagination,
                                  PayloadRetention(database, publication))
        plans = ResearchPlans(dataset_admission, references.find_definition, results.account)
        pages = ListSnapshots(database, pagination)
        experiments = ResearchExperiments(research_runs, plans, pages, references)
        yield CoreRuntime(
            pagination=pagination,
            catalog=ResearchCatalog(dataset_admission, pagination),
            plans=plans,
            forward_worker=ForwardWorker(
                database,
                experiments,
                research_runs,
                publication,
                settings.data_mount,
                settings.tracking_execution_memory_bytes,
            ),
            forward_tests=ForwardTests(
                database,
                plans,
                pages,
                quota_policy_lookup(os.environ.get("THESISTRACE_AUTH_INTERNAL_ORIGIN")),
                dataset_admission,
                publication,
            ),
            experiments=experiments,
            batches=ResearchBatches(research_batches, experiments, research_runs, database, pages),
            results=results,
            database=database,
            data_overview=data_overview,
            data_operational_status=data_operational_status,
            data_refreshes=DataRefreshService(
                database,
                settings.data_mount,
                benchmark_mount_root=settings.benchmark_mount,
            ),
            researchers=ResearcherService(database),
            research_authoring=ResearchAuthoringService(),
            research_folders=ResearchFolderService(database, pages),
            research_batches=research_batches,
            research_runs=research_runs,
            daily_tracks=daily_tracks,
            daily_track_sessions=SessionCoordinateRepository(database),
            publication=publication,
            readiness=CoreReadiness(
                auth_internal_origin=auth_readiness_origin,
                database_url=settings.database_url,
                s3_endpoint_url=settings.s3_endpoint_url,
                s3_access_key_id=settings.s3_access_key_id,
                s3_secret_access_key=settings.s3_secret_access_key,
                s3_bucket=settings.s3_bucket,
                s3_region=settings.s3_region,
                data_mount=settings.data_mount,
            ),
            annualized_excess_calculator=annualized_excess_calculator,
        )
    finally:
        database.close()
        working_cache.cleanup()
