"""Bind existing submission receipts to source read scopes before accepting delegated replays."""

import argparse
import json
from dataclasses import replace
from importlib.resources import files
from pathlib import Path

from thesistrace._postgres import PostgresDatabase
from thesistrace._postgres.schema import _fingerprint
from thesistrace.entrypoints.runtime import CoreSettings
from thesistrace.migrations.forward_registration_0016 import TARGET as SOURCE
from thesistrace.migrations.forward_registration_0016 import target_schemas as previous_schemas
from thesistrace.migrations.research_management_0015 import verify_management

MIGRATION = "0017_source_grants"
TARGET = "748841c36019f3506cb230c5a35ae5f6a88e5d961a4004729fcd75f7f616d5f5"


def ddl():
    return files(__package__).joinpath("0017-source-grants.sql").read_text()


def target_schemas():
    return tuple(
        replace(s, statement=s.statement + "\n" + ddl()) if s.name == "research_runs" else s
        for s in previous_schemas()
    )


# Before sources were recorded, a replay with saved inputs required research:read.
# A pre-existing tracked source can have independently protected the inputs. Where
# its provenance is indeterminate, preserve both grants. Inline replays need neither.
SCOPES = """CASE WHEN EXISTS (
    SELECT FROM daily_tracks.tracks t WHERE t.researcher_id=r.researcher_id
    AND t.first_session IS NOT NULL
) OR EXISTS (
    SELECT FROM research_runs.owner_receipts a WHERE a.researcher_id=r.researcher_id
    AND a.operation='start_forward'
) THEN '[["research:read"],["tracking:read"]]'::jsonb ELSE '[["research:read"]]'::jsonb END"""


def backfill(tx):
    entries = [
        (
            "research_runs.runs",
            "immutable_input",
            "{research_plan,source_grants}",
            "r.immutable_input ? 'research_plan'",
        ),
        (
            "research_runs.admission_requests",
            "outcome",
            "{source_grants}",
            "r.outcome->>'outcome'='rejected'",
        ),
        (
            "research_runs.owner_receipts",
            "outcome",
            "{source_grants}",
            "r.operation IN ('deleted_submission','start_forward')",
        ),
        ("research_batches.batches", "scope", "{source_grants}", "r.scope ? 'research_scope'"),
    ]
    counts = {}
    for table, column, path, predicate in entries:
        counts[table] = tx.execute(
            f"UPDATE {table} r SET {column}=jsonb_set(r.{column},%s,{SCOPES}) "
            f"WHERE {predicate} AND (r.{column} #> %s) IS NULL",
            (path, path),
        ).rowcount
    return counts


def migrate(db, *, apply=False):
    if (_fingerprint(previous_schemas()), _fingerprint(target_schemas())) != (SOURCE, TARGET):
        raise ValueError("Source grant migration definitions changed")
    with db.transaction() as tx:
        tx.execute("SELECT pg_advisory_xact_lock(hashtext('thesistrace-current-schema'))")
        if tx.execute("SELECT current_user AS name").fetchone()["name"] != "thesistrace_owner":
            raise ValueError("Owner maintenance required")
        version = tx.execute(
            "SELECT fingerprint FROM thesistrace_meta.schema_contract WHERE singleton FOR UPDATE"
        ).fetchone()["fingerprint"]
        if version not in (SOURCE, TARGET):
            raise ValueError("Unsupported source grant migration version")
        constraint = tx.execute(
            "SELECT convalidated FROM pg_constraint WHERE conrelid="
            "'research_runs.owner_receipts'::regclass AND conname='owner_receipts_source_grants'"
        ).fetchone()
        if bool(constraint and constraint["convalidated"]) != (version == TARGET):
            raise ValueError("Source grant storage differs from recorded version")
        report = {"migration": MIGRATION, "source": SOURCE, "target": TARGET}
        if version == TARGET:
            return {**report, "status": "already_current"}
        verify_management(tx, previous_schemas(), installed=True)
        if not apply:
            return {**report, "status": "validated"}
        tx.execute(
            "LOCK TABLE research_runs.runs,research_runs.admission_requests,"
            "research_runs.owner_receipts,"
            "research_batches.batches,daily_tracks.tracks IN SHARE ROW EXCLUSIVE MODE"
        )
        counts = backfill(tx)
        tx.execute(ddl())
        tx.execute(
            "INSERT INTO thesistrace_meta.migration_history(id,source_fingerprint,"
            "target_fingerprint,"
            "updated_rows) VALUES(%s,%s,%s,%s)",
            (MIGRATION, SOURCE, TARGET, sum(counts.values())),
        )
        tx.execute(
            "UPDATE thesistrace_meta.schema_contract SET fingerprint=%s WHERE singleton", (TARGET,)
        )
        return {**report, "status": "applied", "updated": counts}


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
        parser.error("Supply a verified database backup before applying")
    db = PostgresDatabase(CoreSettings.from_environment().database_url)
    db.open()
    try:
        print(json.dumps(migrate(db, apply=args.apply)))
    finally:
        db.close()


if __name__ == "__main__":
    main()
