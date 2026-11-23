"""Read the 0018 PostgreSQL research contract from an isolated, restored backup."""

import json
from bisect import bisect_right
from hashlib import sha256
from uuid import UUID

from thesistrace.data.cloud_publication import stage_dataset
from thesistrace.data.exchange_calendar import exchange_sessions
from thesistrace.data.generation_store import MountedGenerationStore
from thesistrace.data.lifecycle import DatasetLifecycle
from thesistrace.migrations.research_versions_0018 import MIGRATION
from thesistrace.migrations.research_versions_0018 import TARGET as PG_SOURCE
from thesistrace.migrations.retained_workspace_reports import export_report
from thesistrace.migrations.retained_workspace_sql import TARGET as D1_TARGET
from thesistrace.research_access import ResearchActor
from thesistrace.research_authoring.experiments import ExperimentQuery
from thesistrace.research_authoring.forward import GetForward
from thesistrace.research_authoring.plans import definition_ref, frozen_rule_refs
from thesistrace.research_errors import ResearchOperationError


def certified_rules(plan, bindings):
    rules = {}
    for kind, ref in frozen_rule_refs(plan):
        terms = bindings.get(ref)
        if not isinstance(terms, dict) or definition_ref(kind, terms) != ref:
            raise ValueError("Original definition is unavailable for " + ref)
        rules[ref] = terms
    return rules


