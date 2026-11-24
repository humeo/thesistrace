"""Publish one certified PostgreSQL 0018 capture into the release D1 database."""

from datetime import UTC, datetime, timedelta
from hashlib import sha256
from zoneinfo import ZoneInfo

from thesistrace.migrations.research_versions_0018 import TARGET as SOURCE
from thesistrace.publication.serialization import canonical_json_bytes

TARGET_MIGRATION = "0016_dataset_publication_receipts.sql"
TARGET = "workspace-d1-" + TARGET_MIGRATION.split("_", 1)[0]


def packed(doc):
    return canonical_json_bytes(doc).decode()


def grants(groups):
    return [group[0] if len(group) == 1 else sorted(group) for group in (groups or [])]


def quote(value):
    if value is None:
        return "NULL"
    if isinstance(value, (int, bool)):
        return str(int(value))
    if not isinstance(value, str) or "\x00" in value:
        raise ValueError("Unsupported SQL literal in retained publication")
    return "'" + value.replace("'", "''") + "'"


def statements(doc, digest):
    if doc["source"] != SOURCE or doc["target"] != TARGET:
        raise ValueError("Unexpected source or target schema version")
    if doc["needs_review"]:
        raise ValueError("Resolve the listed source records before publishing")
    if doc.get("backup") is None:
        raise ValueError("Missing verified source backup")
    counts = {
        k: len(doc[k])
        for k in ("owners", "experiments", "batches", "reports", "versions", "tracks", "tombstones")
    }
    # A second execution must never resurrect a resource that was deleted after import.
    selection = sha256(
        canonical_json_bytes(sorted((u["id"], u["subject"]) for u in doc["owners"]))
    ).hexdigest()
    fresh = "NOT EXISTS(SELECT 1 FROM retained_workspace_import)"
    sql = [
        "CREATE TABLE retained_import_guard(ok INTEGER NOT NULL CHECK(ok=1))",
        "CREATE TABLE retained_import_text(slot INTEGER PRIMARY KEY, value TEXT NOT NULL)",
        "INSERT INTO retained_import_guard SELECT COALESCE((SELECT name FROM d1_migrations "
        f"ORDER BY id DESC LIMIT 1)={quote(TARGET_MIGRATION)},0)",
        "INSERT INTO retained_import_guard SELECT NOT EXISTS(SELECT 1 FROM "
        "retained_workspace_import WHERE backup_sha256<>"
        + quote(doc["backup"])
        + " OR selection_sha256<>"
        + quote(selection)
        + ")",
        "INSERT INTO retained_import_guard SELECT NOT ("
        + fresh
        + ") OR NOT EXISTS(SELECT 1 FROM researchers UNION ALL SELECT 1 FROM data_versions)",
    ]

    def insert(table, **values):
        if not all(name.isidentifier() and name.isascii() for name in values):
            raise ValueError("Invalid retained record column")
        literals = [quote(v) for v in values.values()]
        if sum(len(value.encode()) for value in literals) > 64_000:
            sql.append("DELETE FROM retained_import_text")
            for slot, value in enumerate(values.values()):
                if not isinstance(value, str) or len(literals[slot].encode()) <= 1000:
                    continue
                sql.append(f"INSERT INTO retained_import_text VALUES({slot},'')")
                for start in range(0, len(value), 12000):
                    sql.append(
                        "UPDATE retained_import_text SET value=value||"
                        + quote(value[start : start + 12000])
                        + f" WHERE slot={slot}"
                    )
                literals[slot] = f"(SELECT value FROM retained_import_text WHERE slot={slot})"
        sql.append(
            "INSERT INTO "
            + table
            + "("
            + ",".join(values)
            + ") SELECT "
            + ",".join(literals)
            + " WHERE "
            + fresh
        )

    for user in doc["owners"]:
        insert("researchers", id=user["id"], workos_subject=user["subject"])
        for folder in user["folders"]:
            kind = (
                "default"
                if folder["is_default"]
                else "batch_system"
                if folder["id"] == "folder_batch_research"
                else "regular"
            )
            insert(
                "research_folders",
                researcher_id=user["id"],
                id=folder["id"],
                name=folder["name"],
                kind=kind,
            )
    captured = datetime.fromisoformat(doc["captured_at"]).astimezone(UTC)
    ordered = sorted(doc["versions"], key=lambda v: v["ordinal"])
    for i, version in enumerate(ordered):
        ref, manifest = version["ref"], version["manifest"]
        # Source records order, not publication times. Sequence within the target import time.
        imported = (captured - timedelta(milliseconds=len(ordered) - i - 1)).isoformat(
            timespec="milliseconds"
        )
        insert(
            "data_versions",
            data_ref=ref,
            catalog_ref=manifest["catalog_ref"],
            manifest_key=version["manifest_key"],
            published_at=imported,
        )
        insert(
            "dataset_inventories",
            data_ref=ref,
            lease_id=version["lease"],
            release_sha256=version["release"]["release_sha256"],
        )
        days = manifest["research_sessions"]
        bounds = {
            k: manifest[k]
            for k in ("fields", "family_coverage", "field_coverage", "research_sessions")
        }
        insert(
            "dataset_search_bounds",
            data_ref=ref,
            first_session=days[0],
            last_session=days[-1],
            fields_json=packed(sorted(manifest["fields"])),
            coverage_json=packed(bounds),
        )
        insert("forward_coverage_index", data_ref=ref, index_sha256=version["forward_sha256"])
    for report in doc["reports"]:
        kind = report["owner"]["kind"]
        insert(
            "published_results",
            result_ref=report["result_ref"],
            researcher_id=report["owner_id"],
            owner_kind=kind,
            owner_id=report["owner"][kind + "_id"],
            name=report["name"],
            published_at=report["published_at"],
            manifest_key=report["manifest_key"],
        )
        for entry in report["evidence"]:
            insert("report_evidence", **entry)
    live = {}
    for item in doc["experiments"]:
        d, o = item["detail"], item["owner"]
        id_ = d["experiment_id"]
        live[id_] = o
        f = item["frozen"]
        frozen = {
            k: d[k]
            for k in ("run", "plan", "plan_ref", "signals", "resolved_signals", "evidence_policy")
        }
        frozen.update(
            resolved_rules=item["resolved_rules"],
            compile_hash=f["compile_hash"],
            source_scopes=grants(f.get("source_grants")),
        )
        progress = d["progress"]
        insert(
            "experiments",
            experiment_id=id_,
            researcher_id=o,
            request_id=item["request_id"] or "member/" + id_,
            request_hash=item["request_hash"] or f["compile_hash"],
            data_ref=d["run"]["data_ref"],
            folder_id=d["folder_id"],
            kind=d["kind"],
            name=d["name"],
            hypothesis=d["hypothesis"],
            origin_json=packed(d["derived_from"]),
            plan_ref=d["plan_ref"],
            frozen_json=packed(frozen),
            state=d["state"],
            result_ref=d["result_ref"],
            metrics_json=packed(item["metrics"]),
            error_json=packed(d["error"]),
            completed_sessions=progress["completed"],
            total_sessions=progress["total"],
            quota_state=item["quota_state"],
            quota_day=datetime.fromisoformat(d["created_at"])
            .astimezone(ZoneInfo("Asia/Shanghai"))
            .date()
            .isoformat(),
            created_at=d["created_at"],
        )
    erased = {(item["owner"], item["kind"], item["id"]): item for item in doc["tombstones"]}
    for (owner, kind, id_), item in erased.items():
        insert("recovery_deleted_resources", researcher_id=owner, kind=kind, id=id_)
        if kind == "forward_test" and item.get("request_id"):
            insert(
                "restored_requests",
                researcher_id=owner,
                operation="forward.start",
                request_id=item["request_id"],
                request_hash=item["fingerprint"],
                scopes=packed(grants(item["receipt"]["source_grants"])),
                receipt=packed({k: v for k, v in item["receipt"].items() if k != "source_grants"}),
            )
    for action in doc["forward_actions"]:
        operation = (
            "forward.refresh" if action["operation"] == "forward_refresh" else "forward.stop"
        )
        receipt = {k: v for k, v in action["outcome"].items() if k != "source_grants"}
        insert(
            "restored_requests",
            researcher_id=action["owner"],
            operation=operation,
            request_id=action["request_id"],
            request_hash=action["target_hash"],
            scopes="[]",
            receipt=packed(receipt),
        )
    for item in doc["archived_submissions"]:
        outcome = item["outcome"]
        id_ = outcome["summary"]["id"]
        if (item["owner"], "experiment", id_) not in erased:
            raise ValueError("Archived submission has no deletion proof: " + id_)
        receipt = {k: outcome[k] for k in ("plan_ref", "signals", "evidence_policy")}
        receipt.update(
            experiment_id=id_, request_id=item["request_id"], state="queued", poll_after_ms=1000
        )
        insert(
            "restored_requests",
            researcher_id=item["owner"],
            operation="run_experiment",
            request_id=item["request_id"],
            request_hash=item["fingerprint"],
            scopes=packed(grants(outcome["source_grants"])),
            receipt=packed(receipt),
        )
    for item in doc["batches"]:
        d, owner = item["detail"], item["owner"]
        id_ = d["batch_id"]
        insert(
            "research_batches",
            batch_id=id_,
            researcher_id=owner,
            request_id=item["request_id"] or "batch/" + id_,
            request_hash=item["request_fingerprint"] or id_,
            batch_kind=d["batch_kind"],
            scope_json=packed(d["scope"]),
            source_scopes=packed(grants(item["grants"])),
            created_at=d["created_at"],
            notify_chat=0,
            cancel_requested=int(d["state"] == "cancelled"),
        )
        for index, member in enumerate(d["items"]):
            child = member["experiment_id"]
            args = dict(
                batch_id=id_, ordinal=index, item_key=member["item_key"], experiment_id=child
            )
            if live.get(child) == owner:
                insert("batch_members", **args)
            elif (owner, "experiment", child) in erased and erased[(owner, "experiment", child)][
                "result_ref"
            ] == member["result_ref"]:
                insert(
                    "erased_batch_members",
                    **args,
                    state=member["state"],
                    result_ref=member["result_ref"],
                    error_json=packed(member["error"]),
                )
            else:
                raise ValueError("Missing owned batch member: " + child)
        sql.append(
            "INSERT INTO retained_import_guard SELECT NOT ("
            + fresh
            + ") OR EXISTS(SELECT 1 FROM batch_progress WHERE batch_id="
            + quote(id_)
            + " AND state="
            + quote(d["state"])
            + " AND total="
            + quote(len(d["items"]))
            + ")"
        )
        sql.append(
            "INSERT INTO research_list_revisions(researcher_id,resource,id,fields) SELECT "
            "researcher_id,'batch',batch_id,fields FROM batch_list_fields WHERE batch_id="
            + quote(id_)
            + " AND "
            + fresh
        )
    for item in doc["tracks"]:
        d, owner, origin = item["detail"], item["owner"], item["origin"]
        id_ = d["forward_test_id"]
        frozen = {
            k: d[k]
            for k in (
                "plan",
                "plan_ref",
                "resolved_signals",
                "signals",
                "initial_state",
                "evidence_policy",
            )
        }
        frozen.update(item["dependencies"])
        frozen["resolved_rules"] = item["resolved_rules"]
        frozen["calculation_initial_state"] = origin["calculation_initial_state"]
        context = {
            "mode": "forward",
            "data_source_ref": d["data_source_ref"],
            "initial_state": d["initial_state"],
        }
        frozen["compile_hash"] = sha256(
            canonical_json_bytes(
                {"plan": d["plan"], "context": context, "resolved_signals": d["resolved_signals"]}
            )
        ).hexdigest()
        receipts = item["start_receipts"]
        if len(receipts) > 1:
            raise ValueError("Ambiguous tracking registration: " + id_)
        scopes = grants(receipts[0]["outcome"]["source_grants"]) if receipts else []
        insert(
            "forward_tests",
            id=id_,
            researcher_id=owner,
            registered_at=d["registered_at"],
            first_session=d["first_session"],
            data_source_ref=d["data_source_ref"],
            start_key=receipts[0]["request_id"] if receipts else "registration/" + id_,
            plan_ref=d["plan_ref"],
            frozen_json=packed(frozen),
            source_scopes=packed(scopes),
            state=d["state"],
            decision_through=d["decision_through"],
            data_through=d["data_through"],
            result_ref=d["result_ref"],
            last_advance=packed(d["last_advance"]),
            blocked_reason=packed(d["blocked_reason"]),
            stop_cutoff=d["stop_cutoff"],
        )
        for r in receipts:
            receipt = dict(r["outcome"])
            receipt.pop("source_grants")
            insert(
                "restored_requests",
                researcher_id=owner,
                operation="forward.start",
                request_id=r["request_id"],
                request_hash=r["target_hash"],
                scopes=packed(scopes),
                receipt=packed(receipt),
            )
        if d["state"] != "stopped":
            insert(
                "tracking_quota_members",
                researcher_id=owner,
                forward_test_id=id_,
                selected=int(item["selected"]),
            )
        for publication in item["publications"]:
            proof = publication["checkpoint"]
            insert(
                "forward_publications",
                track_id=id_,
                result_ref=publication["ref"],
                from_session=publication["from_session"],
                decision_through=publication["through_session"],
                checkpoint_key=proof["key"],
                checkpoint_etag=proof["etag"],
            )
    insert(
        "retained_workspace_import",
        singleton=1,
        backup_sha256=doc["backup"],
        selection_sha256=selection,
        package_sha256=digest,
        source_version=SOURCE,
        target_version=TARGET,
        counts_json=packed(counts),
    )
    sql.extend(["DROP TABLE retained_import_text", "DROP TABLE retained_import_guard"])
    return sql
