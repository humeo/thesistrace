"""The single published release on the market-data mount."""

import fcntl
import hashlib
import json
import os
import re
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path

from thesistrace.data.generation_files import replace_document
from thesistrace.publication.serialization import canonical_json_bytes

CATALOG_FILE = "market-catalog.json"
_CHECKSUMS = (
    "generation_sha256", "benchmark_sha256", "admission_sha256", "catalog_sha256",
    "forward_coverage_sha256", "settlement_sha256", "membership_sha256",
)


def read_current(root: Path, *, required: bool = False) -> dict | None:
    try:
        document = json.loads((root / CATALOG_FILE).read_bytes())
    except FileNotFoundError:
        if required:
            raise
        return None
    if not isinstance(document, dict) or set(document) != {"current"}:
        raise ValueError("Invalid market catalog")
    row = document["current"]
    if row is None:
        return None
    if not isinstance(row, dict) or not all(
        isinstance(row.get(key), str) and re.fullmatch("[0-9a-f]{64}", row[key])
        for key in _CHECKSUMS
    ) or not isinstance(row.get("catalog_ref"), str) or not re.fullmatch(
        r"[A-Za-z0-9][A-Za-z0-9._~-]{0,127}", row["catalog_ref"]
    ):
        raise ValueError("Invalid market release")
    identity = {key: row[key] for key in ("generation_sha256", "benchmark_sha256", "catalog_ref")}
    ref = "data_" + hashlib.sha256(canonical_json_bytes(identity)).hexdigest()
    if (
        row.get("data_ref") != ref or row.get("manifest_key") != f"data/versions/{ref}.json"
        or not isinstance(row.get("published_at"), str)
        or datetime.fromisoformat(row["published_at"]).tzinfo is None
    ):
        raise ValueError("Invalid market release identity")
    return row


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
    # An unregistered volume can contain provider originals even without a version file.
    owned = (".operator", "versions", "manifests", "objects", "financial", "industry",
             "benchmarks", "catalogs", "settlement", "membership", "forward-coverage")
    if (root / "HEAD.json").exists() or any(next((root / name).glob("*"), None) for name in owned):
        raise ValueError(
            "Retained market data found. Run adopt --data-ref with its published reference"
        )
    # Mark an empty, owned catalog before staging. After interruption the first update may retry
    # even if it left version documents on disk which were never committed.
    replace_document(directory_fd, CATALOG_FILE, canonical_json_bytes({"current": None}))


def commit_release(directory_fd: int, metadata: dict) -> None:
    row = {
        **metadata,
        "manifest_key": f"data/versions/{metadata['data_ref']}.json",
        "published_at": datetime.now(UTC).isoformat(timespec="microseconds"),
    }
    replace_document(directory_fd, CATALOG_FILE, canonical_json_bytes({"current": row}))
