"""The committed, newest-first list of releases on a single market-data mount."""

import fcntl
import hashlib
import json
import os
import re
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path

from thesistrace.data.generation_files import replace_document
from thesistrace.publication.serialization import canonical_json_bytes

CATALOG_FILE = "market-catalog.json"
_CHECKSUMS = (
    "generation_sha256", "benchmark_sha256", "admission_sha256", "catalog_sha256",
    "forward_coverage_sha256", "settlement_sha256", "membership_sha256",
)


def read_versions(root: Path) -> list[dict]:
    try:
        document = json.loads((root / CATALOG_FILE).read_bytes())
    except FileNotFoundError:
        return []
    if not isinstance(document, dict) or not isinstance(document.get("versions"), list):
        raise ValueError("Invalid market catalog")
    versions = document["versions"]
    seen = set()
    previous_time = None
    for row in versions:
        if not isinstance(row, dict) or not all(
            isinstance(row.get(key), str) and re.fullmatch("[0-9a-f]{64}", row[key])
            for key in _CHECKSUMS
        ) or not isinstance(row.get("catalog_ref"), str) or not row["catalog_ref"]:
            raise ValueError("Invalid market release")
        identity = {key: row[key] for key in (
            "generation_sha256", "benchmark_sha256", "catalog_ref",
        )}
        ref = "data_" + hashlib.sha256(canonical_json_bytes(identity)).hexdigest()
        if (
            row.get("data_ref") != ref or row.get("manifest_key") != f"data/versions/{ref}.json"
            or ref in seen or not isinstance(row.get("published_at"), str)
        ):
            raise ValueError("Invalid market release identity")
        stamp = datetime.fromisoformat(row["published_at"])
        if stamp.tzinfo is None or (previous_time is not None and stamp >= previous_time):
            raise ValueError("Invalid market publication order")
        previous_time = stamp
        seen.add(ref)
    return versions


@contextmanager
def locked_market_directory(root: Path, *, shared=False):
    root.mkdir(parents=True, exist_ok=True)
    fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        # flock is tied to the open description and is released on process exit.
        fcntl.flock(fd, fcntl.LOCK_SH if shared else fcntl.LOCK_EX)
        yield fd
    finally:
        os.close(fd)


def initialize_for_update(directory_fd: int, root: Path) -> None:
    if (root / CATALOG_FILE).exists():
        return
    if (root / "HEAD.json").exists() or next((root / "versions").glob("*.json"), None):
        raise ValueError(
            "Retained market data found. Run adopt --data-ref with its published reference"
        )
    # Mark an empty, owned catalog before staging. After interruption the first update may retry
    # even if it left version documents on disk which were never committed.
    replace_document(directory_fd, CATALOG_FILE, canonical_json_bytes({"versions": []}))


def commit_release(directory_fd: int, versions: list[dict], metadata: dict) -> None:
    stamp = datetime.now(UTC)
    if versions:
        last_stamp = datetime.fromisoformat(versions[0]["published_at"])
        stamp = max(stamp, last_stamp + timedelta(microseconds=1))
    if any(row["data_ref"] == metadata["data_ref"] for row in versions):
        raise ValueError("Market release was already committed")
    row = {
        **metadata,
        "manifest_key": f"data/versions/{metadata['data_ref']}.json",
        "published_at": stamp.isoformat(timespec="microseconds").replace("+00:00", "Z"),
    }
    content = canonical_json_bytes({"versions": [row, *versions]})
    replace_document(directory_fd, CATALOG_FILE, content)
