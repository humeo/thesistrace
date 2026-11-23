"""Build the statement and indicator families from immutable source evidence on a dataset worker."""

import hashlib
from collections.abc import Callable
from contextlib import closing
from dataclasses import replace
from datetime import date, datetime

from thesistrace.data.daily_financial_refresh import financial_discovery_window
from thesistrace.data.financial_candidate import (
    FinancialCandidateStore,
    FinancialDiscoveryPublication,
)
from thesistrace.data.financial_collection import (
    FINANCIAL_HISTORY_FLOOR,
    CompletedFinancialCollection,
    FinancialCollectionContract,
    FinancialDateShard,
    FinancialShardCheckpoint,
    RawFinancialBatchStore,
    probe_financial_capability,
    validated_raw_batch_content,
)
from thesistrace.data.financial_composition import FinancialComposition
from thesistrace.data.financial_indicator_candidate import FinancialIndicatorCandidateStore
from thesistrace.data.financial_indicator_collection import collect_indicator_evidence
from thesistrace.data.generation_store import HistoricalInstrumentIdentity, MountedGenerationStore
from thesistrace.publication.serialization import canonical_json_bytes


def _initial_contract(source, reference, clock):
    today = clock().date()
    ranges = tuple(
        FinancialDateShard(
            str(year), f"{year}0101", min(date(year, 12, 31), today).strftime("%Y%m%d")
        )
        for year in range(1990, today.year + 1)
    )
    proof = probe_financial_capability(
        source, reference_instrument=reference, comparison_shards=ranges, clock=clock
    )
    return FinancialCollectionContract.from_capability(proof)


def _statements(store, source, identities, contract, first_seen, generation, key, clock, check):
    raw = RawFinancialBatchStore(store.root)
    shards = []
    limits = dict(contract.suspected_truncation_row_counts)
    for identity in identities:
        for endpoint, fields in contract.endpoint_fields:
            for shard in contract.shards:
                check()
                params = {"ts_code": identity.ts_code, **shard.parameters()}
                point = FinancialShardCheckpoint(
                    len(shards),
                    endpoint,
                    identity.instrument_id,
                    identity.ts_code,
                    shard.name,
                    "pending",
                    None,
                    None,
                )
                response = source.query_raw(endpoint, params=params, fields=fields)
                content, _, _ = validated_raw_batch_content(
                    checkpoint=point,
                    parameters=params,
                    expected_fields=fields,
                    response=response,
                    suspected_truncation_row_count=limits[endpoint],
                )
                digest = raw.store(content)
                observed = clock().isoformat()
                shards.append(
                    replace(
                        point,
                        status="completed",
                        batch_sha256=digest,
                        collected_at=observed,
                        first_observed_at=first_seen.get(digest, observed),
                    )
                )
    return CompletedFinancialCollection(
        key, generation, contract, clock().isoformat(), len(shards), tuple(shards)
    )


def _indicators(
    store,
    indicators,
    generation,
    subjects,
    known_codes,
    selected,
    discovery,
    provider,
    key,
    clock,
    check,
):
    reference = store.published_indicator_reference(generation.manifest_sha256)
    prior = indicators.reopen(reference["manifest_sha256"]) if reference else {}
    observations = set(prior.get("collection_evidence_sha256s", ()))
    disclosures = set(prior.get("discovery_evidence_sha256s", ()))
    target = generation.data_through_session
    if discovery is not None:
        evidence = discovery.evidence()
        lineage = evidence.pop("source_lineage_sha256")
        disclosures.add(
            RawFinancialBatchStore(store.root).store(
                canonical_json_bytes(
                    {
                        "source": "indicator-disclosure-check",
                        "instrument_ids": known_codes,
                        "discovery": evidence,
                        "source_lineage_sha256": lineage,
                    }
                )
            )
        )
    for identity in subjects:
        if (
            reference
            and identity.ts_code in prior["instrument_ids"]
            and identity.ts_code not in selected
        ):
            continue
        check()
        operation = hashlib.sha256(canonical_json_bytes([key, identity.instrument_id])).hexdigest()
        evidence, _, _ = collect_indicator_evidence(
            store.root,
            provider,
            clock,
            collection_key=operation,
            identity=identity,
            start_date=FINANCIAL_HISTORY_FLOOR,
            end_date=target.replace("-", ""),
            checked_through=target,
        )
        observations.add(evidence)
    arguments = {
        "collection_evidence_sha256s": sorted(observations),
        "instrument_ids": known_codes,
        "discovery_evidence_sha256s": sorted(disclosures),
    }
    sessions = indicators.available_sessions(**arguments, sessions=generation.research_sessions)
    if not sessions or sessions[-1] != target:
        raise ValueError("Indicator source coverage ends before the update target")
    digest = indicators.build(**arguments, sessions=sessions, published_base_reference=reference)
    if indicators.reopen(digest)["unresolved_sources"]:
        raise ValueError("A disclosed indicator is still unavailable")
    return digest