def capture(runtime, settings, identities, objects):
    """The source clone remains offline for writers throughout this operation."""

    def read(sql, *params):
        with runtime.database.transaction() as tx:
            return tx.execute(sql, params).fetchall()

    source = read("SELECT fingerprint FROM thesistrace_meta.schema_contract WHERE singleton")[0]
    if source["fingerprint"] != PG_SOURCE:
        raise ValueError("Expected PostgreSQL research schema 0018")
    owners = {str(row["id"]) for row in read("SELECT id FROM researchers.researchers")}
    if (
        not isinstance(identities, dict)
        or not set(identities) <= owners
        or any(not isinstance(s, str) or not s.strip() for s in identities.values())
        or len(set(identities.values())) != len(identities)
    ):
        raise ValueError(
            "The identity map must bind distinct existing researchers to WorkOS subjects"
        )
    package = {
        "source": PG_SOURCE,
        "target": D1_TARGET,
        "selected_owners": sorted(identities),
        "excluded_owners": sorted(owners - set(identities)),
        "owners": [],
        "versions": [],
        "reports": [],
        "experiments": [],
        "batches": [],
        "tracks": [],
        "tombstones": [],
        "archived_submissions": [],
        "retired_admissions": [],
        "forward_actions": [],
        "needs_review": [],
    }
    versions = {}
    store = MountedGenerationStore(settings.data_mount)
    lifecycle = DatasetLifecycle(runtime.database, settings.data_mount)

    def data(ref):
        if ref in versions:
            return versions[ref]
        publication = lifecycle.snapshot_publication(ref)
        if not publication or publication[0] != ref:
            raise ValueError(f"Missing original data snapshot {ref}")
        _, generation, benchmark_hash = publication
        benchmark = None
        if benchmark_hash:
            benchmark = (
                settings.benchmark_mount / "snapshots" / (benchmark_hash + ".json")
            ).read_bytes()
            if sha256(benchmark).hexdigest() != benchmark_hash:
                raise ValueError(f"Benchmark digest differs for snapshot {ref}")
        lease = "retained-" + ref

        def put(key, value, digest):
            receipt = objects.write(key, value)
            if receipt["sha256"] != digest:
                raise ValueError(f"Dataset digest differs for {key}")

        industry = store.validate_generation(generation).industry_publication_coordinate
        if (
            industry
            and not (
                store.root / "industry" / "raw" / "sha256" / industry[:2] / (industry + ".json")
            ).is_file()
        ):
            industry = None
        release = stage_dataset(
            store,
            generation,
            benchmark,
            lease,
            put,
            lambda: None,
            retained_ref=ref,
            industry_source_sha256=industry,
        )
        manifest_key = f"data/versions/{ref}.json"
        manifest = json.loads((objects.root / manifest_key).read_bytes())
        stamp = read("SELECT ordinal FROM data.published_generations WHERE manifest_sha256=%s", ref)
        if not stamp:
            raise ValueError(f"Missing source publication ordinal for {ref}")
        versions[ref] = generation
        package["versions"].append(
            {
                "ref": ref,
                "manifest_key": manifest_key,
                "lease": lease,
                "release": release,
                "ordinal": stamp[0]["ordinal"],
                "forward_sha256": objects.inventory[f"data/forward-coverage/{generation}.json"][
                    "sha256"
                ],
                "manifest": {
                    k: manifest[k]
                    for k in (
                        "catalog_ref",
                        "catalog_fields",
                        "research_sessions",
                        "fields",
                        "family_coverage",
                        "field_coverage",
                    )
                },
            }
        )
        return generation

    for owner, subject in sorted(identities.items()):
        actor = ResearchActor.owner(UUID(owner))
        folders = read(
            "SELECT id,name,is_default FROM research_folders.folders WHERE researcher_id=%s ORDER "
            "BY id",
            owner,
        )
        package["owners"].append({"id": owner, "subject": subject, "folders": folders})
        experiments = read(
            "SELECT "
            "r.id,r.status,r.immutable_input,r.report_metrics,o.quota_state,"
            "a.request_id,a.request_fingerprint "
            "FROM research_runs.runs r JOIN research_runs.run_ownership o ON o.run_id=r.id "
            "LEFT JOIN research_runs.admission_requests a ON a.run_id=r.id AND "
            "a.researcher_id=r.researcher_id "
            "WHERE r.researcher_id=%s ORDER BY r.id",
            owner,
        )
        for row in experiments:
            id_ = row["id"]
            try:
                if row["status"] not in {"succeeded", "failed", "cancelled"}:
                    raise ValueError("Wait for this experiment to finish before cutover")
                detail = runtime.experiments.get(
                    actor, ExperimentQuery(id=id_, include_plan=True)
                ).model_dump(mode="json")
                run = detail["run"]
                generation = data(run["data_ref"])
                frozen = row["immutable_input"].get("research_plan")
                if not frozen:
                    raise ValueError("Original experiment has no published research plan")
                record = {
                    "owner": owner,
                    "detail": detail,
                    "frozen": frozen,
                    "metrics": row["report_metrics"],
                    "request_id": row["request_id"],
                    "request_hash": row["request_fingerprint"],
                    "quota_state": row["quota_state"],
                }
                record["resolved_rules"] = certified_rules(
                    detail["plan"], frozen.get("resolved_rules", {})
                )
                if detail["result_ref"]:
                    documents = runtime.results.references.result_documents(detail["result_ref"])
                    if documents.header.provenance == {
                        "source": detail["result_ref"],
                        "migration": MIGRATION,
                    }:
                        record["archived_header_ref"] = documents.header.manifest_sha256
                    package["reports"].append(
                        {
                            **export_report(
                                runtime.results,
                                actor,
                                detail["result_ref"],
                                {"kind": "experiment", "experiment_id": id_},
                                generation,
                                objects.write,
                            ),
                            "owner_id": owner,
                            "name": detail["name"],
                        }
                    )
                package["experiments"].append(record)
            except (ValueError, FileNotFoundError, ResearchOperationError) as error:
                package["needs_review"].append(
                    {"kind": "experiment", "id": id_, "reason": str(error)}
                )
        deleted = read(
            "SELECT o.run_id,o.deleted_result_ref FROM research_runs.run_ownership o WHERE "
            "o.researcher_id=%s "
            "AND NOT EXISTS(SELECT 1 FROM research_runs.runs r WHERE r.id=o.run_id) ORDER BY "
            "o.run_id",
            owner,
        )
        package["tombstones"].extend(
            {
                "owner": owner,
                "kind": "experiment",
                "id": r["run_id"],
                "result_ref": r["deleted_result_ref"],
            }
            for r in deleted
        )
        for receipt in read(
            "SELECT request_id,fingerprint,outcome FROM research_runs.owner_receipts WHERE "
            "researcher_id=%s "
            "AND operation='deleted_submission' ORDER BY request_id",
            owner,
        ):
            package["archived_submissions"].append({"owner": owner, **receipt})
        batches = read(
            "SELECT b.id,b.scope->'source_grants' AS grants,a.request_id,a.request_fingerprint "
            "FROM research_batches.batches b LEFT JOIN "
            "research_batches.admission_receipts a ON a.batch_id=b.id AND "
            "a.researcher_id=b.researcher_id "
            "WHERE b.researcher_id=%s ORDER BY b.id",
            owner,
        )
        for row in batches:
            try:
                detail = runtime.batches.get(actor, row["id"]).model_dump(mode="json")
                if detail["state"] not in {
                    "succeeded",
                    "failed",
                    "cancelled",
                    "completed_with_failures",
                }:
                    raise ValueError("Wait for the batch to finish before cutover")
                package["batches"].append({"owner": owner, **row, "detail": detail})
            except (ValueError, ResearchOperationError) as error:
                package["needs_review"].append(
                    {"kind": "batch", "id": row["id"], "reason": str(error)}
                )
        tracks = read(
            "SELECT id,origin,quota_selected FROM daily_tracks.tracks WHERE researcher_id=%s "
            "ORDER BY id",
            owner,
        )
        for row in tracks:
            id_ = row["id"]
            try:
                detail = runtime.forward_tests.get(
                    actor, GetForward(id=id_, include_plan=True)
                ).model_dump(mode="json")
                if detail["state"] == "stopping" or (detail["last_advance"] or {}).get("state") in {
                    "running",
                    "queued",
                    "blocked",
                }:
                    raise ValueError("Finish the active tracking advance before migration")
                row["resolved_rules"] = certified_rules(
                    detail["plan"], row["origin"].get("resolved_rules", {})
                )
                head = lifecycle.snapshot_publication()
                if not head:
                    raise ValueError("The source tracking catalog is unavailable")
                data(head[0])
                checkpoints = read(
                    "SELECT "
                    "manifest_sha256,predecessor_manifest_sha256,"
                    "boundary_session,terminal_strategy_state "
                    "FROM daily_tracks.session_checkpoints WHERE track_id=%s ORDER BY "
                    "boundary_session",
                    id_,
                )
                start, previous = detail["first_session"], None
                refs = []
                for point in checkpoints:
                    ref = point["manifest_sha256"]
                    if point["predecessor_manifest_sha256"] != previous:
                        raise ValueError("Historical tracking checkpoint chain is incomplete")
                    docs = runtime.results.references.result_documents(ref)
                    end = point["boundary_session"].isoformat()
                    report = export_report(
                        runtime.results,
                        actor,
                        ref,
                        {"kind": "forward_test", "forward_test_id": id_},
                        data(docs.data_ref),
                        objects.write,
                        checkpoint=(
                            end,
                            point["terminal_strategy_state"],
                            ref == detail["result_ref"],
                        ),
                        start=start,
                    )
                    package["reports"].append({**report, "owner_id": owner, "name": id_})
                    refs.append(
                        {
                            "ref": ref,
                            "from_session": start,
                            "through_session": end,
                            "checkpoint": report["checkpoint"],
                        }
                    )
                    previous = ref
                    days = exchange_sessions()
                    next_index = bisect_right(days, point["boundary_session"])
                    start = days[next_index].isoformat() if next_index < len(days) else None
                if previous != detail["result_ref"]:
                    raise ValueError("Current report differs from the final published checkpoint")
                receipts = read(
                    "SELECT request_id,fingerprint,outcome FROM research_runs.owner_receipts "
                    "WHERE researcher_id=%s AND operation='start_forward' "
                    "AND outcome->>'forward_test_id'=%s",
                    owner,
                    id_,
                )
                package["tracks"].append(
                    {
                        "owner": owner,
                        "detail": detail,
                        "origin": row["origin"],
                        "resolved_rules": row["resolved_rules"],
                        "publications": refs,
                        "selected": row["quota_selected"],
                        "catalog_data_ref": head[0],
                        "start_receipts": receipts,
                    }
                )
            except (ValueError, FileNotFoundError, ResearchOperationError) as error:
                package["needs_review"].append(
                    {"kind": "forward_test", "id": id_, "reason": str(error)}
                )
        for action in read(
            "SELECT operation,request_id,fingerprint,outcome FROM research_runs.owner_receipts "
            "WHERE researcher_id=%s AND operation IN ('forward_refresh','stop_forward') "
            "ORDER BY operation,request_id",
            owner,
        ):
            package["forward_actions"].append({"owner": owner, **action})
        tracks_by_id = {t["id"] for t in tracks}
        starts = read(
            "SELECT request_id,fingerprint,outcome FROM research_runs.owner_receipts WHERE "
            "researcher_id=%s AND operation='start_forward'",
            owner,
        )
        for record in starts:
            id_ = record["outcome"]["forward_test_id"]
            if id_ not in tracks_by_id:
                package["tombstones"].append(
                    {
                        "owner": owner,
                        "kind": "forward_test",
                        "id": id_,
                        "request_id": record["request_id"],
                        "fingerprint": record["fingerprint"],
                        "receipt": record["outcome"],
                    }
                )
    return package
