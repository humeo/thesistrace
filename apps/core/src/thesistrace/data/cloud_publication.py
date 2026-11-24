"""Prepare immutable dataset publication metadata and offline restore packages."""

import base64
import hashlib
import json
import re
from collections.abc import Callable
from datetime import date
from itertools import batched

from botocore.exceptions import ClientError

from thesistrace.benchmark.snapshot import decode_snapshot
from thesistrace.data.daily_basic_evidence import (
    MARKET_SOURCE_RECEIPT_DIRECTORY,
    DailyBasicCheckpoint,
)
from thesistrace.data.exchange_calendar import exchange_sessions, previous_exchange_session
from thesistrace.data.generation_files import AddressedFileError, AddressedFileStore
from thesistrace.data.generation_store import GenerationFileRef, MountedGenerationStore
from thesistrace.publication.serialization import canonical_json_bytes
from thesistrace.research_authoring.edge_catalog import admission_manifest, catalog_document
from thesistrace.research_definition import RESEARCH_UNIVERSES


def stage_dataset(
    generations: MountedGenerationStore,
    generation: str,
    benchmark: bytes | None,
    lease: str,
    put: Callable[[str, bytes, str], None],
    check: Callable[[], None],
    *,
    industry_source_sha256: str | None = None,
    retained_ref: str | None = None,
) -> dict:
    """Build the full inventory for an offline archive or a recorded test fixture."""
    metadata = _stage_metadata(generations, generation, benchmark, put, check, retained_ref)
    metadata["pages"] = stage_inventory(
        generations, generation, benchmark, lease, put, check,
        industry_source_sha256=industry_source_sha256,
    )
    return _stage_receipt(metadata, lease, put, check)


def stage_mounted_dataset(generations, generation, benchmark, lease, check):
    """Publish metadata beside the existing data files without copying the generation."""
    files = AddressedFileStore(generations.root)

    def put(key, content, digest):
        files.store(generations.root / key.removeprefix("data/"), digest, content)

    if benchmark is not None:
        digest = hashlib.sha256(benchmark).hexdigest()
        check()
        put(f"data/benchmarks/{digest}.json", benchmark, digest)
    metadata = _stage_metadata(generations, generation, benchmark, put, check, None)
    return _stage_receipt(metadata, lease, put, check)


def _stage_metadata(generations, generation, benchmark, put, check, retained_ref):
    catalog = catalog_document()
    benchmark_hash = hashlib.sha256(benchmark).hexdigest() if benchmark is not None else None
    identity = {
        "generation_sha256": generation,
        "benchmark_sha256": benchmark_hash,
        "catalog_ref": catalog["catalog_ref"],
    }
    if retained_ref is not None and not re.fullmatch(r"[0-9a-f]{64}", retained_ref):
        raise ValueError("A retained publication must carry the original 0018 snapshot reference")
    data_ref = retained_ref or "data_" + hashlib.sha256(canonical_json_bytes(identity)).hexdigest()
    admission = admission_manifest(data_ref, generations.open_admission(generation))
    admission["benchmark_sha256"] = benchmark_hash
    stage_settlement_coverage(generations, generation, put, check)
    stage_membership_coverage(generations, generation, put, check)
    forward_digest = stage_forward_coverage(generations, generation, put, check)

    return {
        **identity,
        "data_ref": data_ref,
        "forward_coverage_sha256": forward_digest,
        "admission_sha256": write_json(f"data/versions/{data_ref}.json", admission, put, check),
        "catalog_sha256": write_json(
            f"data/catalogs/{catalog['catalog_ref']}.json", catalog, put, check
        ),
    }


def _stage_receipt(release, lease, put, check):
    return {
        "release_sha256": write_json(f"data-refresh/{lease}/release.json", release, put, check),
        "data_ref": release["data_ref"],
    }


def write_json(key, document, put, check):
    content = canonical_json_bytes(document)
    digest = hashlib.sha256(content).hexdigest()
    check()
    put(key, content, digest)
    return digest


