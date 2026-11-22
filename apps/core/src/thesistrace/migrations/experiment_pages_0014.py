"""Index scalar metrics from verified published reports and enable stable result pages."""

import argparse
import json
from dataclasses import replace
from importlib.resources import files
from pathlib import Path
from uuid import uuid4

import boto3
from psycopg import sql
from psycopg.types.json import Jsonb

from thesistrace._postgres import PostgresDatabase
from thesistrace._postgres.schema import _fingerprint
from thesistrace.entrypoints.runtime import CoreSettings
from thesistrace.migrations.factor_metrics_0013 import target_schemas as previous_schemas
from thesistrace.migrations.financial_indicator import _shape
from thesistrace.migrations.research_search_0010 import _EXTENSION, _catalog
from thesistrace.publication import Publication, PublishedRef, publication_request_config
from thesistrace.research_run.reporting import published_metric_values

SOURCE = "b10b6368c51d51f66197cb26c4be94b98ab723a99b858e2ed6f5f4b3436f6cd4"
TARGET = "cd8f3a81190f03e7685aab6e46e1066911210df38b7406d1dd66f77ed4943f4a"
MIGRATION = "0014_experiment_result_pages"
TABLES = ("list_snapshots", "list_snapshot_rows")


def ddl():
    return files(__package__).joinpath("0014-experiment-pages.sql").read_text()


def target_schemas():
    return tuple(
        replace(d, statement=d.statement + "\n" + ddl()) if d.name == "research_runs" else d
        for d in previous_schemas()
    )


def verify(tx, definitions, *, current):
    statement = next(d.statement for d in definitions if d.name == "research_runs")
    expected = "migration_0014_" + uuid4().hex
    tx.execute(
        statement.replace(_EXTENSION, "")
        .replace("CREATE SCHEMA research_runs;", f"CREATE SCHEMA {expected};")
        .replace("research_runs.", expected + ".")
        .replace(expected + ".gin_trgm_ops", "research_runs.gin_trgm_ops")
    )
    if _catalog(tx, expected) != _catalog(tx, "research_runs"):
        raise ValueError("Experiment storage differs from the released contract")
    for name in TABLES:
        table = "research_runs." + name
        present = tx.execute("SELECT to_regclass(%s) AS name", (table,)).fetchone()["name"]
        if bool(present) != current:
            raise ValueError("Unexpected list snapshot table")
        if current:
            columns, constraints = _shape(tx, table)
            expected_columns, expected_constraints = _shape(tx, expected + "." + name)
            if columns != expected_columns or constraints != [
                (value.replace(expected + ".", "research_runs."), valid)
                for value, valid in expected_constraints
            ]:
                raise ValueError("Snapshot table differs from the released contract")
    if (
        current
        and not tx.execute(
            "SELECT 1 FROM pg_index "
            "WHERE indexrelid=to_regclass('research_runs.list_snapshots_expiry') "
            "AND indisvalid AND indisready AND pg_get_indexdef(indexrelid,1,true)='expires_at' "
            "AND indrelid='research_runs.list_snapshots'::regclass"
        ).fetchone()
    ):
        raise ValueError("Snapshot expiry index is invalid")
    tx.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(sql.Identifier(expected)))


def migrate(database, publication, *, apply=False):
    source, target = previous_schemas(), target_schemas()
    if (_fingerprint(source), _fingerprint(target)) != (SOURCE, TARGET):
        raise ValueError("Unexpected migration definitions")
    report = dict(migration=MIGRATION, source=SOURCE, target=TARGET)
    with database.transaction() as tx:
        tx.execute("SELECT pg_advisory_xact_lock(hashtext('thesistrace-current-schema'))")
        if tx.execute("SELECT current_user AS name").fetchone()["name"] != "thesistrace_owner":
            raise ValueError("Owner maintenance required")
        version = tx.execute(
            "SELECT fingerprint FROM thesistrace_meta.schema_contract WHERE singleton FOR UPDATE"
        ).fetchone()["fingerprint"]
        if version not in {SOURCE, TARGET}:
            raise ValueError("Unsupported experiment metrics migration source")
        tx.execute("LOCK TABLE research_runs.runs IN SHARE ROW EXCLUSIVE MODE")
        verify(tx, target if version == TARGET else source, current=version == TARGET)
        if version == TARGET:
            return {**report, "status": "already_current"}
        if apply:
            tx.execute(ddl())
        count = 0
        with tx.cursor(name="published_experiments") as cursor:
            cursor.execute(
                "SELECT id,result_manifest_sha256,result_provenance FROM research_runs.runs "
                "WHERE immutable_input ? 'research_plan' AND status='succeeded' ORDER BY id"
            )
            for row in cursor:
                ref = PublishedRef(
                    kind="research.result",
                    manifest_sha256=row["result_manifest_sha256"],
                    provenance=row["result_provenance"],
                )
                bundle = publication.read_selected_in_transaction(
                    tx, ref, frozenset({"research_report"})
                )
                metrics = published_metric_values(
                    json.loads(bundle.payloads["research_report"].content)
                )
                if apply:
                    tx.execute(
                        "UPDATE research_runs.runs SET report_metrics=%s WHERE id=%s",
                        (Jsonb(metrics), row["id"]),
                    )
                count += 1
        if not apply:
            return {**report, "status": "validated", "reports": count}
        verify(tx, target, current=True)
        if tx.execute("SELECT to_regrole('core_runtime') role").fetchone()["role"]:
            tx.execute(
                "GRANT SELECT, INSERT, UPDATE, DELETE ON research_runs.list_snapshots, "
                "research_runs.list_snapshot_rows TO core_runtime"
            )
        tx.execute(
            "CREATE TABLE IF NOT EXISTS thesistrace_meta.migration_history "
            "(id text PRIMARY KEY,source_fingerprint text NOT NULL,"
            "target_fingerprint text NOT NULL,"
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
        return {**report, "status": "applied", "reports": count}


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
    settings = CoreSettings.from_environment()
    database = PostgresDatabase(settings.database_url)
    database.open()
    try:
        s3 = boto3.client(
            "s3",
            endpoint_url=settings.s3_endpoint_url,
            aws_access_key_id=settings.s3_access_key_id,
            aws_secret_access_key=settings.s3_secret_access_key,
            region_name=settings.s3_region,
            config=publication_request_config(),
        )
        try:
            print(
                json.dumps(
                    migrate(
                        database,
                        Publication(database, s3, bucket=settings.s3_bucket),
                        apply=args.apply,
                    )
                )
            )
        finally:
            s3.close()
    finally:
        database.close()


if __name__ == "__main__":
    main()
