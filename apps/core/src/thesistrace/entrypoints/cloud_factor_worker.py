"""Contabo's authenticated research worker. Only Gateway may publish a result."""

import json
import logging
from contextlib import ExitStack
from datetime import UTC, datetime
from pathlib import Path
from time import sleep

import httpx
from botocore.exceptions import BotoCoreError, ClientError

from thesistrace.data.generation_store import GenerationStoreError, MountedGenerationStore
from thesistrace.data.market_catalog import locked_market_directory, read_current
from thesistrace.data.published_dataset import pinned_published_dataset
from thesistrace.entrypoints.cloud_node import LeaseLost, active_lease, node_clients
from thesistrace.publication.serialization import canonical_json_bytes
from thesistrace.research_kernel.factor import FactorDataError
from thesistrace.research_run.cloud_factor import calculate_factor, stage_factor
from thesistrace.research_run.cloud_portfolio import run_portfolio
from thesistrace.research_run.execution import (
    ResearchExecutionError,
    ResearchExecutionInsufficientWarmup,
    ResearchExecutionResourceExhausted,
)
from thesistrace.research_series import OpenTimeUnverifiable


def failure_reason(error: Exception) -> str:
    if isinstance(error, OpenTimeUnverifiable):
        return "OPEN_TIME_UNVERIFIABLE"
    if isinstance(error, (GenerationStoreError, json.JSONDecodeError)):
        return "SNAPSHOT_INVALID"
    if isinstance(error, FactorDataError):
        return "FACTOR_DATA_INVALID"
    if isinstance(error, ResearchExecutionInsufficientWarmup):
        return "INSUFFICIENT_WARMUP"
    if isinstance(error, ResearchExecutionResourceExhausted):
        return "RESOURCE_EXHAUSTED"
    if isinstance(error, ArithmeticError):
        return "CALCULATION_ARITHMETIC"
    return "CALCULATION_FAILED"


def run_claim(gateway: httpx.Client, s3, bucket: str, data_mount: Path) -> bool:
    with ExitStack() as attempt:
        with locked_market_directory(data_mount, shared=True):
            response = gateway.post("/internal/compute/claim")
            response.raise_for_status()
            if response.status_code == 204:
                return False
            claim = response.json()
            task_id = claim.get("advance_id") or claim["experiment_id"]
            resource = "forward" if "advance_id" in claim else "experiments"
            base = f"/internal/compute/{resource}/{task_id}/leases/{claim['lease_id']}"
            check = attempt.enter_context(active_lease(gateway, base))
            try:
                current = read_current(data_mount, required=True)
                ref = claim["frozen"]["run"]["data_ref"]
                if not current or current["data_ref"] != ref:
                    raise GenerationStoreError("Claim and mounted market release differ")
                dataset = attempt.enter_context(pinned_published_dataset(
                    data_mount, ref, expected_sha256=current["admission_sha256"]
                ))
            except (OSError, ValueError, GenerationStoreError):
                logging.exception("Could not open market inputs for %s", task_id)
                dataset = None

        if dataset is None:
            check()
            gateway.post(base + "/fail", json={"reason": "SNAPSHOT_INVALID"}).raise_for_status()
            return True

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

            def read(key, etag=None):
                check()
                obj = s3.get_object(Bucket=bucket, Key=key, **({"IfMatch": etag} if etag else {}))
                if etag and obj["ETag"].strip('"') != etag:
                    raise ValueError("Source account file differs from its publication")
                with obj["Body"] as stream:
                    return stream.read()

            check()
            store = MountedGenerationStore(data_mount)
            if claim["frozen"]["plan"]["task"]["kind"] == "strategy_backtest":
                run_portfolio(claim, store, dataset, read, write, check)
            else:
                result = calculate_factor(store, dataset, claim["frozen"], check)
                stage_factor(claim, result, datetime.now(UTC), write)
            check()
            gateway.post(base + "/publish").raise_for_status()
        except (
            ValueError,
            ArithmeticError,
            ResearchExecutionError,
            GenerationStoreError,
            FactorDataError,
            OpenTimeUnverifiable,
        ) as error:
            check()
            logging.exception("Research calculation failed for %s", task_id)
            gateway.post(base + "/fail", json={"reason": failure_reason(error)}).raise_for_status()
    return True


def run_factor_worker(*, once: bool) -> None:
    with node_clients() as (gateway, s3, bucket, data_mount):
        while True:
            try:
                worked = run_claim(gateway, s3, bucket, data_mount)
            except (httpx.HTTPError, BotoCoreError, ClientError, LeaseLost) as error:
                if once:
                    raise
                logging.warning("Compute poll deferred (%s)", type(error).__name__)
                worked = False
            if once:
                return
            if not worked:
                sleep(5)
