"""Publish verified read projections while preserving each original research identity."""

import argparse
import json
from dataclasses import replace
from functools import partial
from importlib.resources import files
from pathlib import Path

import boto3
from psycopg.types.json import Jsonb

from thesistrace._postgres import PostgresDatabase
from thesistrace._postgres.schema import _fingerprint
from thesistrace.entrypoints.runtime import CoreSettings
from thesistrace.migrations.archived_settlement import experiment_segments, verified_buys
from thesistrace.migrations.historical_plans import archived_portfolio, historical_plan
from thesistrace.migrations.source_grants_0017 import TARGET as SOURCE
from thesistrace.migrations.source_grants_0017 import target_schemas as previous_schemas
from thesistrace.publication import JsonPayload, Publication, PublishedRef
from thesistrace.research_run.reporting import factor_report, published_metric_values
from thesistrace.research_run.versions import bind_version

MIGRATION = "0018_research_versions"
TARGET = "9c5d27377e9bc2bbb59954c364dfcafaafd3bcc553e8fd3ec653f480a78837d2"


def ddl():
    return files(__package__).joinpath("0018-research-versions.sql").read_text()


def target_schemas():
    return tuple(
        replace(s, statement=s.statement + "\n" + ddl()) if s.name == "research_runs" else s
        for s in previous_schemas()
    )


def payloads(tx, publication, ref, names):
    bundle = publication.read_selected_in_transaction(tx, ref, frozenset(names))
    return {key: json.loads(value.content) for key, value in bundle.payloads.items()}


def published_data(tx, original):
    generation = original["data_admission"]["generation_manifest_sha256"]
    known = tx.execute(
        "SELECT 1 FROM data.published_generations WHERE manifest_sha256=%s", (generation,)
    ).fetchone()
    if not known:
        raise ValueError("Original published market generation is missing: " + generation)
    return generation


def verify_objects(tx, publication, ref):
    """Validate each retained shard against the signed inventory, one shard at a time."""
    from thesistrace.publication.service import PublicationPayloadExpired

    with publication.verified_read_scope(tx, ref):
        names = publication.payload_names_in_transaction(tx, ref)
        for name in names:
            try:
                publication.read_selected_in_transaction(tx, ref, frozenset({name}))
            except PublicationPayloadExpired:
                continue
    return names


def saved_report(tx, publication, ref, frozen, replay):
    names = verify_objects(tx, publication, ref)
    if "research_report" in names:
        return payloads(tx, publication, ref, ["research_report"])["research_report"], True
    if frozen.definition["task"]["kind"] == "factor_evaluation":
        periods = payloads(tx, publication, ref, ["factor_period_statistics"])[
            "factor_period_statistics"
        ]
        return factor_report(frozen, periods).value, False
    data = payloads(
        tx,
        publication,
        ref,
        ["strategy_summary", "terminal_strategy_state", "strategy_daily_observations"],
    )
    parts = data["strategy_daily_observations"]["partitions"]
    sessions = [parts[0]["first_session"], parts[-1]["last_session"]]
    summary, terminal = data["strategy_summary"], data["terminal_strategy_state"]
    return original_portfolio(
        tx,
        publication,
        ref,
        frozen,
        sessions,
        terminal,
        summary["metrics"],
        summary["initial_cash_cny"],
        replay=replay,
    ), False


def original_portfolio(
    tx,
    publication,
    ref,
    frozen,
    sessions,
    terminal,
    metrics,
    initial,
    *,
    baseline_at=None,
    settlement_ref=None,
    replay=None,
):
    from thesistrace.publication.service import PublicationPayloadExpired
    from thesistrace.research_kernel.strategy import strategy_event_id
    from thesistrace.research_run.reporting import pending_assets
    from thesistrace.strategy_evidence import StrategyFillsQuery, read_strategy_event_page

    last = sessions[-1]
    day = terminal["last_daily_observation"]
    cutoff = day.get("open_as_of") or last + "T09:30:00+08:00"
    query = StrategyFillsQuery(
        section="strategy_fills", start_session=last, end_session=last, limit=50
    )
    locked = {}
    cursor = None
    try:
        while True:
            page = read_strategy_event_page(
                publication, settlement_ref or ref, query=query, after=cursor, transaction=tx
            )
            for row in page.rows:
                if row["side"] == "buy":
                    key = row["instrument_id"]
                    locked[key] = locked.get(key, 0) + row["quantity"]
            if not page.next_after:
                break
            cursor = page.next_after
    except PublicationPayloadExpired:
        if day["rebalance"] and day["holdings_count"]:
            from thesistrace.research_run.reports import _terminal_positions

            positions = terminal.get("positions")
            if positions is None:
                positions = _terminal_positions(publication, ref)
            # A position first opened today is fully locked. For an older position
            # the signed terminal state does not record the quantity bought today.
            locked = {
                item["instrument_id"]: item["execution_shares"]
                if item["holding_cycle_started_session"] == last
                else None
                for item in positions
            }
            if any(v is None for v in locked.values()) and replay is not None:
                recovered = verified_buys(tx, settlement_ref or ref, last, replay())
                if recovered is not None:
                    locked = recovered
    if terminal.get("pending_target") and "positions" not in terminal:
        from thesistrace.research_run.reports import _terminal_positions

        terminal = {**terminal, "positions": list(_terminal_positions(publication, ref))}
    report = archived_portfolio(
        frozen,
        sessions,
        terminal,
        metrics,
        initial=initial,
        baseline_at=baseline_at,
        cutoff=cutoff,
        locked=locked,
        pending_assets=pending_assets(terminal),
    )
    if terminal.get("pending_target"):
        report["pending_target_id"] = strategy_event_id(
            "target", terminal["contract_checksum"], terminal["pending_target"]["decision_session"]
        )
    return report


