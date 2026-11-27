from __future__ import annotations

import argparse
import json
import logging
import os
import sys
from collections.abc import Mapping
from contextlib import ExitStack
from datetime import date, datetime
from pathlib import Path
from typing import NoReturn

from thesistrace._postgres import PostgresDatabase
from thesistrace.adapters.tushare_benchmark import TushareBenchmarkSource
from thesistrace.adapters.tushare_data import TushareDataSource
from thesistrace.adapters.tushare_financial import TushareFinancialSource
from thesistrace.adapters.tushare_provider import (
    TushareAdapter,
    TushareSourceError,
)
from thesistrace.adapters.tushare_replay import (
    ReplayTushareProvider,
)
from thesistrace.benchmark import validate_independent_benchmark_mount
from thesistrace.data import (
    BootstrapOutcome,
    CollectionOutcome,
    DataCollectionError,
    DataGarbageCollector,
    DataOperator,
    DataOperatorError,
    DataSourceError,
    FinancialCandidateError,
    FinancialCollectionContract,
    FinancialCollectionError,
    FinancialCollectionOutcome,
    FinancialCollectionService,
    FinancialDateShard,
    FinancialRefreshError,
    FinancialRefreshService,
    probe_financial_capability,
)
from thesistrace.data.daily_basic_evidence import MARKET_SOURCE_RECEIPT_DIRECTORY
from thesistrace.data.generation_store import GenerationStoreError, MountedGenerationStore
from thesistrace.data.market_catalog import CATALOG_FILE, locked_market_directory
from thesistrace.entrypoints.market import (
    create_live_tushare_provider as _create_live_tushare_provider,
)
from thesistrace.entrypoints.market import read_capability_report as _load_financial_capability
from thesistrace.entrypoints.schema import verify_core_schema
from thesistrace.operational_events import (
    emit_operational_event_data,
    non_blocking_operational_event_sink,
)

_emit_data_operator_event = non_blocking_operational_event_sink(
    emit_operational_event_data,
    component="data_operator",
)


def main(arguments: list[str] | None = None) -> None:
    logging.getLogger("psycopg.pool").disabled = True
    try:
        outcome = _run(arguments)
    except (
        DataCollectionError,
        DataOperatorError,
    ) as error:
        _failure(
            error.code,
            diagnostic=_failure_diagnostic(error),
        )
    except FinancialCollectionError as error:
        _failure(error.code, diagnostic=error.diagnostic())
    except (
        FinancialCandidateError,
        FinancialRefreshError,
    ) as error:
        _failure(str(error))
    except Exception:
        _failure("OPERATOR_FAILURE")
    payload = outcome if isinstance(outcome, dict) else outcome.__dict__
    print(json.dumps(payload, sort_keys=True, separators=(",", ":")))


