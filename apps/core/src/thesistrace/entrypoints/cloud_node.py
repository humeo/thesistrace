"""Authenticated access and lease renewal shared by all Contabo node roles."""

import os
from contextlib import closing, contextmanager
from pathlib import Path
from threading import Event, Thread

import boto3
import httpx


class LeaseLost(RuntimeError):
    pass


@contextmanager
def active_lease(gateway, base):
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

    renew = Thread(target=heartbeat, daemon=True)
    renew.start()
    try:
        yield check
    finally:
        finished.set()
        renew.join()


@contextmanager
def node_storage():
    cache = Path(os.environ["THESISTRACE_DATA_MOUNT"])
    cache.mkdir(parents=True, exist_ok=True)
    with closing(
        boto3.client(
            "s3",
            endpoint_url=os.environ["THESISTRACE_S3_ENDPOINT_URL"],
            region_name=os.environ.get("THESISTRACE_S3_REGION", "auto"),
            aws_access_key_id=os.environ["THESISTRACE_S3_ACCESS_KEY_ID"],
            aws_secret_access_key=os.environ["THESISTRACE_S3_SECRET_ACCESS_KEY"],
        )
    ) as s3:
        yield s3, os.environ["THESISTRACE_S3_BUCKET"], cache


def data_mount() -> Path:
    return Path(os.environ["THESISTRACE_DATA_MOUNT"])


def gateway_client():
    heartbeat_file = os.environ.get("THESISTRACE_COMPUTE_HEARTBEAT")
    hooks = {}
    if heartbeat_file:
        heartbeat = Path(heartbeat_file)
        heartbeat.unlink(missing_ok=True)

        def record_poll(response: httpx.Response) -> None:
            if response.is_success and response.request.url.path.endswith(("/claim", "/renew")):
                heartbeat.touch()

        hooks["response"] = [record_poll]
    return httpx.Client(
        base_url=os.environ["THESISTRACE_INTERNAL_API_ORIGIN"],
        headers={"Authorization": "Bearer " + os.environ["THESISTRACE_COMPUTE_TOKEN"]},
        timeout=30,
        event_hooks=hooks,
    )


@contextmanager
def node_clients():
    with gateway_client() as gateway, node_storage() as (s3, bucket, cache):
        yield gateway, s3, bucket, cache
