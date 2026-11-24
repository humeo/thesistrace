"""Publish retained Contabo inputs into an empty Cloudflare Dataset Head."""

import argparse
import json
from datetime import datetime, time
from functools import partial
from hashlib import sha256
from pathlib import Path
from zoneinfo import ZoneInfo

from thesistrace.adapters.tushare_industry import normalize_primary_classification
from thesistrace.benchmark import snapshot as index_contract
from thesistrace.data.generation_store import GenerationFileRef
from thesistrace.data.head_store import DatasetHeadError, MountedDatasetHeadStore
from thesistrace.entrypoints.cloud_dataset_worker import run_dataset_claim
from thesistrace.entrypoints.cloud_node import data_mount, gateway_client


def convert_benchmark(body, expected_sha256, sessions):
    if sha256(body).hexdigest() != expected_sha256:
        raise ValueError("Retained benchmark differs from the pinned Head")
    document = json.loads(body)
    if not isinstance(document, dict):
        raise ValueError("Expected the retained CSI 300 opening snapshot")
    if (
        document.get("format") != index_contract.BENCHMARK_SNAPSHOT_FORMAT
        or type(document.get("version")) is not int
        or document["version"] != 1
        or document.get("contract_version") != "tushare-csi300-price-index-open-v1"
        or document.get("benchmark") != {
            "id": index_contract.BENCHMARK_ID,
            "display_name": index_contract.BENCHMARK_DISPLAY_NAME,
            "ts_code": index_contract.BENCHMARK_TS_CODE,
            "kind": index_contract.BENCHMARK_KIND,
            "coordinate": index_contract.BENCHMARK_COORDINATE,
        }
        or document.get("source") != {
            "provider": index_contract.BENCHMARK_SOURCE_PROVIDER,
            "api_name": index_contract.BENCHMARK_SOURCE_API_NAME,
            "field": index_contract.BENCHMARK_SOURCE_FIELD,
        }
    ):
        raise ValueError("Expected the retained CSI 300 opening snapshot")
    try:
        levels = tuple(
            index_contract.BenchmarkLevel(row["session"], row["open_level"])
            for row in document["levels"]
            if row["session"] <= sessions[-1]
        )
        published_at = datetime.fromisoformat(document["published_at"])
    except (KeyError, TypeError) as error:
        raise ValueError("Retained benchmark fields are missing or invalid") from error
    covered = {level.session for level in levels}
    if not levels or levels[-1].session != sessions[-1] or not covered.issuperset(sessions):
        raise ValueError("Retained benchmark does not cover the pinned research calendar")
    return index_contract.encode_benchmark_snapshot(levels, published_at=published_at)


def prepare_retained(
    generation_sha256, industry_sha256, benchmark_path, benchmark_sha256,
    store, claim, progress, check,
):
    heads = MountedDatasetHeadStore(store.root)
    try:
        pointer = heads.current_pointer()
        if claim["base_ref"] is not None or pointer is None or (
            pointer.generation_manifest_sha256 != generation_sha256
            or pointer.benchmark_snapshot_sha256 != benchmark_sha256
        ):
            raise ValueError(
                "Initial import requires an empty destination and the pinned source Head"
            )
        source = heads.resolve_descriptor(pointer)
        benchmark_body = benchmark_path.read_bytes()
    except (DatasetHeadError, OSError) as error:
        raise ValueError("Could not read the retained Head or benchmark snapshot") from error
    through = source.data_through_session
    as_of = datetime.fromisoformat(claim["as_of"]).astimezone(ZoneInfo("Asia/Shanghai"))
    if as_of.date().isoformat() != through or as_of.time() < time(15):
        raise ValueError("Initial import request must target the retained closing session")
    if store.published_indicator_reference(generation_sha256) is None:
        raise ValueError("Retained financial indicator family is missing")
    benchmark = convert_benchmark(benchmark_body, benchmark_sha256, source.research_sessions)
    check()
    industry = next(
        (family for family in source.families if family.family_id == "equity.industry_membership"),
        None,
    )
    if industry is None or industry.dataset_coverage["end"] != through:
        raise ValueError("Retained industry family does not cover the closing session")
    _, body = store.read_file(GenerationFileRef("raw_industry", industry_sha256))
    snapshot = json.loads(body)
    if not isinstance(snapshot, dict) or (
        snapshot.get("source_contract_version") != "tushare-industry-v1"
        or not isinstance(snapshot.get("memberships"), list)
        or any(not isinstance(row, dict) for row in snapshot["memberships"])
    ):
        raise ValueError("Unexpected retained industry source contract")
    identities = store.read_historical_ordinary_a_share_lifecycles(generation_sha256)
    codes = {item.ts_code for item in identities}
    rows = normalize_primary_classification(snapshot["memberships"], allowed_codes=codes)
    candidate = store.materialize_industry_candidate(
        generation_sha256, rows, observation_through_session=through
    )
    if candidate.manifest_sha256 != industry.manifest_sha256:
        raise ValueError("Retained industry source does not reproduce the published family")
    check()
    generation = store.compose_industry_candidate(
        generation_sha256, candidate.manifest_sha256,
        prepared_at=datetime.fromisoformat(pointer.prepared_at),
        publication_coordinate=industry_sha256,
    )
    admission = store.open_admission(generation.manifest_sha256)
    if admission.financial_observation_through_session != through:
        raise ValueError("Retained financial family does not cover the closing session")
    for phase in ("market", "benchmark", "financial", "industry"):
        progress(phase, "succeeded", through)
    return generation, benchmark, source.manifest_sha256


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--request-key", required=True)
    parser.add_argument("--generation-sha256", required=True)
    parser.add_argument("--industry-source-sha256", required=True)
    parser.add_argument("--benchmark-file", type=Path, required=True)
    parser.add_argument("--benchmark-sha256", required=True)
    args = parser.parse_args()
    prepare = partial(
        prepare_retained, args.generation_sha256, args.industry_source_sha256,
        args.benchmark_file, args.benchmark_sha256,
    )
    with gateway_client() as gateway:
        published = run_dataset_claim(
            gateway, data_mount(), prepare, initial_import_key=args.request_key
        )
    if not published:
        parser.exit(1, "No initial import lease was issued for this request.\n")


if __name__ == "__main__":
    main()
