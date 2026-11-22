"""Preserve the inception account, checkpoint chain and actual report clock."""

import json
from decimal import Decimal
from functools import partial

from psycopg.types.json import Jsonb

from thesistrace.publication import PublishedRef
from thesistrace.publication.service import decode_compressed_json
from thesistrace.research_authoring.catalog import DATA_SOURCE
from thesistrace.research_errors import ResearchOperationError
from thesistrace.research_kernel.strategy import strategy_metrics_from_state
from thesistrace.research_run.execution import ResearchExecutionError
from thesistrace.research_run.reporting import report_tables
from thesistrace.research_run.result import portfolio_table_payloads
from thesistrace.research_run.versions import bind_version

from .archived_settlement import experiment_segments, tracking_segments
from .historical_plans import historical_plan
from .research_versions_0018 import MIGRATION, original_portfolio, project, verify_objects


def inception_row(terminal):
    day = terminal["last_daily_observation"]
    return {
        **{
            key: day[key]
            for key in (
                "session",
                "gross_nav",
                "net_nav",
                "net_cash",
                "close_risk_nav_cny",
                "holdings_count",
                "maximum_single_name_weight",
            )
        },
        "transaction_cost_cny": "0",
        "upper_limit_buy_rejections": 0,
        "lower_limit_sell_rejections": 0,
        "suspension_rejections": 0,
    }


