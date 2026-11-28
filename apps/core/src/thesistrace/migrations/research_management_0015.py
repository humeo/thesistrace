"""Migrate mutable research notes, management receipts and deleted report references."""

import argparse
import json
from dataclasses import replace
from importlib.resources import files
from pathlib import Path

from thesistrace._postgres import PostgresDatabase
from thesistrace._postgres.schema import _fingerprint
from thesistrace.entrypoints.runtime import CoreSettings
from thesistrace.migrations.experiment_pages_0014 import TARGET as SOURCE
from thesistrace.migrations.experiment_pages_0014 import target_schemas as previous_schemas
from thesistrace.migrations.experiment_pages_0014 import verify
from thesistrace.migrations.financial_indicator import _shape

MIGRATION = "0015_research_management"
TARGET = "389f839bc1ea280f42d4d54af184cf7b35d01d302e6826bee6fc5038ceb258ad"


def ddl():
    return files(__package__).joinpath("0015-research-management.sql").read_text()


def target_schemas():
    return tuple(
        replace(d, statement=d.statement + "\n" + ddl()) if d.name == "research_runs" else d
        for d in previous_schemas()
    )


def verify_management(tx, definitions, *, installed):
    verify(tx, definitions, current=True)
    actual = tx.execute(
        "SELECT to_regclass('research_runs.owner_receipts') AS receipts,"
        "EXISTS(SELECT FROM pg_attribute WHERE attrelid='research_runs.run_ownership'::regclass "
        "AND attname='deleted_result_ref' AND atttypid='text'::regtype "
        "AND NOT attnotnull AND NOT attisdropped) AS ref"
    ).fetchone()
    if bool(actual["receipts"]) != installed or actual["ref"] != installed:
        raise ValueError("Management storage differs from released schema")
    if installed:
        tx.execute(
            "CREATE TABLE research_runs.migration_0015_check_receipts("
            "researcher_id uuid NOT NULL REFERENCES researchers.researchers(id),"
            "operation text NOT NULL,request_id text NOT NULL,fingerprint "
            "text NOT NULL,outcome jsonb NOT NULL,"
            "PRIMARY KEY(researcher_id,operation,request_id))"
        )
        if _shape(tx, "research_runs.migration_0015_check_receipts") != _shape(
            tx, "research_runs.owner_receipts"
        ):
            raise ValueError("Management receipt table differs from its contract")
        tx.execute("DROP TABLE research_runs.migration_0015_check_receipts")


def migrate(database, *, apply=False):
    source, target = previous_schemas(), target_schemas()
    if (_fingerprint(source), _fingerprint(target)) != (SOURCE, TARGET):
        raise ValueError("Unexpected migration definitions")
    report = {"migration": MIGRATION, "source": SOURCE, "target": TARGET}
    with database.transaction() as tx:
        tx.execute("SELECT pg_advisory_xact_lock(hashtext('thesistrace-current-schema'))")
        if tx.execute("SELECT current_user AS role").fetchone()["role"] != "thesistrace_owner":
            raise ValueError("Owner maintenance required")
        version = tx.execute(
            "SELECT fingerprint FROM thesistrace_meta.schema_contract WHERE singleton FOR UPDATE"
        ).fetchone()["fingerprint"]
        if version not in (SOURCE, TARGET):
            raise ValueError("Unsupported management migration source")
        verify_management(tx, target if version == TARGET else source, installed=version == TARGET)
        if version == SOURCE:
            tx.execute(
                "LOCK TABLE research_runs.runs, research_batches.batches, research_batches.items "
                "IN SHARE ROW EXCLUSIVE MODE"
            )
        # A removed pre-migration child can retain its outcome after its
        # original report hash was erased. Report every unrecoverable link.
        missing_ref = "AND own.deleted_result_ref IS NULL" if version == TARGET else ""
        report["unrecoverable_batch_results"] = tx.execute(
            "SELECT i.batch_id,i.item_key,i.research_run_id AS experiment_id, "
            "(b.scope->>'research_scope' IS NOT NULL) AS public_batch "
            "FROM research_batches.items i JOIN research_runs.run_ownership own "
            "ON (own.researcher_id,own.run_id)=(i.researcher_id,i.research_run_id) "
            "JOIN research_batches.batches b "
            "ON (b.researcher_id,b.id)=(i.researcher_id,i.batch_id) "
            "LEFT JOIN research_runs.runs r ON r.id=i.research_run_id "
            "WHERE i.outcome='succeeded' AND r.id IS NULL "
            + missing_ref
            + " ORDER BY i.batch_id,i.ordinal"
        ).fetchall()
        missing_public = [r for r in report["unrecoverable_batch_results"] if r["public_batch"]]
        if missing_public:
            if apply:
                raise ValueError(
                    "Restore missing public batch result references from backup: "
                    + json.dumps(missing_public)
                )
            return {**report, "status": "needs_repair"}
        if version == TARGET:
            return {**report, "status": "already_current"}
        count = tx.execute("SELECT count(*) n FROM research_runs.runs").fetchone()["n"]
        if not apply:
            return {**report, "status": "validated", "experiments": count}
        tx.execute(ddl())
        if tx.execute(
            "SELECT 1 FROM research_runs.runs WHERE hypothesis IS DISTINCT "
            "FROM immutable_input->>'hypothesis' LIMIT 1"
        ).fetchone():
            raise ValueError("Research note backfill differs from the original")
        verify_management(tx, target, installed=True)
        if tx.execute("SELECT to_regrole('core_runtime') r").fetchone()["r"]:
            tx.execute("GRANT SELECT,INSERT ON research_runs.owner_receipts TO core_runtime")
        tx.execute(
            "CREATE TABLE IF NOT EXISTS thesistrace_meta.migration_history "
            "(id text PRIMARY KEY,source_fingerprint text NOT NULL,"
            "target_fingerprint text NOT NULL,"
            "updated_rows integer NOT NULL,applied_at timestamptz NOT NULL DEFAULT now())"
        )
        tx.execute(
            "INSERT INTO thesistrace_meta.migration_history(id,"
            "source_fingerprint,target_fingerprint,updated_rows) "
            "VALUES(%s,%s,%s,%s)",
            (MIGRATION, SOURCE, TARGET, count),
        )
        tx.execute(
            "UPDATE thesistrace_meta.schema_contract SET fingerprint=%s WHERE singleton", (TARGET,)
        )
        return {**report, "status": "applied", "experiments": count}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--database-backup", type=Path)
    args = parser.parse_args()
    if args.apply and (
        not args.database_backup
        or not args.database_backup.is_file()
        or not args.database_backup.stat().st_size
    ):
        parser.error("Supply the verified database backup before applying")
    db = PostgresDatabase(CoreSettings.from_environment().database_url)
    db.open()
    try:
        print(json.dumps(migrate(db, apply=args.apply)))
    finally:
        db.close()


if __name__ == "__main__":
    main()