def prepare_financial(
    store: MountedGenerationStore,
    generation,
    *,
    key: str,
    clock: Callable[[], datetime],
    source,
    indicator_provider,
    disclosure_source,
    check,
    bootstrap_contract=None,
    select_window=None,
):
    root = generation.manifest_sha256
    target = generation.data_through_session
    subjects = [
        HistoricalInstrumentIdentity(item.instrument_id, item.ts_code)
        for item in store.read_historical_ordinary_a_share_lifecycles(root)
    ]
    if not subjects:
        raise ValueError("No historical instruments in the prepared market")
    indicator_subjects = store.read_financial_indicator_identities(root, through_session=target)
    codes = {item.ts_code: item.instrument_id for item in indicator_subjects}
    prior = generation.financial_candidate_manifest_sha256
    with (
        closing(FinancialCandidateStore(store.root)) as candidates,
        FinancialIndicatorCandidateStore(store.root).validation_session() as indicators,
    ):
        check()
        selected = {item.ts_code for item in subjects}
        first_seen = {}
        discovery = None
        if prior:
            financial = candidates.reopen(prior)
            contract = candidates.collection_contract(prior)
            start, end = financial_discovery_window(
                complete_through_session=financial.discovery_complete_through_session
                or financial.observation_through_session,
                target_session=target,
                earliest_unresolved_date=financial.earliest_unresolved_date,
            )
            if select_window:
                select_window(start, end)
            discovery = disclosure_source.discover(
                start_date=start, end_date=end, allowed_ts_codes=set(codes)
            )
            if discovery.gaps:
                raise ValueError("Financial disclosure source has unresolved gaps")
            selected = {item.ts_code for item in discovery.reports}
            known = candidates.collected_instruments(prior)
            selected.update(item.ts_code for item in subjects if item.instrument_id not in known)
            # Recheck a rotating slice even when the source did not announce a revision.
            ordered = sorted(codes)
            offset = ((len(generation.research_sessions) - 1) * 64) % max(1, len(ordered))
            selected.update((ordered[offset:] + ordered[:offset])[:64])
            first_seen = candidates.first_observed_batches(prior)
        else:
            contract = bootstrap_contract or _initial_contract(source, subjects[0].ts_code, clock)
        fetched = [item for item in subjects if item.ts_code in selected]
        collection = _statements(
            store, source, fetched, contract, first_seen, root, key, clock, check
        )
        if prior:
            publication = FinancialDiscoveryPublication(
                financial.discovery_baseline_session or financial.observation_through_session,
                target,
                target,
                discovery.source_lineage_sha256,
                "ready",
                0,
                0,
                None,
            )
            candidate = candidates.rebuild_daily(
                collection, prior_candidate_manifest_sha256=prior, discovery=publication
            )
        else:
            candidate = candidates.materialize(collection, observation_through_session=target)
        check()
        indicator = _indicators(
            store,
            indicators,
            generation,
            indicator_subjects,
            codes,
            selected,
            discovery,
            indicator_provider,
            key,
            clock,
            check,
        )
        if discovery and discovery.reports:
            required = {(codes[r.ts_code], r.report_period) for r in discovery.reports}
            received = candidates.report_inventory(candidate.manifest_sha256, through=target)
            if any(
                required - matches for matches in received.values()
            ) or required - indicators.report_inventory(indicator, through=target):
                raise ValueError(
                    "A disclosed report has not arrived in all required financial sources"
                )
        result = FinancialComposition(store, candidates).compose(
            root,
            candidate.manifest_sha256,
            financial_predecessor=prior,
            prepared_at=clock(),
            publication_coordinate=hashlib.sha256(key.encode()).hexdigest(),
            indicator_manifest_sha256=indicator,
            indicator_store=indicators,
        )
        return result, {
            "collected_instruments": len(fetched),
            "structured_disclosures": len(discovery.reports) if discovery else 0,
            "pending_reports": 0,
        }
