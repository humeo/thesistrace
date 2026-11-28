"""Prepare and publish complete study inputs on the market mount."""

import re
from bisect import bisect_right
from contextlib import contextmanager
from datetime import UTC, date, datetime, time
from pathlib import Path
from uuid import uuid4
from zoneinfo import ZoneInfo

from thesistrace.adapters.tushare_benchmark import TushareBenchmarkSource
from thesistrace.adapters.tushare_data import TushareDataSource
from thesistrace.adapters.tushare_disclosures import TushareDisclosureSource
from thesistrace.adapters.tushare_financial_indicator import TushareFinancialIndicatorProvider
from thesistrace.adapters.tushare_industry import TushareIndustrySource
from thesistrace.benchmark.snapshot import (
    BENCHMARK_START_SESSION,
    decode_snapshot,
    encode_benchmark_snapshot,
)
from thesistrace.data.cloud_financial import prepare_financial
from thesistrace.data.cloud_refresh import prepare_benchmark, prepare_industry, prepare_market
from thesistrace.data.daily_basic_evidence import MARKET_SOURCE_RECEIPT_DIRECTORY
from thesistrace.data.exchange_calendar import exchange_sessions
from thesistrace.data.generation_files import AddressedFileStore
from thesistrace.data.generation_store import MountedGenerationStore
from thesistrace.data.market_catalog import (
    CATALOG_FILE,
    commit_release,
    initialize_for_update,
    locked_market_directory,
    read_current,
)
from thesistrace.data.market_files import reclaim_market_files
from thesistrace.data.published_dataset import read_published_dataset
from thesistrace.entrypoints.market_metadata import mounted_metadata
from thesistrace.research_authoring.edge_catalog import catalog_document

_SHANGHAI = ZoneInfo("Asia/Shanghai")


class MarketPreparationError(RuntimeError):
    def __init__(self, phase: str, error: Exception):
        super().__init__(getattr(error, "detail_code", None) or str(error))
        self.phase = phase


class MarketCleanupPending(MarketPreparationError):
    def __init__(self, receipt, error):
        super().__init__("cleanup", error)
        self.receipt = receipt


@contextmanager
def _preparing(phase):
    try:
        yield
    except (ValueError, RuntimeError, OSError) as error:
        raise MarketPreparationError(phase, error) from error


def _benchmark_bytes(root, digest):
    if not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest):
        raise ValueError("Market release requires a benchmark snapshot")
    return AddressedFileStore(root).read(
        root / "benchmarks" / f"{digest}.json", digest, max_byte_count=8 * 1024 * 1024,
    )


def _validate_complete(store, generation, benchmark):
    through = generation.data_through_session
    admission = store.open_admission(generation.manifest_sha256)
    indicator = store.published_indicator_reference(generation.manifest_sha256)
    readiness = generation.financial_research_readiness or {}
    if (
        admission.industry_observation_through_session != through
        or admission.financial_observation_through_session != through
        or admission.financial_research_readiness != "ready"
        or readiness.get("complete_through_session", through) != through
        or indicator is None
        or indicator["dataset_coverage"]["complete_through_session"] != through
        or indicator["dataset_coverage"]["readiness_status"] != "ready"
    ):
        raise ValueError("Market release requires complete financial, indicator and industry data")
    required = {day for day in generation.research_sessions if day >= BENCHMARK_START_SESSION}
    if benchmark.coverage_end_session != through or required.difference(benchmark.level_by_session):
        raise ValueError("Benchmark does not cover the market calendar")


def _receipt(outcome, ref, through):
    return {"outcome": outcome, "data_ref": ref, "published_through": through}


def _publish(root, metadata, through):
    receipt = _receipt("published", metadata["data_ref"], through)
    with locked_market_directory(root) as directory:
        try:
            commit_release(directory, metadata)
        except OSError as error:
            observed = read_current(root)
            if observed and observed["data_ref"] == metadata["data_ref"]:
                # The rename is visible. Keep the predecessor until the directory is synced.
                raise MarketCleanupPending(receipt, error) from error
            raise
    return receipt


def _finish_release(store, receipt, progress):
    if progress is not None and receipt["outcome"] == "published":
        progress({"event": "published", **receipt})
    try:
        current = read_current(store.root, required=True)
        if not current or current["data_ref"] != receipt["data_ref"]:
            raise ValueError("Published market catalog differs from its receipt")
        reclaim_market_files(store, current, progress=progress)
    except (ValueError, OSError, RuntimeError) as error:
        raise MarketCleanupPending(receipt, error) from error
    return receipt


