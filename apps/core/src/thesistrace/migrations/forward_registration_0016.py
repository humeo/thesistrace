"""Upgrade tracking coordinates so a strategy can start from a new cash account."""

import argparse
import json
from dataclasses import replace
from importlib.resources import files
from pathlib import Path
from uuid import uuid4

from thesistrace._postgres import PostgresDatabase
from thesistrace._postgres.schema import _fingerprint
from thesistrace.entrypoints.runtime import CoreSettings
from thesistrace.migrations.financial_indicator import _shape
from thesistrace.migrations.research_management_0015 import TARGET as SOURCE
from thesistrace.migrations.research_management_0015 import target_schemas as previous_schemas

MIGRATION = "0016_forward_registration"
TARGET = "26e21630b541ccbeaa636eefe957371f557145b92d0a991bffddd14380e9ae73"


def ddl():
    return files(__package__).joinpath("0016-forward-registration.sql").read_text()


def target_schemas():
    return tuple(
        replace(d, statement=d.statement + "\n" + ddl()) if d.name == "daily_tracks" else d
        for d in previous_schemas()
    )


def _verify(tx, definitions):
    statement = next(d.statement for d in definitions if d.name == "daily_tracks")
    # The release also installs a foreign key on research_runs. Only create the
    # reference copies of tables owned by the tracking schema.
    external = statement.index("ALTER TABLE ONLY research_runs.start_tracking_receipts")
    statement = statement[:external] + statement[statement.index(";", external) + 1 :]
    name = "migration_0016_" + uuid4().hex
    tx.execute(
        statement.replace("daily_tracks.", name + ".").replace(
            "CREATE SCHEMA daily_tracks;", f"CREATE SCHEMA {name};"
        )
    )
    for table in ("tracks", "session_progressions", "session_checkpoints"):
        columns, constraints = _shape(tx, f"{name}.{table}")
        actual, checks = _shape(tx, f"daily_tracks.{table}")
        if actual != columns or checks != sorted(
            (c.replace(name + ".", "daily_tracks."), v) for c, v in constraints
        ):
            raise ValueError(f"Tracking table {table} differs from released contract")
    tx.execute(f"DROP SCHEMA {name} CASCADE")


def migrate(db, *, apply=False):
    previous, target = previous_schemas(), target_schemas()
    if (_fingerprint(previous), _fingerprint(target)) != (SOURCE, TARGET):
        raise ValueError("Unexpected tracking schema definitions")
    with db.transaction() as tx:
        tx.execute("SELECT pg_advisory_xact_lock(hashtext('thesistrace-current-schema'))")
        if tx.execute("SELECT current_user AS role").fetchone()["role"] != "thesistrace_owner":
            raise ValueError("Owner maintenance required")
        version = tx.execute(
            "SELECT fingerprint FROM thesistrace_meta.schema_contract WHERE singleton FOR UPDATE"
        ).fetchone()["fingerprint"]
        if version not in (SOURCE, TARGET):
            raise ValueError("Unsupported tracking migration source")
        tx.execute("LOCK TABLE daily_tracks.tracks IN SHARE ROW EXCLUSIVE MODE")
        _verify(tx, target if version == TARGET else previous)
        count = tx.execute("SELECT count(*) n FROM daily_tracks.tracks").fetchone()["n"]
        report = {"migration": MIGRATION, "source": SOURCE, "target": TARGET, "tracks": count}
        if version == TARGET or not apply:
            return {**report, "status": "already_current" if version == TARGET else "validated"}
        tx.execute(ddl())
        _verify(tx, target)
        tx.execute(
            "INSERT INTO "
            "thesistrace_meta.migration_history(id,source_fingerprint,"
            "target_fingerprint,updated_rows) "
            "VALUES(%s,%s,%s,%s)",
            (MIGRATION, SOURCE, TARGET, count),
        )
        tx.execute(
            "UPDATE thesistrace_meta.schema_contract SET fingerprint=%s WHERE singleton", (TARGET,)
        )
        return {**report, "status": "applied"}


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