def _run(
    arguments: list[str] | None = None,
) -> (
    BootstrapOutcome
    | CollectionOutcome
    | FinancialCollectionOutcome
    | dict[str, object]
):
    parser = argparse.ArgumentParser(description="ThesisTrace private Data Operator")
    subcommands = parser.add_subparsers(dest="command", required=True)
    bootstrap = subcommands.add_parser("bootstrap")
    bootstrap.add_argument("--idempotency-key", required=True)
    bootstrap.add_argument("--as-of", required=True)
    bootstrap.add_argument("--start-date", type=date.fromisoformat)
    bootstrap.add_argument("--replay", type=Path)
    audit = subcommands.add_parser(
        "audit-generation", help="Audit stored history without publishing",
    )
    audit.add_argument("--generation-manifest-sha256", required=True)
    collect = subcommands.add_parser("collect")
    collect.add_argument("--idempotency-key", required=True)
    financial_probe = subcommands.add_parser("probe-financial")
    financial_probe.add_argument("--reference-instrument", required=True)
    financial_probe.add_argument(
        "--comparison-shard",
        action="append",
        required=True,
        metavar="NAME:START:END",
    )
    financial_collect = subcommands.add_parser("collect-financial")
    financial_collect.add_argument("--idempotency-key", required=True)
    financial_collect.add_argument("--generation-manifest-sha256", required=True)
    financial_collect.add_argument("--capability-report", type=Path, required=True)
    financial_collect.add_argument("--replay", type=Path)
    financial_bootstrap = subcommands.add_parser("bootstrap-financial")
    financial_bootstrap.add_argument("--idempotency-key", required=True)
    financial_bootstrap.add_argument("--generation-manifest-sha256", required=True)
    financial_bootstrap.add_argument("--capability-report", type=Path, required=True)
    financial_bootstrap.add_argument("--observation-through-session", required=True)
    financial_bootstrap.add_argument("--replay", type=Path)
    parsed = parser.parse_args(arguments)

    if parsed.command == "audit-generation":
        try:
            store = MountedGenerationStore(Path(_environment("THESISTRACE_DATA_MOUNT")))
            checked = store.validate_generation(parsed.generation_manifest_sha256)
        except (GenerationStoreError, ValueError) as error:
            raise DataOperatorError("GENERATION_AUDIT_FAILED") from error
        return {
            "status": "validated", "generation_manifest_sha256": checked.manifest_sha256,
            "data_through_session": checked.data_through_session,
        }

    with ExitStack() as resources:
        if parsed.command == "probe-financial":
            rate_limit_events: dict[str, list[float]] = {}
            transport, live_provider = _create_live_tushare_provider(
                rate_limit_events=rate_limit_events,
                bootstrap_checkpoint=None,
                operational_progress=_progress,
            )
            resources.callback(transport.close)
            report = probe_financial_capability(
                TushareFinancialSource(live_provider),
                reference_instrument=parsed.reference_instrument,
                comparison_shards=tuple(
                    _parse_financial_shard(value) for value in parsed.comparison_shard
                ),
                observed_rate_limit_events=rate_limit_events,
            )
            return report.descriptor()
        database_url = _environment("THESISTRACE_DATABASE_URL")
        mount_root = Path(_environment("THESISTRACE_DATA_MOUNT")).resolve()
        resources.enter_context(locked_market_directory(mount_root, shared=True))
        if (mount_root / CATALOG_FILE).exists() or any((mount_root / "versions").glob("*.json")):
            raise DataOperatorError("MARKET_MOUNT_OWNED_BY_PUBLISHER")
        try:
            benchmark_mount = validate_independent_benchmark_mount(
                mount_root,
                _environment("THESISTRACE_BENCHMARK_MOUNT"),
            )
        except ValueError as error:
            raise RuntimeError(str(error)) from error
        database = PostgresDatabase(database_url)
        resources.callback(database.close)
        database.open()
        verify_core_schema(database)
        if parsed.command == "collect":
            return DataGarbageCollector(database, mount_root).collect(
                idempotency_key=parsed.idempotency_key
            )
        replay = getattr(parsed, "replay", None)
        rate_limit_events: dict[str, list[float]] = {}
        live_provider: TushareAdapter | None = None
        if replay is not None:
            provider = ReplayTushareProvider(replay)
            financial_source = provider
        else:
            transport, live_provider = _create_live_tushare_provider(
                rate_limit_events=rate_limit_events,
                bootstrap_checkpoint=(
                    mount_root / ".operator" / "tushare-bootstrap-checkpoint.json"
                    if parsed.command == "bootstrap"
                    else None
                ),
                operational_progress=_progress,
            )
            resources.callback(transport.close)
            provider = live_provider
            financial_source = TushareFinancialSource(live_provider)
        if parsed.command in {"collect-financial", "bootstrap-financial"}:
            if live_provider is None and replay is None:
                raise FinancialCollectionError("LIVE_FINANCIAL_COLLECTION_REQUIRED")
            report = _load_financial_capability(parsed.capability_report)
            contract = FinancialCollectionContract.from_capability(report)
            if parsed.command == "collect-financial":
                return FinancialCollectionService(
                    database,
                    mount_root,
                    financial_source,
                    progress=_progress,
                ).collect(
                    idempotency_key=parsed.idempotency_key,
                    generation_manifest_sha256=parsed.generation_manifest_sha256,
                    contract=contract,
                )
            outcome = FinancialRefreshService(
                database,
                mount_root,
                financial_source,
                lifecycle_event=_progress,
            ).publish(
                idempotency_key=parsed.idempotency_key,
                generation_manifest_sha256=parsed.generation_manifest_sha256,
                contract=contract,
                prior_candidate_manifest_sha256=None,
                observation_through_session=parsed.observation_through_session,
            )
            return {
                "idempotency_key": outcome.idempotency_key,
                "status": "succeeded",
                "candidate_manifest_sha256": outcome.candidate.manifest_sha256,
                "generation_manifest_sha256": outcome.generation_manifest_sha256,
                "expected_shard_count": outcome.expected_shard_count,
                "completed_shard_count": outcome.completed_shard_count,
                "resumed_shard_count": outcome.resumed_shard_count,
            }
        source = TushareDataSource(
            checkpoint_root=mount_root / MARKET_SOURCE_RECEIPT_DIRECTORY,
            provider=provider,
            progress=_progress if parsed.command == "bootstrap" else None,
        )
        if parsed.command == "bootstrap":
            outcome = DataOperator(
                database,
                mount_root,
                source,
                benchmark_mount_root=benchmark_mount,
                benchmark_source=TushareBenchmarkSource(provider),
                progress=lambda event: _progress({"event": "bootstrap_progress", **event}),
            ).bootstrap(
                idempotency_key=parsed.idempotency_key,
                as_of=datetime.fromisoformat(parsed.as_of),
                start_date=parsed.start_date,
            )
            if live_provider is not None:
                try:
                    live_provider.clear_bootstrap_checkpoint()
                except TushareSourceError:
                    _progress(
                        {
                            "event": "bootstrap_checkpoint_cleanup_deferred",
                            "level": "WARNING",
                            "failure_code": "BOOTSTRAP_CHECKPOINT_CLEANUP_FAILED",
                        }
                    )
                else:
                    _progress(
                        {
                            "event": "collection_phase",
                            "phase": "bootstrap_checkpoint",
                            "status": "cleared",
                        }
                    )
            return outcome
        raise ValueError("Unknown data operator command")