def adopt_market(root: Path, data_ref: str, *, progress=None) -> dict:
    """Verify an explicitly selected, already materialized release as the initial catalog."""
    if not re.fullmatch(r"data_[0-9a-f]{64}", data_ref):
        raise ValueError("Adoption requires a content-addressed data_ref")
    root = root.resolve()
    with locked_market_directory(root / ".operator"):
        current = read_current(root)
        if current and current["data_ref"] != data_ref:
            raise ValueError("Adoption requires an empty catalog or the current release")
        retained = read_published_dataset(root, data_ref)
        store = MountedGenerationStore(root)
        generation = store.validate_generation(retained["generation_sha256"])
        if generation.industry_publication_coordinate is None:
            raise ValueError("Retained industry source is missing")
        store.validate_raw_industry_batch(generation.industry_publication_coordinate)
        body = _benchmark_bytes(root, retained["benchmark_sha256"])
        _validate_complete(store, generation, decode_snapshot(body))
        # Rebuild and check the expected metadata against existing files, including every page.
        metadata = mounted_metadata(store, generation.manifest_sha256, body, verify_existing=True)
        if metadata["data_ref"] != data_ref:
            raise ValueError("Retained release does not match the current catalog contract")
        through = generation.data_through_session
        if current:
            receipt = _receipt("no_change", data_ref, through)
        else:
            receipt = _publish(root, metadata, through)
        return _finish_release(store, receipt, progress)


def _prepare_update(store, target, as_of, previous, prior_benchmark, sources, clock):
    provider, financial_source, bootstrap_contract = sources
    root = store.root
    # Independent observations of the same trading day must see new vendor corrections.
    key = uuid4().hex
    with _preparing("market"):
        market = prepare_market(
            store, TushareDataSource(
                provider=provider, checkpoint_root=root / MARKET_SOURCE_RECEIPT_DIRECTORY
            ),
            as_of=as_of, base=previous, key=key, clock=clock,
            start_date=getattr(provider, "bootstrap_start_date", None),
        )
        if market.data_through_session != target.isoformat():
            raise ValueError(f"Market data has not reached requested session {target}")
    with _preparing("benchmark"):
        benchmark = prepare_benchmark(
            prior_benchmark, TushareBenchmarkSource(provider), market.research_sessions, clock
        )
    with _preparing("financial"):
        financial, _ = prepare_financial(
            store, market, key=key, clock=clock, source=financial_source,
            indicator_provider=TushareFinancialIndicatorProvider(provider),
            disclosure_source=TushareDisclosureSource(provider),
            select_window=getattr(provider, "select_financial_window", None),
            bootstrap_contract=bootstrap_contract,
        )
    with _preparing("industry"):
        if hasattr(provider, "select_industry_target"):
            provider.select_industry_target(target.isoformat())
        generation, _ = prepare_industry(
            store, financial, TushareIndustrySource(provider), clock
        )
    return generation, benchmark


def update_market(root: Path, through: date, open_sources, *, progress=None) -> dict:
    """Publish only complete inputs and reclaim everything superseded on this mount."""
    def clock():
        return datetime.now(UTC)

    sessions = exchange_sessions()
    last = bisect_right(sessions, through) - 1
    if last < 0 or through > sessions[-1] or through > clock().astimezone(_SHANGHAI).date():
        raise ValueError("Requested date is outside the completed market calendar")
    target = sessions[last]
    as_of = datetime.combine(target, time(16), _SHANGHAI)
    if as_of > clock():
        raise ValueError("Target session is still open for collection")
    root = root.resolve()
    store = MountedGenerationStore(root)
    # One writer owns preparation, publication and reclamation on this mount.
    with locked_market_directory(root / ".operator"):
        if not (root / CATALOG_FILE).exists():
            with locked_market_directory(root) as directory:
                initialize_for_update(directory, root)
        current = read_current(root, required=True)
        previous = current["generation_sha256"] if current else None
        if previous and store.inspect_root(previous).data_through_session > target.isoformat():
            raise ValueError("Requested session precedes the published release")
        prior_benchmark = (
            decode_snapshot(_benchmark_bytes(root, current["benchmark_sha256"]))
            if current else None
        )
        try:
            with open_sources() as sources:
                generation, benchmark = _prepare_update(
                    store, target, as_of, previous, prior_benchmark, sources, clock
                )
            digest = generation.manifest_sha256
            if previous:
                store.validate_refresh_candidate(digest, predecessor_manifest_sha256=previous)
            else:
                store.validate_generation(digest)
            _validate_complete(store, generation, benchmark)
            if (
                current and benchmark.levels == prior_benchmark.levels
                and current["catalog_ref"] == catalog_document()["catalog_ref"]
                and store.research_content_sha256(digest) == store.research_content_sha256(previous)
            ):
                receipt = _receipt("no_change", current["data_ref"], target.isoformat())
            else:
                body = encode_benchmark_snapshot(
                    benchmark.levels, published_at=datetime.fromisoformat(benchmark.published_at)
                )
                metadata = mounted_metadata(store, digest, body)
                receipt = _publish(root, metadata, target.isoformat())
        except MarketCleanupPending:
            raise
        except (ValueError, OSError, RuntimeError) as error:
            observed = read_current(root, required=True)
            if observed != current:
                raise ValueError("Market catalog changed during preparation") from error
            with _preparing("cleanup"):
                reclaim_market_files(store, observed, progress=progress)
            raise
        return _finish_release(store, receipt, progress)