def archive_track(tx, pub, track, apply, verification, settings):
    origin = track["origin"]
    initial = origin["initial_strategy_state"]
    inception = initial["session"]
    frozen = historical_plan(origin["immutable_input"], origin["seed_data_generation_id"])
    checkpoints = tx.execute(
        "SELECT manifest_sha256,predecessor_manifest_sha256,boundary_session,"
        "terminal_strategy_state,data_generation_id,provenance FROM "
        "daily_tracks.session_checkpoints "
        "WHERE track_id=%s ORDER BY boundary_session",
        (track["id"],),
    ).fetchall()
    if not checkpoints:
        raise ValueError(f"Tracking {track['id']} has no verifiable origin")
    public = {
        **origin,
        "plan_ref": frozen.plan_ref,
        "plan": frozen.definition,
        "resolved_signals": frozen.resolved_signals,
        "resolved_rules": frozen.resolved_rules,
        "signals": frozen.signals,
        "calculation_initial_state": frozen.run["initial_state"],
        "data_source_ref": DATA_SOURCE,
        "evidence_policy": frozen.evidence_policy,
        "initial_state": {
            "kind": "snapshot",
            "account_ref": "account." + checkpoints[0]["manifest_sha256"],
        },
    }
    public["evidence_policy"]["tables"].append(
        {"table": "input_versions", "retention_days": None, "renewable": False}
    )
    replay = None
    failure = None
    previous = None
    previous_checkpoint = None
    previous_generation = None
    previous_date = None
    previous_nav = initial["net_nav"]
    anchored_at = (
        initial["last_daily_observation"].get("open_as_of") or inception + "T09:30:00+08:00"
    )
    for item in checkpoints:
        ref = PublishedRef(item["manifest_sha256"], "daily-track.checkpoint", item["provenance"])
        verify_objects(tx, pub, ref)
        if item["data_generation_id"] != ref.provenance.get("data_generation_id"):
            raise ValueError(
                f"Tracking {track['id']} checkpoint data generation differs from publication"
            )
        bundle = pub.read_selected_in_transaction(tx, ref, frozenset({"checkpoint"}))
        checkpoint = decode_compressed_json(bundle.payloads["checkpoint"])
        if (
            item["predecessor_manifest_sha256"] != previous
            or item["provenance"]["daily_track_id"] != track["id"]
        ):
            raise ValueError(f"Tracking {track['id']} has an inconsistent checkpoint chain")
        if previous is None:
            terminal = checkpoint["terminal_strategy_state"]
            observations = [inception_row(terminal)]
            if terminal != initial:
                raise ValueError("Published inception differs from the frozen account")
        else:
            state = checkpoint["strategy_state"]
            terminal = state["terminal"]
            observations = state["retained_delta"]
        last = item["boundary_session"].isoformat()
        if (
            terminal != item["terminal_strategy_state"]
            or terminal["session"] != last
            or not observations
            or observations[-1]["session"] != last
        ):
            raise ValueError("Published terminal account differs from its recorded boundary")
        metrics = strategy_metrics_from_state(terminal["metric_state"])
        observation = checkpoint["tracking_observation_state"]
        nav = Decimal(terminal["net_nav"])
        metrics["net_cumulative_return"] = float(nav / Decimal(initial["net_nav"]) - 1)
        metrics["maximum_drawdown"]["value"] = float(observation["maximum_drawdown"])

        if previous is None:
            replay_fills = partial(
                experiment_segments, settings, origin["immutable_input"],
                origin["verified_result"]["research_run_id"],
            )
        else:
            replay_fills = partial(
                tracking_segments, settings, track, item, previous_checkpoint, previous_date,
                [row["session"] for row in observations],
            )

        settlement_ref = ref
        if previous is None:
            seed = origin["verified_result"]["result_manifest_sha256"]
            record = tx.execute(
                "SELECT kind,convert_from(manifest_bytes,'UTF8')::jsonb->'provenance' "
                "AS provenance FROM publication.manifests WHERE sha256=%s",
                (seed,),
            ).fetchone()
            if record:
                settlement_ref = PublishedRef(seed, record["kind"], record["provenance"])
        report = original_portfolio(
            tx,
            pub,
            ref,
            frozen,
            [inception, last],
            terminal,
            metrics,
            initial["net_nav"],
            baseline_at=anchored_at,
            settlement_ref=settlement_ref,
            replay=replay_fills,
        )
        # Tracking published since-inception return and drawdown independently of
        # the seed experiment. Its absolute fee and turnover history belong to the seed.
        ids = {"total_return", "max_drawdown"}
        report["metrics"] = [m for m in report["metrics"] if m["key"]["id"] in ids]
        report["summary"] = [m for m in report["summary"] if m["metric_id"] in ids]
        report["previous_close_nav"] = previous_nav
        report["tables"].append(
            {
                **report_tables()["input_versions"],
                "window": report["coverage"]["window"],
                "availability": "available",
                "evidence_ref": None,
                "expires_at": None,
            }
        )
        if apply:
            table_data = portfolio_table_payloads(
                observations, sorted(terminal["positions"], key=lambda p: p["instrument_id"])
            )
            prepared = pub.prepare(
                kind="research.result",
                payloads=table_data,
                provenance={"source": ref.manifest_sha256, "migration": MIGRATION},
            )
            rows = pub.record(tx, prepared)
            project(tx, pub, ref, report, item["data_generation_id"], rows_ref=rows.manifest_sha256)
        if failure is None:
            target = {
                "data_ref": item["data_generation_id"],
                "from_session": observations[0]["session"]
                if previous
                else frozen.run["period"]["decision_from"],
                "through_session": last,
            }
            try:
                replay = verification.interval(
                    track["id"],
                    track["researcher_id"],
                    public,
                    target,
                    terminal,
                    {r["session"]: r for r in observations},
                    replay,
                    previous_generation,
                )
            except (ValueError, ResearchExecutionError, ResearchOperationError) as error:
                failure = str(error)
        previous, previous_nav = ref.manifest_sha256, terminal["net_nav"]
        previous_generation = item["data_generation_id"]
        previous_checkpoint, previous_date = checkpoint, last
    coordinate = tx.execute(
        "SELECT current_checkpoint_manifest_sha256 AS ref FROM "
        "daily_tracks.session_tracking_states WHERE track_id=%s",
        (track["id"],),
    ).fetchone()
    if not coordinate or coordinate["ref"] != previous:
        raise ValueError("Tracking progress and last published checkpoint disagree")
    reason = (
        {
            "code": "INPUT_NOT_READY",
            "message": f"Cannot verify tracking prefix: {failure}"[:2048],
            "retryable": False,
            "missing_input": {"session": last, "catalog_id": "close"},
        }
        if failure
        else None
    )
    if apply:
        # Keep the signed checkpoint and the original terminal snapshot in the database.
        # The worker consumes the independently verified native continuation.
        if replay and not reason:
            tx.execute(
                "UPDATE daily_tracks.session_checkpoints SET terminal_strategy_state="
                "terminal_strategy_state || %s WHERE track_id=%s AND manifest_sha256=%s",
                (Jsonb(replay), track["id"], previous),
            )
        # Historical failed attempts keep their provenance and receipts. Close the
        # old progression so a subsequent manual refresh can claim a new one.
        tx.execute(
            "UPDATE daily_tracks.session_progressions SET status='cancelled', "
            "finished_at=COALESCE(finished_at,now()) WHERE track_id=%s AND status='blocked'",
            (track["id"],),
        )
        status = "stopped" if track["status"] == "stopped" else "blocked" if reason else "active"
        tx.execute(
            "UPDATE daily_tracks.tracks SET origin=%s,first_session=%s,decision_through=%s,"
            "data_through=%s,result_ref=%s,status=%s,blocked_progression_id=NULL,blocked_reason=%s,"
            "missing_input=%s,stop_cutoff=CASE WHEN %s='stopped' THEN "
            "(SELECT min(created_at) FROM daily_tracks.stop_receipts WHERE track_id=%s) "
            "ELSE NULL END WHERE id=%s",
            (
                Jsonb(public),
                inception,
                last,
                last,
                previous,
                status,
                "INPUT_NOT_READY" if status == "blocked" else None,
                Jsonb(reason) if status == "blocked" else None,
                status,
                track["id"],
                track["id"],
            ),
        )
    return len(checkpoints), reason