def project(tx, publication, ref, report, data_ref, *, rows_ref=None):
    header = publication.prepare(
        kind="research.header",
        payloads={"research_report": JsonPayload(report)},
        provenance={"source": ref.manifest_sha256, "migration": MIGRATION},
    )
    header_ref = publication.record(tx, header).manifest_sha256
    bind_version(tx, ref.manifest_sha256, header_ref, rows_ref or ref.manifest_sha256, data_ref)


def experiments(tx, publication, apply, settings):
    total = 0
    with tx.cursor(name="migrate_research_experiments") as items:
        items.execute(
            "SELECT id,immutable_input,result_manifest_sha256,result_provenance,status "
            "FROM research_runs.runs ORDER BY id"
        )
        for row in items:
            original = row["immutable_input"]
            try:
                frozen = historical_plan(
                    original,
                    original["research_plan"]["run"]["data_ref"]
                    if original.get("research_plan")
                    else published_data(tx, original),
                )
                digest = row["result_manifest_sha256"]
                metrics = None
                if digest:
                    ref = PublishedRef(digest, "research.result", row["result_provenance"])
                    report, current = saved_report(
                        tx,
                        publication,
                        ref,
                        frozen,
                        partial(experiment_segments, settings, original, row["id"]),
                    )
                    metrics = published_metric_values(report)
                    if apply:
                        if current:
                            bind_version(tx, digest, digest, digest, frozen.run["data_ref"])
                        else:
                            project(tx, publication, ref, report, frozen.run["data_ref"])
                if apply:
                    tx.execute(
                        "UPDATE research_runs.runs SET immutable_input=jsonb_set("
                        "immutable_input,'{research_plan}',%s),report_metrics=COALESCE(%s,"
                        "report_metrics) "
                        "WHERE id=%s",
                        (
                            Jsonb(frozen.model_dump(mode="json")),
                            Jsonb(metrics) if metrics is not None else None,
                            row["id"],
                        ),
                    )
                total += 1
            except (KeyError, TypeError, ValueError) as error:
                raise ValueError(f"Experiment {row['id']} cannot be migrated: {error}") from error
    return total