def _failure(
    code: str,
    *,
    diagnostic: Mapping[str, object] | None = None,
) -> NoReturn:
    payload: dict[str, object] = {"status": "failed", "code": code}
    if diagnostic is not None:
        payload["error"] = diagnostic
    print(
        json.dumps(payload, sort_keys=True),
        file=sys.stderr,
    )
    raise SystemExit(2) from None


def _progress(event: dict[str, object]) -> None:
    _emit_data_operator_event(event)


def _failure_diagnostic(error: BaseException) -> dict[str, object] | None:
    current: BaseException | None = error
    data_error: DataSourceError | None = None
    source_error: TushareSourceError | None = None
    while current is not None:
        if isinstance(current, DataSourceError):
            data_error = current
        if isinstance(current, TushareSourceError):
            source_error = current
        current = current.__cause__
    if source_error is None:
        return None
    diagnostic = source_error.diagnostic()
    if data_error is not None:
        diagnostic["category"] = data_error.category
    return diagnostic


def _environment(name: str) -> str:
    value = os.environ.get(name, "").strip()
    if not value:
        raise RuntimeError(f"missing Data Operator configuration: {name}")
    return value


def _parse_financial_shard(value: str) -> FinancialDateShard:
    parts = value.split(":")
    if len(parts) != 3:
        raise FinancialCollectionError("INVALID_FINANCIAL_DATE_SHARD")
    try:
        return FinancialDateShard(parts[0], parts[1], parts[2])
    except ValueError as error:
        raise FinancialCollectionError("INVALID_FINANCIAL_DATE_SHARD") from error


if __name__ == "__main__":
    main()
