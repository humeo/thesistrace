"""Prepare dataset components on the compute node while the published data head remains readable."""

from collections.abc import Callable
from datetime import date, datetime

from thesistrace.benchmark.snapshot import (
    BenchmarkSnapshotUpdater,
    decode_snapshot,
    encode_benchmark_snapshot,
)
from thesistrace.data.generation_files import AddressedFileStore
from thesistrace.data.generation_store import MountedGenerationStore
from thesistrace.data.industry_source import industry_source_payload_bytes
from thesistrace.data.operator import expand_bootstrap_batch
from thesistrace.data.source import (
    CanonicalBootstrapStream,
    bootstrap_collection_plan,
    refresh_collection_plan,
)
from thesistrace.data.validation import validate_bootstrap_batch, validate_release_batch


def prepare_market(
    store: MountedGenerationStore,
    source,
    *,
    as_of: datetime,
    base: str | None,
    key: str,
    clock: Callable[[], datetime],
    check: Callable[[], None],
    start_date: date | None = None,
):
    if base is None:
        plan = bootstrap_collection_plan(as_of, collection_key=key, start_date=start_date)
        batch = source.collect_bootstrap(plan)
        check()
        if isinstance(batch, CanonicalBootstrapStream):
            return store.materialize_bootstrap_stream(batch, prepared_at=clock())
        expanded = expand_bootstrap_batch(batch)
        validate_bootstrap_batch(expanded)
        return store.materialize(
            expanded.canonical,
            prepared_at=clock(),
            source_name=expanded.source_name,
            source_lineage=expanded.source_lineage,
        )
    previous = store.open_refresh_base(base)
    plan = refresh_collection_plan(as_of, previous.canonical, collection_key=key)
    batch = source.collect(plan)
    check()
    validate_release_batch(batch, predecessor_session=previous.generation.data_through_session)
    if batch.canonical == previous.canonical:
        return previous.generation
    return store.materialize_refresh(
        predecessor_manifest_sha256=base,
        replacement_canonical=batch.canonical,
        replace_from_session=plan.overlap_start_session,
        prepared_at=clock(),
        source_name=batch.source_name,
        source_lineage=batch.source_lineage,
    )


def prepare_benchmark(previous, source, sessions, clock):
    class PinnedBenchmark:
        def read(self):
            return previous

        def publish(self, levels, *, published_at):
            return decode_snapshot(encode_benchmark_snapshot(levels, published_at=published_at))

    return (
        BenchmarkSnapshotUpdater(PinnedBenchmark(), source, clock=clock).update(sessions).snapshot
    )


def prepare_industry(store, generation, source, clock, check):
    identities = store.read_historical_ordinary_a_share_lifecycles(generation.manifest_sha256)
    snapshot = source.collect(allowed_codes={item.ts_code for item in identities})
    check()
    through = generation.data_through_session
    digest = snapshot.source_lineage_sha256
    evidence = industry_source_payload_bytes(snapshot.raw_payload())
    raw_path = store.root / "industry" / "raw" / "sha256" / digest[:2] / f"{digest}.json"
    AddressedFileStore(store.root).store(raw_path, digest, evidence)
    candidate = store.materialize_industry_candidate(
        generation.manifest_sha256, list(snapshot.memberships), observation_through_session=through
    )
    composed = store.compose_industry_candidate(
        generation.manifest_sha256,
        candidate.manifest_sha256,
        prepared_at=clock(),
        publication_coordinate=digest,
    )
    return composed, len(snapshot.memberships)
