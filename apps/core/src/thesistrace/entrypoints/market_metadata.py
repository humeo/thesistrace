"""Publish the admission, catalog and Forward Test documents for a market version."""

import hashlib
from datetime import date

from thesistrace.data.exchange_calendar import exchange_sessions, previous_exchange_session
from thesistrace.data.generation_files import AddressedFileStore
from thesistrace.publication.serialization import canonical_json_bytes
from thesistrace.research_authoring.edge_catalog import admission_manifest, catalog_document
from thesistrace.research_definition import RESEARCH_UNIVERSES


def mounted_metadata(generations, generation, benchmark, *, verify_existing=False):
    """Materialize the read interface or verify its existing bytes during adoption."""
    files = AddressedFileStore(generations.root)

    def put(key, content, digest):
        path = generations.root / key.removeprefix("data/")
        if verify_existing:
            files.read(path, digest, expected_byte_count=len(content))
        else:
            files.store(path, digest, content)

    catalog = catalog_document()
    benchmark_hash = hashlib.sha256(benchmark).hexdigest() if benchmark is not None else None
    if benchmark is not None:
        put(f"data/benchmarks/{benchmark_hash}.json", benchmark, benchmark_hash)
    identity = {
        "generation_sha256": generation,
        "benchmark_sha256": benchmark_hash,
        "catalog_ref": catalog["catalog_ref"],
    }
    data_ref = "data_" + hashlib.sha256(canonical_json_bytes(identity)).hexdigest()
    admission = admission_manifest(data_ref, generations.open_admission(generation))
    admission["benchmark_sha256"] = benchmark_hash
    settlement_digest = stage_settlement_coverage(generations, generation, put)
    membership_digest = stage_membership_coverage(generations, generation, put)
    forward_digest = stage_forward_coverage(generations, generation, put)

    return {
        **identity,
        "data_ref": data_ref,
        "settlement_sha256": settlement_digest,
        "membership_sha256": membership_digest,
        "forward_coverage_sha256": forward_digest,
        "admission_sha256": write_json(f"data/versions/{data_ref}.json", admission, put),
        "catalog_sha256": write_json(
            f"data/catalogs/{catalog['catalog_ref']}.json", catalog, put
        ),
    }


def write_json(key, document, put):
    content = canonical_json_bytes(document)
    digest = hashlib.sha256(content).hexdigest()
    put(key, content, digest)
    return digest


def stage_membership_coverage(store, generation, put):
    """Share immutable membership pages between snapshots and read one page per fixed asset."""
    pages = {}
    for asset, spans in store.universe_membership_intervals(generation).items():
        prefix = hashlib.sha256(asset.encode()).hexdigest()[:2]
        pages.setdefault(prefix, {})[asset] = spans
    directory = {}
    for prefix, page in sorted(pages.items()):
        raw = canonical_json_bytes(page)
        digest = hashlib.sha256(raw).hexdigest()
        put(f"data/membership/pages/{digest}.json", raw, digest)
        directory[prefix] = digest
    return write_json(f"data/membership/{generation}.json", {
        "generation_sha256": generation, "pages": directory,
    }, put)


def stage_forward_coverage(store, generation, put):
    sessions = set(store.open_admission(generation).research_calendar)
    first, last = min(sessions), max(sessions)
    calendar = [d.isoformat() for d in exchange_sessions() if first <= d.isoformat() <= last]
    missing = {}
    for universe in RESEARCH_UNIVERSES:
        ready = store.available_universe_sessions(generation, universe, sessions)
        missing[universe] = sorted(sessions - ready)
    return write_json(f"data/forward-coverage/{generation}.json", {
        "generation_sha256": generation,
        "missing_sessions": sorted(set(calendar) - sessions),
        "missing_universe_sessions": missing,
    }, put)


def stage_settlement_coverage(store, generation, put):
    """Precompute availability, sharing one document across sessions with identical coverage."""
    sessions, gaps, staged = {}, [], set()
    factor_family = None
    for day, continuous, family, record in store.settlement_coverage(generation):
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
    }, put)
