"""Preserve released Rank IC values and index the horizons selected by each experiment."""

import argparse
import json
import os
from dataclasses import replace
from importlib.resources import files
from pathlib import Path

from thesistrace._postgres import PostgresDatabase
from thesistrace._postgres.schema import _fingerprint
from thesistrace.migrations.published_generations_0012 import target_schemas as previous_schemas

SOURCE = "f7ebbe1a74c9a5837ebdcc1e1fd025ff3b4c36f702259d10bb3ea5cd9810c3a2"
TARGET = "afe99af33e9ff9d87c7e9a82f73d10d0ddb471d8fc7160f283e8c04620e70e35"
MIGRATION = "0013_factor_metric_horizons"
CONSTRAINT = "runs_key_metrics_check"


def _constraint(statement):
    start = statement.index("    CONSTRAINT " + CONSTRAINT)
    return statement[start : statement.index("\n);", start)].split(",\n    CONSTRAINT", 1)[0]


def target_schemas():
    check = files(__package__).joinpath("0013-factor-metrics.sql").read_text().rstrip()
    return tuple(
        replace(schema, statement=schema.statement.replace(_constraint(schema.statement), check))
        if schema.name == "research_runs"
        else schema
        for schema in previous_schemas()
    )


def _check_shape(tx, table, name):
    row = tx.execute(
        "SELECT pg_get_constraintdef(oid) AS definition, convalidated FROM pg_constraint "
        "WHERE conrelid=%s::regclass AND conname=%s",
        (table, name),
    ).fetchone()
    if row is None or not row["convalidated"]:
        raise ValueError("Missing or unvalidated metrics constraint")
    return row["definition"]


def migrate(database: PostgresDatabase, *, apply=False) -> dict:
    source, target = previous_schemas(), target_schemas()
    if (_fingerprint(source), _fingerprint(target)) != (SOURCE, TARGET):
        raise ValueError("Factor metric migration definitions differ from this release")
    with database.transaction() as tx:
        tx.execute("SELECT pg_advisory_xact_lock(hashtext('thesistrace-current-schema'))")
        if tx.execute("SELECT current_user AS name").fetchone()["name"] != "thesistrace_owner":
            raise ValueError("Owner maintenance required")
        version = tx.execute(
            "SELECT fingerprint FROM thesistrace_meta.schema_contract WHERE singleton FOR UPDATE"
        ).fetchone()["fingerprint"]
        if version not in {SOURCE, TARGET}:
            raise ValueError("Unsupported Factor metric migration source")

        def validate(definitions):
            schema = next(item for item in definitions if item.name == "research_runs")
            check = _constraint(schema.statement)
            tx.execute(
                "CREATE TEMP TABLE expected_metrics(key_metrics jsonb,immutable_input jsonb,"
                + check
                + ") ON COMMIT DROP"
            )
            if _check_shape(tx, "expected_metrics", CONSTRAINT) != _check_shape(
                tx,
                "research_runs.runs",
                CONSTRAINT,
            ):
                raise ValueError("Live Rank IC constraint differs from recorded release")
            tx.execute("DROP TABLE expected_metrics")

        validate(target if version == TARGET else source)
        report = {"migration": MIGRATION, "source": SOURCE, "target": TARGET}
        if version == TARGET:
            return {**report, "status": "already_current"}
        if not apply:
            return {**report, "status": "validated"}
        tx.execute("ALTER TABLE research_runs.runs DROP CONSTRAINT runs_key_metrics_check")
        count = tx.execute("""
            UPDATE research_runs.runs SET key_metrics=key_metrics || jsonb_build_object(
                'rank_ic_by_horizon', jsonb_build_object(
                    '1',key_metrics->'one_session_rank_ic','5',key_metrics->'five_session_rank_ic',
                    '20',key_metrics->'twenty_session_rank_ic'))
            WHERE key_metrics->>'research_kind'='factor_evaluation'
        """).rowcount
        tx.execute(
            "ALTER TABLE research_runs.runs ADD "
            + files(__package__).joinpath("0013-factor-metrics.sql").read_text()
        )
        validate(target)
        tx.execute(
            "CREATE TABLE IF NOT EXISTS thesistrace_meta.migration_history (id text PRIMARY KEY,"
            "source_fingerprint text NOT NULL,target_fingerprint text NOT NULL,"
            "updated_rows integer NOT NULL,applied_at timestamptz NOT NULL DEFAULT now())"
        )
        tx.execute(
            "INSERT INTO thesistrace_meta.migration_history "
            "(id,source_fingerprint,target_fingerprint,updated_rows) VALUES (%s,%s,%s,%s)",
            (MIGRATION, SOURCE, TARGET, count),
        )
        tx.execute(
            "UPDATE thesistrace_meta.schema_contract SET fingerprint=%s WHERE singleton", (TARGET,)
        )
        return {**report, "status": "applied", "updated_rows": count}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--database-backup", type=Path)
    args = parser.parse_args()
    if args.apply and (
        not args.database_backup
        or not args.database_backup.is_file()
        or args.database_backup.stat().st_size == 0
    ):
        parser.error("Provide a verified PostgreSQL backup before --apply")
    database = PostgresDatabase(os.environ["THESISTRACE_DATABASE_URL"])
    database.open()
    try:
        print(json.dumps(migrate(database, apply=args.apply)))
    finally:
        database.close()


if __name__ == "__main__":
    main()
