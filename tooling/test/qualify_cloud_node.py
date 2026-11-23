"""Measure one qualification node from inside its release container."""

import argparse
import json
import os
from datetime import UTC, datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from time import perf_counter_ns

from thesistrace.data.generation_store import GenerationFileRef
from thesistrace.data.r2_generation import R2GenerationStore
from thesistrace.entrypoints.cloud_factor_worker import run_claim
from thesistrace.entrypoints.cloud_node import node_clients


def measure_claim(gateway, s3, bucket, cache):
    samples = []
    identity = {}

    def begin(request):
        request.extensions["measurement_start_ns"] = perf_counter_ns()

    def finish(response):
        response.read()
        request = response.request
        phase = request.url.path.rsplit("/", 1)[-1]
        samples.append(
            {
                "phase": phase,
                "http": response.status_code,
                "ms": (perf_counter_ns() - request.extensions["measurement_start_ns"]) / 1e6,
            }
        )
        if phase == "claim" and response.status_code == 200:
            receipt = response.json()
            resource = "forward" if "advance_id" in receipt else "experiments"
            task = receipt.get("advance_id") or receipt["experiment_id"]
            identity.update(task=task, lease=receipt["lease_id"])
            # Measure one acknowledged lease renewal even for a very short calculation.
            gateway.post(
                f"/internal/compute/{resource}/{task}/leases/{receipt['lease_id']}/renew"
            ).raise_for_status()
        if phase == "publish" and response.is_success:
            identity["result_ref"] = response.json()["result_ref"]

    gateway.event_hooks["request"].append(begin)
    gateway.event_hooks["response"].append(finish)
    worked = run_claim(gateway, s3, bucket, cache)
    if worked and "result_ref" not in identity:
        raise ValueError("The claimed calculation did not publish a report")
    return {"status": "published" if worked else "idle", **identity, "requests": samples}


def measure_cache(s3, bucket, cache, digest):
    downloads = 0

    def download(key, output):
        nonlocal downloads
        s3.download_fileobj(bucket, key, output)
        downloads += 1

    reference = GenerationFileRef("object", digest)
    samples = []
    # The original node cache remains available to concurrent research work.
    with TemporaryDirectory(dir=cache) as directory:
        for phase, expected in [("r2_cold", 1), ("ssd_hit", 0)]:
            before = downloads
            store = R2GenerationStore(Path(directory), download)
            start = perf_counter_ns()
            _, content = store.read_file(reference)
            elapsed = (perf_counter_ns() - start) / 1e6
            if downloads - before != expected:
                raise RuntimeError("Unexpected number of R2 downloads")
            samples.append(
                {"phase": phase, "ms": elapsed, "bytes": len(content), "downloads": expected}
            )
            del content
    return {"object_sha256": digest, "reads": samples}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="measure", required=True)
    commands.add_parser("claim")
    commands.add_parser("cache").add_argument("object_sha256")
    args = parser.parse_args()
    if (
        os.environ.get("THESISTRACE_INTERNAL_API_ORIGIN") != "https://qualification.thesistrace.com"
        or os.environ.get("THESISTRACE_S3_BUCKET") != "thesistrace-qualification-research"
    ):
        parser.error("Select the qualification gateway and research bucket")
    started = datetime.now(UTC).isoformat()
    with node_clients() as (gateway, s3, bucket, cache):
        result = (
            measure_claim(gateway, s3, bucket, cache)
            if args.measure == "claim"
            else measure_cache(s3, bucket, cache, args.object_sha256)
        )
    print(json.dumps({"start_utc": started, "end_utc": datetime.now(UTC).isoformat(), **result}))


if __name__ == "__main__":
    main()
