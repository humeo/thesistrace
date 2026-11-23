"""Contabo's authenticated research worker. Only Gateway may publish a result."""

import json
import logging
from datetime import UTC, datetime
from pathlib import Path
from time import sleep

import httpx
from botocore.exceptions import BotoCoreError, ClientError

from thesistrace.data.generation_store import GenerationStoreError
from thesistrace.data.r2_generation import R2GenerationStore
from thesistrace.entrypoints.cloud_node import LeaseLost, active_lease, node_clients
from thesistrace.publication.serialization import canonical_json_bytes
from thesistrace.research_kernel.factor import FactorDataError
from thesistrace.research_run.cloud_factor import calculate_factor, stage_factor


def run_claim(gateway: httpx.Client, s3, bucket: str, cache: Path) -> bool:
    response = gateway.post("/internal/compute/claim")
    response.raise_for_status()
    if response.status_code == 204:
        return False
    claim = response.json()
    base = "/internal/compute/experiments/{experiment_id}/leases/{lease_id}".format(**claim)
    with active_lease(gateway, base) as check:

        def download(key, output):
            check()
            s3.download_fileobj(bucket, key, output)

        def write(key: str, value) -> dict:
            check()
            if isinstance(value, dict):
                body = canonical_json_bytes(value)
                size = len(body)
            else:
                size = value.seek(0, 2)
                value.seek(0)
                body = value
            result = s3.put_object(
                Bucket=bucket, Key=key, Body=body, ContentType="application/json", IfNoneMatch="*"
            )
            return {"bytes": size, "etag": result["ETag"].strip('"')}

        try:
            obj = s3.get_object(Bucket=bucket, Key=claim["frozen"]["data_manifest_key"])
            with obj["Body"] as stream:
                dataset = json.load(stream)
            store = R2GenerationStore(cache, download)
            result = calculate_factor(store, dataset, claim["frozen"], check)
            stage_factor(claim, result, datetime.now(UTC), write)
            check()
            gateway.post(base + "/publish").raise_for_status()
        except (ValueError, ArithmeticError, GenerationStoreError, FactorDataError):
            check()
            logging.exception("Factor calculation failed for %s", claim["experiment_id"])
            gateway.post(base + "/fail").raise_for_status()
    return True


def run_factor_worker(*, once: bool) -> None:
    with node_clients() as (gateway, s3, bucket, cache):
        while True:
            try:
                worked = run_claim(gateway, s3, bucket, cache)
            except (httpx.HTTPError, BotoCoreError, ClientError, LeaseLost) as error:
                if once:
                    raise
                logging.warning("Compute poll deferred (%s)", type(error).__name__)
                worked = False
            if once:
                return
            if not worked:
                sleep(5)
