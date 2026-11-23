"""Contabo's authenticated research worker. Only Gateway may publish a result."""

import json
import logging
import os
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path
from threading import Event, Thread
from time import sleep

import boto3
import httpx
from botocore.exceptions import BotoCoreError, ClientError

from thesistrace.data.generation_store import GenerationStoreError
from thesistrace.data.r2_generation import R2GenerationStore
from thesistrace.publication.serialization import canonical_json_bytes
from thesistrace.research_kernel.factor import FactorDataError
from thesistrace.research_run.cloud_factor import calculate_factor, stage_factor


class LeaseLost(RuntimeError):
    pass


def run_claim(gateway: httpx.Client, s3, bucket: str, cache: Path) -> bool:
    response = gateway.post("/internal/compute/claim")
    response.raise_for_status()
    if response.status_code == 204:
        return False
    claim = response.json()
    base = "/internal/compute/experiments/{experiment_id}/leases/{lease_id}".format(**claim)
    finished, lost = Event(), Event()

    def check():
        if lost.is_set():
            raise LeaseLost("Gateway lease is no longer valid")

    def heartbeat():
        while not finished.wait(30):
            try:
                gateway.post(base + "/renew").raise_for_status()
            except httpx.HTTPError:
                lost.set()
                return

    def download(key, output):
        check()
        s3.download_fileobj(bucket, key, output)

    def write(key: str, value: dict) -> dict:
        check()
        body = canonical_json_bytes(value)
        result = s3.put_object(
            Bucket=bucket, Key=key, Body=body, ContentType="application/json", IfNoneMatch="*"
        )
        return {"bytes": len(body), "etag": result["ETag"].strip('"')}

    renew = Thread(target=heartbeat, daemon=True)
    renew.start()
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
    finally:
        finished.set()
        renew.join()
    return True


def run_factor_worker(*, once: bool) -> None:
    cache = Path(os.environ["THESISTRACE_DATA_MOUNT"])
    cache.mkdir(parents=True, exist_ok=True)
    with (
        httpx.Client(
            base_url=os.environ["THESISTRACE_INTERNAL_API_ORIGIN"],
            headers={"Authorization": "Bearer " + os.environ["THESISTRACE_COMPUTE_TOKEN"]},
            timeout=30,
        ) as gateway,
        closing(
            boto3.client(
                "s3",
                endpoint_url=os.environ["THESISTRACE_S3_ENDPOINT_URL"],
                region_name=os.environ.get("THESISTRACE_S3_REGION", "auto"),
                aws_access_key_id=os.environ["THESISTRACE_S3_ACCESS_KEY_ID"],
                aws_secret_access_key=os.environ["THESISTRACE_S3_SECRET_ACCESS_KEY"],
            )
        ) as s3,
    ):
        while True:
            try:
                worked = run_claim(gateway, s3, os.environ["THESISTRACE_S3_BUCKET"], cache)
            except (httpx.HTTPError, BotoCoreError, ClientError, LeaseLost) as error:
                if once:
                    raise
                logging.warning("Compute poll deferred (%s)", type(error).__name__)
                worked = False
            if once:
                return
            if not worked:
                sleep(5)
