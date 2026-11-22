"""Index proven Dataset publications so an older retained snapshot can be selected by ID."""

from __future__ import annotations

import argparse
import json
import os
from dataclasses import replace
from importlib.resources import files
from pathlib import Path

from thesistrace._postgres import PostgresDatabase
from thesistrace._postgres.schema import _fingerprint
from thesistrace.data.head_store import MountedDatasetHeadStore
from thesistrace.data.lifecycle import lock_data_lifecycle
from thesistrace.migrations.billing_0011 import release_schemas
from thesistrace.migrations.financial_indicator import _shape

SOURCE = "702d259e8393f789b1ac8a04e6192d443ccd56a46647e02a238b1ea0220e762e"
TARGET = "c65ed0a6ef96bce1e5c68c9cf403734a189199d5b3f72adf09edfc6f0d6cfc55"
MIGRATION = "0012_published_generations"
TABLE = "data.published_generations"

# Prepared candidates alone prove no publication. Historical run admission did
# verify the mounted Head before writing its immutable data_admission facts.
HISTORICAL_REFS = """
    SELECT generation_manifest_sha256 AS ref, prepared_at AS observed
    FROM data.bootstrap_operations WHERE status='succeeded'
    UNION ALL SELECT generation_manifest_sha256, updated_at FROM data.refresh_operations
        WHERE status='succeeded' AND outcome IN ('published','no_change','degraded')
    UNION ALL SELECT published_generation_manifest_sha256, published_at
        FROM data.financial_refresh_operations
    UNION ALL SELECT composed_generation_manifest_sha256, publication_head_moved_at
        FROM data.financial_refresh_operations WHERE publication_head_moved_at IS NOT NULL
    UNION ALL SELECT published_generation_manifest_sha256, published_at
        FROM data.financial_daily_refresh_operations
    UNION ALL SELECT composed_generation_manifest_sha256, publication_head_moved_at
        FROM data.financial_daily_refresh_operations WHERE publication_head_moved_at IS NOT NULL
    UNION ALL SELECT published_generation_manifest_sha256, published_at
        FROM data.industry_refresh_operations
    UNION ALL SELECT composed_generation_manifest_sha256, publication_head_moved_at
        FROM data.industry_refresh_operations WHERE publication_head_moved_at IS NOT NULL
    UNION ALL SELECT immutable_input #>> '{data_admission,generation_manifest_sha256}', created_at
        FROM research_runs.runs
"""


def target_schemas():
    ddl = files(__package__).joinpath("0012-published-generations.sql").read_text()
    return tuple(replace(d, statement=d.statement.rstrip() + "\n\n" + ddl)
                 if d.name == "data" else d for d in release_schemas("0011-target.zip"))


def migrate(database: PostgresDatabase, mount: Path, *, apply: bool = False) -> dict:
    ddl = files(__package__).joinpath("0012-published-generations.sql").read_text()
    source = release_schemas("0011-target.zip")
    target = target_schemas()
    if (_fingerprint(source), _fingerprint(target)) != (SOURCE, TARGET):
        raise ValueError("Published Generation migration definitions do not match this release")
    with database.transaction() as tx:
        tx.execute("SELECT pg_advisory_xact_lock(hashtext('thesistrace-current-schema'))")
        lock_data_lifecycle(tx)
        if tx.execute("SELECT current_user AS name").fetchone()["name"] != "thesistrace_owner":
            raise ValueError("Owner maintenance required")
        version = tx.execute(
            "SELECT fingerprint FROM thesistrace_meta.schema_contract WHERE singleton FOR UPDATE"
        ).fetchone()["fingerprint"]
        if version not in {SOURCE, TARGET}:
            raise ValueError("Unsupported Published Generation migration source")
        present = tx.execute("SELECT to_regclass(%s) present", (TABLE,)).fetchone()["present"]
        if (present is not None) != (version == TARGET):
            raise ValueError("Published Generation table disagrees with recorded version")
        report = {"migration": MIGRATION, "source": SOURCE, "target": TARGET}
        if version == SOURCE and not apply:
            return {**report, "status": "validated"}
        tx.execute(ddl.replace("CREATE TABLE data.", "CREATE TEMP TABLE ").replace(
            ");", ") ON COMMIT DROP;",
        ))
        if version == SOURCE:
            tx.execute(ddl)
            if tx.execute("SELECT to_regrole('core_runtime') role").fetchone()["role"]:
                tx.execute("GRANT SELECT, INSERT ON data.published_generations TO core_runtime")
                tx.execute("GRANT USAGE ON SEQUENCE data.published_generations_ordinal_seq "
                           "TO core_runtime")
            tx.execute(
                "INSERT INTO data.published_generations(manifest_sha256) SELECT ref FROM ("
                + HISTORICAL_REFS + ") proven WHERE ref IS NOT NULL "
                "GROUP BY ref ORDER BY min(observed), ref"
            )
            head = MountedDatasetHeadStore(mount).current_pointer()
            if head:
                tx.execute(
                     "INSERT INTO data.published_generations"
                    "(manifest_sha256,benchmark_snapshot_sha256) "
                    "VALUES (%s,%s) ON CONFLICT (manifest_sha256) DO UPDATE "
                    "SET benchmark_snapshot_sha256=EXCLUDED.benchmark_snapshot_sha256",
                    (head.generation_manifest_sha256, head.benchmark_snapshot_sha256),
                )
        shape = _shape(tx, TABLE)
        identity = tx.execute("SELECT attidentity FROM pg_attribute WHERE attrelid=%s::regclass "
                              "AND attname='ordinal'", (TABLE,)).fetchone()
        if shape != _shape(tx, "pg_temp.published_generations") or identity != {"attidentity": "a"}:
            raise ValueError("Published Generation structure is invalid")
        count = tx.execute("SELECT count(*) n FROM data.published_generations").fetchone()["n"]
        if version == TARGET:
            return {**report, "status": "already_current", "publications": count}
        tx.execute(
            "CREATE TABLE IF NOT EXISTS thesistrace_meta.migration_history (id text PRIMARY KEY, "
            "source_fingerprint text NOT NULL, target_fingerprint text NOT NULL, "
            "updated_rows integer NOT NULL, applied_at timestamptz NOT NULL DEFAULT now())"
        )
        tx.execute(
            "INSERT INTO thesistrace_meta.migration_history "
            "(id,source_fingerprint,target_fingerprint,updated_rows) VALUES (%s,%s,%s,%s)",
            (MIGRATION, SOURCE, TARGET, count),
        )
        tx.execute("UPDATE thesistrace_meta.schema_contract SET fingerprint=%s WHERE singleton",
                   (TARGET,))
        return {**report, "status": "applied", "publications": count}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--database-backup", type=Path)
    parser.add_argument("--data-mount", type=Path, required=True)
    args = parser.parse_args()
    if args.apply and (not args.database_backup or not args.database_backup.is_file()
                       or args.database_backup.stat().st_size == 0):
        parser.error("Provide a verified PostgreSQL backup before --apply")
    database = PostgresDatabase(os.environ["THESISTRACE_DATABASE_URL"])
    database.open()
    try:
        print(json.dumps(migrate(database, args.data_mount, apply=args.apply)))
    finally:
        database.close()


if __name__ == "__main__":
    main()