def migrate(db, publication, settings, *, apply=False):
    if (_fingerprint(previous_schemas()), _fingerprint(target_schemas())) != (SOURCE, TARGET):
        raise ValueError("Research version migration definition changed")
    with publication.staging(), db.transaction() as tx:
        tx.execute("SELECT pg_advisory_xact_lock(hashtext('thesistrace-current-schema'))")
        if tx.execute("SELECT current_user AS role").fetchone()["role"] != "thesistrace_owner":
            raise ValueError("Owner maintenance required")
        version = tx.execute(
            "SELECT fingerprint FROM thesistrace_meta.schema_contract WHERE singleton FOR UPDATE"
        ).fetchone()["fingerprint"]
        exists = tx.execute(
            "SELECT to_regclass('research_runs.result_versions') IS NOT NULL AS ok"
        ).fetchone()["ok"]
        if version not in (SOURCE, TARGET) or exists != (version == TARGET):
            raise ValueError("Unknown research version migration source or storage shape")
        report = {"migration": MIGRATION, "source": SOURCE, "target": TARGET}
        from thesistrace.migrations.experiment_pages_0014 import verify
        from thesistrace.migrations.financial_indicator import _shape

        verify(tx, target_schemas() if version == TARGET else previous_schemas(), current=True)
        if version == TARGET:
            tx.execute(
                ddl().replace(
                    "research_runs.result_versions", "research_runs.migration_expected_versions"
                )
            )
            if _shape(tx, "research_runs.migration_expected_versions") != _shape(
                tx, "research_runs.result_versions"
            ):
                raise ValueError("Published document references differ from the release schema")
            tx.execute("DROP TABLE research_runs.migration_expected_versions")
            validate_counts(tx)
            with tx.cursor(name="verify_retained_research_objects") as documents:
                documents.execute(
                    "SELECT m.sha256,m.kind,convert_from(m.manifest_bytes,'UTF8')::jsonb"
                    "->'provenance' AS provenance FROM publication.manifests m JOIN ("
                    "SELECT public_ref AS ref FROM research_runs.result_versions UNION "
                    "SELECT header_ref FROM research_runs.result_versions UNION "
                    "SELECT rows_ref FROM research_runs.result_versions) r ON r.ref=m.sha256"
                )
                for row in documents:
                    verify_objects(
                        tx, publication, PublishedRef(row["sha256"], row["kind"], row["provenance"])
                    )
            return {**report, "status": "already_current"}
        tx.execute(
            "LOCK TABLE research_runs.runs,daily_tracks.tracks,daily_tracks.session_progressions,"
            "daily_tracks.session_checkpoints IN SHARE ROW EXCLUSIVE MODE"
        )
        outstanding = tx.execute(
            "SELECT id FROM research_runs.runs WHERE NOT (immutable_input ? 'research_plan') "
            "AND status IN ('queued','running','cancelling') LIMIT 1"
        ).fetchone()
        if outstanding:
            raise ValueError(f"Finish outstanding historical experiment {outstanding['id']} first")
        if apply:
            tx.execute(ddl())
        counts = {"experiments": experiments(tx, publication, apply, settings)}
        from thesistrace.migrations.historical_tracking import migrate_tracks
        from thesistrace.migrations.verify_tracking_prefix import PrefixVerification

        counts.update(
            migrate_tracks(
                tx, publication, apply, PrefixVerification(db, publication, settings), settings
            )
        )
        if not apply:
            return {**report, "status": "validated", **counts}
        validate_counts(tx)
        if tx.execute("SELECT to_regrole('core_runtime') AS role").fetchone()["role"]:
            tx.execute(
                "GRANT SELECT,INSERT,DELETE ON research_runs.result_versions TO core_runtime"
            )
        tx.execute(
            "CREATE TABLE IF NOT EXISTS thesistrace_meta.migration_history (id text PRIMARY KEY,"
            "source_fingerprint text NOT NULL,target_fingerprint text NOT NULL,updated_rows "
            "integer NOT NULL,applied_at timestamptz NOT NULL DEFAULT now())"
        )
        tx.execute(
            "INSERT INTO thesistrace_meta.migration_history "
            "(id,source_fingerprint,target_fingerprint,updated_rows) VALUES (%s,%s,%s,%s)",
            (MIGRATION, SOURCE, TARGET, counts["experiments"] + counts["publications"]),
        )
        tx.execute(
            "UPDATE thesistrace_meta.schema_contract SET fingerprint=%s WHERE singleton", (TARGET,)
        )
        return {**report, "status": "applied", **counts}


def validate_counts(tx):
    missing = tx.execute(
        "SELECT count(*) AS n FROM (SELECT result_manifest_sha256 AS ref "
        "FROM research_runs.runs WHERE result_manifest_sha256 IS NOT NULL "
        "UNION ALL SELECT manifest_sha256 FROM daily_tracks.session_checkpoints) ids "
        "WHERE NOT EXISTS(SELECT FROM research_runs.result_versions v WHERE v.public_ref=ids.ref)"
    ).fetchone()["n"]
    if missing:
        raise ValueError(f"{missing} published results have no verified read projection")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--database-backup", type=Path)
    parser.add_argument("--object-backup", type=Path)
    args = parser.parse_args()
    if args.apply and any(
        not path or not path.is_file() or not path.stat().st_size
        for path in (args.database_backup, args.object_backup)
    ):
        parser.error("Provide verified PostgreSQL and object-storage backups before applying")
    settings = CoreSettings.from_environment()
    db = PostgresDatabase(settings.database_url)
    db.open()
    try:
        s3 = boto3.client(
            "s3",
            endpoint_url=settings.s3_endpoint_url,
            region_name=settings.s3_region,
            aws_access_key_id=settings.s3_access_key_id,
            aws_secret_access_key=settings.s3_secret_access_key,
        )
        print(
            json.dumps(
                migrate(
                    db, Publication(db, s3, bucket=settings.s3_bucket), settings, apply=args.apply
                )
            )
        )
    finally:
        db.close()


if __name__ == "__main__":
    main()
