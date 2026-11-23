"""Collect and publish a complete dataset using a Gateway lease and private R2."""

import logging
from datetime import UTC, datetime

import httpx
from botocore.exceptions import BotoCoreError, ClientError

from thesistrace._memory import release_unused_memory
from thesistrace.adapters.tushare_benchmark import TushareBenchmarkSource
from thesistrace.adapters.tushare_data import TushareDataSource
from thesistrace.adapters.tushare_disclosures import TushareDisclosureSource
from thesistrace.adapters.tushare_financial_indicator import TushareFinancialIndicatorProvider
from thesistrace.adapters.tushare_industry import TushareIndustrySource
from thesistrace.benchmark.snapshot import encode_benchmark_snapshot
from thesistrace.data.cloud_financial import prepare_financial
from thesistrace.data.cloud_publication import put_immutable, restore_dataset, stage_dataset
from thesistrace.data.cloud_refresh import prepare_benchmark, prepare_industry, prepare_market
from thesistrace.data.daily_basic_evidence import MARKET_SOURCE_RECEIPT_DIRECTORY
from thesistrace.data.financial_candidate import FinancialCandidateError
from thesistrace.data.financial_collection import FinancialCollectionError
from thesistrace.data.generation_store import GenerationStoreError, MountedGenerationStore
from thesistrace.data.industry_source import IndustrySourceError
from thesistrace.data.source import DataSourceError, RawSourceError
from thesistrace.entrypoints.cloud_node import LeaseLost, active_lease, node_clients


def run_dataset_claim(gateway, s3, bucket, cache, provider, financial_source, bootstrap_contract):
    response = gateway.post("/internal/compute/datasets/claim")
    response.raise_for_status()
    if response.status_code == 204:
        return False
    claim = response.json()
    base = "/internal/compute/datasets/leases/" + claim["lease_id"]
    store = MountedGenerationStore(cache)
    as_of = datetime.fromisoformat(claim["as_of"])
    key = claim["idempotency_key"]

    def clock():
        return datetime.now(UTC)

    def read(key):
        with s3.get_object(Bucket=bucket, Key=key)["Body"] as stream:
            return stream.read()

    with active_lease(gateway, base) as check:

        def progress(phase, status, through, **counts):
            check()
            gateway.post(
                base + "/progress",
                json={
                    "phase": phase,
                    "status": status,
                    "observation_through_session": through,
                    "counts": counts,
                },
            ).raise_for_status()

        try:
            previous, benchmark = restore_dataset(store, claim, read, check)
            progress("market", "running", as_of.date().isoformat())
            market = prepare_market(
                store,
                TushareDataSource(
                    provider=provider, checkpoint_root=cache / MARKET_SOURCE_RECEIPT_DIRECTORY
                ),
                as_of=as_of,
                base=previous,
                start_date=getattr(provider, "bootstrap_start_date", None),
                key=key,
                clock=clock,
                check=check,
            )
            through = market.data_through_session
            progress("market", "succeeded", through, sessions=len(market.research_sessions))
            progress("benchmark", "running", through)
            benchmark = prepare_benchmark(
                benchmark, TushareBenchmarkSource(provider), market.research_sessions, clock
            )
            progress("benchmark", "succeeded", through, sessions=len(benchmark.levels))
            progress("financial", "running", through)
            financial, counts = prepare_financial(
                store,
                market,
                key=key,
                clock=clock,
                source=financial_source,
                indicator_provider=TushareFinancialIndicatorProvider(provider),
                disclosure_source=TushareDisclosureSource(provider),
                check=check,
                select_window=getattr(provider, "select_financial_window", None),
                bootstrap_contract=bootstrap_contract,
            )
            progress("financial", "succeeded", through, **counts)
            progress("industry", "running", through)
            if hasattr(provider, "select_industry_target"):
                provider.select_industry_target(through)
            generation, memberships = prepare_industry(
                store, financial, TushareIndustrySource(provider), clock, check
            )
            progress("industry", "succeeded", through, memberships=memberships)
            benchmark_body = encode_benchmark_snapshot(
                benchmark.levels, published_at=datetime.fromisoformat(benchmark.published_at)
            )
            receipt = stage_dataset(
                store,
                generation.manifest_sha256,
                benchmark_body,
                claim["lease_id"],
                lambda path, body, digest: put_immutable(s3, bucket, path, body, digest),
                check,
                industry_source_sha256=generation.industry_publication_coordinate,
            )
            for index in range(receipt["page_count"]):
                check()
                gateway.post(
                    base + "/verify-page",
                    json={"index": index, "release_sha256": receipt["release_sha256"]},
                ).raise_for_status()
            check()
            gateway.post(base + "/publish").raise_for_status()
        except (
            ValueError,
            DataSourceError,
            RawSourceError,
            GenerationStoreError,
            FinancialCandidateError,
            FinancialCollectionError,
            IndustrySourceError,
        ) as error:
            check()
            logging.warning("Dataset update %s failed (%s)", key, type(error).__name__)
            gateway.post(base + "/fail").raise_for_status()
            raise
    return True


def run_dataset_worker(*, once, stop, provider, financial_source, bootstrap_contract=None):
    with node_clients() as (gateway, s3, bucket, cache):
        while not stop.is_set():
            failed = False
            try:
                worked = run_dataset_claim(
                    gateway, s3, bucket, cache, provider, financial_source, bootstrap_contract
                )
            except (
                ValueError,
                DataSourceError,
                RawSourceError,
                GenerationStoreError,
                FinancialCandidateError,
                FinancialCollectionError,
                IndustrySourceError,
                httpx.HTTPError,
                BotoCoreError,
                ClientError,
                LeaseLost,
            ) as error:
                if once:
                    raise
                logging.warning("Dataset poll deferred (%s)", type(error).__name__)
                worked = False
                failed = True
            if worked or failed:
                release_unused_memory()
            if once:
                return {"status": "processed" if worked else "idle"}
            if not worked:
                stop.wait(5)
    return {"status": "stopped"}