def migrate_tracks(tx, publication, apply, verification, settings):
    publications = 0
    archived = []
    for track in tx.execute(
        "SELECT id,researcher_id,origin,first_session,result_ref,status FROM "
        "daily_tracks.tracks ORDER BY id"
    ).fetchall():
        if not track["first_session"]:
            if tx.execute(
                "SELECT 1 FROM daily_tracks.session_progressions WHERE track_id=%s "
                "AND status IN ('queued','running','stopping')",
                (track["id"],),
            ).fetchone():
                raise ValueError(
                    f"Finish outstanding tracking advance for {track['id']} before migration"
                )
            count, reason = archive_track(tx, publication, track, apply, verification, settings)
            publications += count
            if reason:
                archived.append({"id": track["id"], "reason": reason})
            continue
        if apply:
            tx.execute(
                "UPDATE daily_tracks.tracks SET origin=jsonb_set(origin,"
                "'{calculation_initial_state}',"
                "origin->'initial_state') WHERE id=%s",
                (track["id"],),
            )
        previous = None
        for row in tx.execute(
            "SELECT manifest_sha256,predecessor_manifest_sha256,provenance,"
            "terminal_strategy_state,boundary_session FROM daily_tracks.session_checkpoints "
            "WHERE track_id=%s ORDER BY boundary_session",
            (track["id"],),
        ).fetchall():
            ref = PublishedRef(row["manifest_sha256"], "research.result", row["provenance"])
            verify_objects(tx, publication, ref)
            header = publication.read_selected_in_transaction(
                tx, ref, frozenset({"research_report"})
            )
            report = json.loads(header.payloads["research_report"].content)
            state = row["terminal_strategy_state"]
            if (
                previous != row["predecessor_manifest_sha256"]
                or report["valuation_basis"] != "session_close"
                or (
                    report["last_valued_at"][:10] != row["boundary_session"].isoformat()
                    or state["continuation"]["strategy_state"]["daily"][-1]["session"]
                    != row["boundary_session"].isoformat()
                )
            ):
                raise ValueError(
                    "Forward result differs from the recorded close-based continuation"
                )
            if apply:
                tx.execute(
                    "UPDATE daily_tracks.session_checkpoints SET terminal_strategy_state=jsonb_set("
                    "terminal_strategy_state,'{return_baseline}',%s) WHERE manifest_sha256=%s",
                    (Jsonb(report["return_baseline"]), ref.manifest_sha256),
                )
                bind_version(
                    tx,
                    ref.manifest_sha256,
                    ref.manifest_sha256,
                    ref.manifest_sha256,
                    row["provenance"]["data_ref"],
                )
            previous = ref.manifest_sha256
            publications += 1
        if previous != track["result_ref"]:
            raise ValueError("Latest tracking result differs from the checkpoint chain")
    return {"publications": publications, "requires_close_verification": archived}