def stage_membership_coverage(store, generation, put, check):
    """Share immutable membership pages between snapshots and read one page per fixed asset."""
    pages = {}
    for asset, spans in store.universe_membership_intervals(generation).items():
        prefix = hashlib.sha256(asset.encode()).hexdigest()[:2]
        pages.setdefault(prefix, {})[asset] = spans
    directory = {}
    for prefix, page in sorted(pages.items()):
        raw = canonical_json_bytes(page)
        digest = hashlib.sha256(raw).hexdigest()
        check()
        put(f"data/membership/pages/{digest}.json", raw, digest)
        directory[prefix] = digest
    return write_json(f"data/membership/{generation}.json", {
        "generation_sha256": generation, "pages": directory,
    }, put, check)


def stage_forward_coverage(store, generation, put, check):
    sessions = set(store.open_admission(generation).research_calendar)
    first, last = min(sessions), max(sessions)
    calendar = [d.isoformat() for d in exchange_sessions() if first <= d.isoformat() <= last]
    missing = {}
    for universe in RESEARCH_UNIVERSES:
        check()
        ready = store.available_universe_sessions(generation, universe, sessions)
        missing[universe] = sorted(sessions - ready)
    return write_json(f"data/forward-coverage/{generation}.json", {
        "generation_sha256": generation,
        "missing_sessions": sorted(set(calendar) - sessions),
        "missing_universe_sessions": missing,
    }, put, check)


def stage_settlement_coverage(store, generation, put, check):
    """Precompute availability, sharing one document across sessions with identical coverage."""
    sessions, gaps, staged = {}, [], set()
    factor_family = None
    for day, continuous, family, record in store.settlement_coverage(generation):
        check()
        factor_family = family
        if not continuous:
            gaps.append(day)
        raw = canonical_json_bytes(record)
        digest = hashlib.sha256(raw).hexdigest()
        if digest not in staged:
            put(f"data/settlement/marks/{digest}.json", raw, digest)
            staged.add(digest)
        sessions[day] = digest
    first = date.fromisoformat(next(iter(sessions)))
    previous = previous_exchange_session(first)
    return write_json(f"data/settlement/{generation}.json", {
        "generation_sha256": generation, "factor_family": factor_family,
        "opening_intervals": store.first_trade_coverage(generation),
        "first_starts_month": previous is None or previous.month != first.month,
        "sessions": sessions, "gaps_before": gaps,
    }, put, check)


def stage_inventory(
    generations, generation, benchmark, lease, put, check, *, industry_source_sha256=None
):
    page_digests = []
    prefix = f"data-refresh/{lease}/"
    benchmark_hash = hashlib.sha256(benchmark).hexdigest() if benchmark is not None else None

    def members():
        references = set(generations.referenced_files(generation))
        if industry_source_sha256 is not None:
            references.add(GenerationFileRef("raw_industry", industry_source_sha256))
        evidence_paths = set()
        verified = set()
        evidence_root = generations.root / MARKET_SOURCE_RECEIPT_DIRECTORY
        for reference in sorted(references):
            check()
            path, content = generations.read_file(reference)
            key = "data/" + path
            put(key, content, reference.sha256)
            yield {"key": key, "sha256": reference.sha256, "bytes": len(content)}
            if reference.kind == "manifest":
                for observation in json.loads(content).get("source_evidence", ()):
                    if observation["sha256"] not in verified:
                        checkpoint = DailyBasicCheckpoint(
                            evidence_root, collection_key=observation["collection_key"]
                        )
                        checkpoint.verify_evidence(
                            {"path": observation["path"], "sha256": observation["sha256"]},
                            files=evidence_paths,
                        )
                        verified.add(observation["sha256"])
        files = AddressedFileStore(evidence_root)
        for relative in sorted(evidence_paths):
            check()
            key = "data/" + MARKET_SOURCE_RECEIPT_DIRECTORY + "/" + relative.as_posix()
            content = files.read(evidence_root / relative, relative.stem)
            put(key, content, relative.stem)
            yield {"key": key, "sha256": relative.stem, "bytes": len(content)}
        if benchmark is not None:
            key = f"data/benchmarks/{benchmark_hash}.json"
            check()
            put(key, benchmark, benchmark_hash)
            yield {"key": key, "sha256": benchmark_hash, "bytes": len(benchmark)}

    for group in batched(members(), 32):
        raw = canonical_json_bytes(group)
        digest = hashlib.sha256(raw).hexdigest()
        check()
        put(f"{prefix}pages/{digest}.json", raw, digest)
        page_digests.append(digest)
    return page_digests


def restore_dataset(generations, claim, read, check):
    """Restore only the inventory certified for this claim's published predecessor."""
    if claim["base_ref"] is None:
        return None, None
    inventory = claim["base_inventory"]
    if not inventory or not re.fullmatch(r"[A-Za-z0-9_-]+", inventory["lease_id"]):
        raise ValueError("Published dataset has no certified inventory")
    prefix = "data-refresh/" + inventory["lease_id"] + "/"

    def verified(key, digest):
        check()
        if not re.fullmatch(r"[0-9a-f]{64}", digest):
            raise ValueError("Invalid dataset checksum")
        body = read(key)
        if hashlib.sha256(body).hexdigest() != digest:
            raise ValueError("Published dataset checksum mismatch")
        return body

    release = json.loads(verified(prefix + "release.json", inventory["release_sha256"]))
    if release["data_ref"] != claim["base_ref"]:
        raise ValueError("Published inventory belongs to a different dataset")
    files = AddressedFileStore(generations.root)
    root_found = False
    benchmark = None
    for page in release["pages"]:
        for member in json.loads(verified(prefix + "pages/" + page + ".json", page)):
            check()
            digest = member["sha256"]
            key = member["key"]
            if not re.fullmatch("[0-9a-f]{64}", digest):
                raise ValueError("Invalid file checksum")
            if key == f"data/benchmarks/{digest}.json" and digest == release["benchmark_sha256"]:
                benchmark = decode_snapshot(verified(key, digest))
                continue
            shard = "sha256/" + digest[:2] + "/" + digest
            allowed = {
                f"data/{directory}/{shard}.json"
                for directory in ("manifests", "financial/raw", "industry/raw")
            }
            allowed.add(f"data/objects/{shard}.parquet")
            raw_prefix = re.escape("data/" + MARKET_SOURCE_RECEIPT_DIRECTORY + "/")
            if key not in allowed and not re.fullmatch(
                raw_prefix + r"[a-f0-9]{64}/(?:evidence/sha256|[a-f0-9]{64})/" + digest + r"\.json",
                key,
            ):
                raise ValueError("Invalid published dataset file address")
            destination = generations.root / key.removeprefix("data/")
            needs_copy = not destination.exists()
            if not needs_copy:
                try:
                    files.read(destination, digest, expected_byte_count=member["bytes"])
                except AddressedFileError:
                    needs_copy = True
            if needs_copy:
                body = verified(key, digest)
                if len(body) != member["bytes"]:
                    raise ValueError("Published dataset file size mismatch")
                if destination.exists():
                    files.delete(destination)
                files.store(destination, digest, body)
            root_found |= (
                key == f"data/manifests/{shard}.json" and digest == release["generation_sha256"]
            )
    if not root_found or (release["benchmark_sha256"] is not None and benchmark is None):
        raise ValueError("Incomplete published inventory")
    return release["generation_sha256"], benchmark


def put_immutable(s3, bucket: str, key: str, body: bytes, digest: str) -> None:
    """R2 enforces the checksum on upload and create-only semantics on reuse."""

    def verify_existing(saved):
        if saved["ContentLength"] != len(body) or saved["Metadata"].get("sha256") != digest:
            raise ValueError("Conflicting immutable dataset file")

    # A new snapshot normally reuses most historical partitions. Avoid sending them again.
    if key.startswith("data/"):
        try:
            existing = s3.head_object(Bucket=bucket, Key=key)
        except ClientError as error:
            if error.response["ResponseMetadata"]["HTTPStatusCode"] != 404:
                raise
        else:
            verify_existing(existing)
            return
    try:
        s3.put_object(
            Bucket=bucket,
            Key=key,
            Body=body,
            Metadata={"sha256": digest},
            IfNoneMatch="*",
            ContentMD5=base64.b64encode(hashlib.md5(body, usedforsecurity=False).digest()).decode(
                "ascii"
            ),
        )
    except ClientError as error:
        if error.response["ResponseMetadata"]["HTTPStatusCode"] != 412:
            raise
        verify_existing(s3.head_object(Bucket=bucket, Key=key))
