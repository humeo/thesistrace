"""Restore a source-release backup and read the published identities over both transports."""

import json
import subprocess
from dataclasses import replace
from datetime import datetime
from urllib.parse import urlsplit
from uuid import uuid4

import anyio
import boto3
import pytest
from core_runtime import (
    TEST_RESEARCHER,
    create_initialized_test_app,
    drop_product_schemas,
    isolated_core_settings,
)
from fastapi.testclient import TestClient
from psycopg.errors import RaiseException
from pydantic import TypeAdapter
from research_agent_mcp_runtime import field_catalog, publish_current_data
from test_core_current_head_research_run_execution import _canonical
from test_core_research_agent_mcp_runs import _mcp_client
from test_python_direct_strategy import command as direct_command
from test_python_framework_strategy import SESSIONS

from thesistrace._postgres import PostgresDatabase, initialize_schemas
from thesistrace._postgres.schema import verify_schemas
from thesistrace.data.lifecycle import DatasetLifecycle
from thesistrace.entrypoints import runtime as services
from thesistrace.entrypoints import schema as core_schema
from thesistrace.entrypoints.runtime import core_environment_is_configured
from thesistrace.migrations import research_versions_0018 as upgrade
from thesistrace.migrations.retained_workspace_reports import BackupObjects, export_report
from thesistrace.research_access import ResearchActor
from thesistrace.research_run.models import ResearchRunSubmissionCommand, StartTrackingCommand
from thesistrace.researcher import ResearcherService

pytestmark = pytest.mark.skipif(
    not core_environment_is_configured(), reason="isolated runtime required"
)


def _lot_events(day, side, quantities, raw, adjusted, *, take_profit=False):
    asset = "equity:000001.SZ"
    return {
        "strategy_fills": [
            {
                "instrument_id": asset,
                "order_id": "order",
                "session": day,
                "side": side,
                "quantity": quantity,
                "raw_open": raw,
                "adjusted_open": adjusted,
            }
            for quantity in quantities
        ],
        "strategy_adjustments": [],
        "strategy_framework": [
            {
                "decision_session": day,
                "risk_adjustment": {
                    "observations": [
                        {"reason": "take_profit", "instrument_id": asset, "cycle_ended": False}
                    ]
                },
            }
        ]
        if take_profit
        else [],
    }


def test_migration_verifies_signed_lot_at_the_original_precision():
    from copy import deepcopy

    from thesistrace.migrations.archived_lots import FillQuantities
    from thesistrace.migrations.verify_tracking_prefix import verify_terminal_state
    from thesistrace.research_kernel.numeric import holding_units_after_fill

    proof = FillQuantities(None, builtin_take_profit=False)
    native = FillQuantities(
        None, builtin_take_profit=False, units_after_fill=holding_units_after_fill
    )
    for book in (proof, native):
        book.observe(_lot_events("2025-09-02", "buy", [300], "10", "28"))

    # 300 shares bought at a raw price of 10 and adjusted price of 28. Both have NAV 3000.
    old = {
        "session": "2025-09-02",
        "positions": [
            {
                "instrument_id": "equity:000001.SZ",
                "execution_shares": 300,
                "adjusted_units": "1071428571428571428571428571428571e-31",
                "remaining_acquisition_cost_cny": "3e+3",
            }
        ],
        "pending_target": None,
        "decision_state": {"mode": "direct", "state": {"contract_checksum": "user-written"}},
    }
    current = deepcopy(old)
    units = "10714285714285714285714285714285714285714285714285714285714285714286e-65"
    current["positions"][0]["adjusted_units"] = units
    verify_terminal_state(current, old, proof, native)
    assert current["positions"][0]["adjusted_units"] == units
    incorrect_replay = deepcopy(current)
    incorrect_replay["positions"][0]["adjusted_units"] = "1e+1"
    with pytest.raises(ValueError, match="Published positions differs"):
        verify_terminal_state(incorrect_replay, old, proof, native)
    for field, value in (
        ("execution_shares", 301),
        ("remaining_acquisition_cost_cny", "3000.01"),
        ("adjusted_units", "1071428571428571428571428571428572e-31"),
    ):
        other = deepcopy(old)
        other["positions"][0][field] = value
        with pytest.raises(ValueError, match="Published positions differs"):
            verify_terminal_state(current, other, proof, native)
    old["decision_state"]["state"]["contract_checksum"] = "different-memory"
    with pytest.raises(ValueError, match="Published decision_state differs"):
        verify_terminal_state(current, old, proof, native)


def test_signed_lot_uses_the_original_operation_order_for_each_parent_order():
    from decimal import Decimal

    from thesistrace.migrations.archived_lots import FillQuantities
    from thesistrace.research_kernel.numeric import canonical_decimal

    asset = "equity:000001.SZ"
    proof = FillQuantities(None, builtin_take_profit=False)
    proof.observe(_lot_events("2025-09-01", "buy", [100], "10.01", "12.35802458"))
    assert proof.position_units(asset, 100) == canonical_decimal(
        Decimal("81.00000072989011646714170882479343")
    )

    previous = {
        "positions": [
            {"instrument_id": asset, "adjusted_units": "249e+2", "execution_shares": 24900}
        ],
        "decision_state": {},
    }
    proof = FillQuantities(previous, builtin_take_profit=True)
    proof.observe(_lot_events("2025-09-02", "buy", [300, 1300], "10", "199.8", take_profit=True))
    baseline = canonical_decimal(Decimal("24980.08008008008008008008008"))
    assert proof.position_units(asset, 26500) == baseline
    proof.observe(_lot_events("2025-09-03", "sell", [100], "10", "199.8", take_profit=True))
    remaining = canonical_decimal(Decimal("24885.81562694770241940053261"))
    assert proof.position_units(asset, 26400) == remaining
    assert proof.cycles[asset] == {
        "baseline_adjusted_units": baseline,
        "last_adjusted_units": remaining,
        "executed_reduction_units": canonical_decimal(Decimal("94.26445313237766067954747")),
    }


def test_verify_each_holding_and_take_profit_cycle_even_when_total_equity_matches():
    from copy import deepcopy

    from thesistrace.migrations.archived_lots import FillQuantities
    from thesistrace.migrations.verify_tracking_prefix import verify_terminal_state
    from thesistrace.research_kernel.numeric import holding_units_after_fill

    source = FillQuantities(None, builtin_take_profit=True)
    target = FillQuantities(
        None, builtin_take_profit=True, units_after_fill=holding_units_after_fill
    )
    assets = ["equity:A", "equity:B"]
    for asset in assets:
        events = _lot_events("2025-09-02", "buy", [100], "10", "10", take_profit=True)
        events["strategy_fills"][0]["instrument_id"] = asset
        events["strategy_framework"][0]["risk_adjustment"]["observations"][0]["instrument_id"] = (
            asset
        )
        for book in (source, target):
            book.observe(events)
    published = {
        "session": "2025-09-02",
        "pending_target": None,
        "positions": [
            {"instrument_id": a, "execution_shares": 100, "adjusted_units": "1e+2"} for a in assets
        ],
        "decision_state": {
            "mode": "framework",
            "module_states": {"risk_management": {"take_profit_cycles": deepcopy(source.cycles)}},
        },
    }
    verify_terminal_state(published, published, source, target)
    invalid = deepcopy(published)
    invalid["positions"][0]["adjusted_units"] = "1e+1"
    invalid["positions"][1]["adjusted_units"] = "19e+1"
    with pytest.raises(ValueError, match="Published positions differs"):
        verify_terminal_state(invalid, published, source, target)
    invalid = deepcopy(published)
    invalid["decision_state"]["module_states"]["risk_management"]["take_profit_cycles"][assets[0]][
        "baseline_adjusted_units"
    ] = "2e+2"
    with pytest.raises(ValueError, match="Published decision_state differs"):
        verify_terminal_state(invalid, published, source, target)


@pytest.mark.usefixtures("paid_pro_quota")
def test_published_results_survive_backup_upgrade_and_failed_transaction(tmp_path, monkeypatch):
    settings = isolated_core_settings(tmp_path / "market")
    settings.data_mount.mkdir(parents=True)
    drop_product_schemas(settings)
    db = PostgresDatabase(settings.database_url)
    db.open()
    try:
        initialize_schemas(db, upgrade.previous_schemas())
        ResearcherService(db).bootstrap(TEST_RESEARCHER)
        market = _canonical(SESSIONS[:4], price_offset=0, available_field_id="price.close.adjusted")
        for row, (opening, closing) in zip(
            market["prices"], [(10, 10), (10, 12), (9, 12.5), (10, 10)], strict=True
        ):
            for key, value in dict(
                open=opening, close=closing, high=max(opening, closing), low=min(opening, closing)
            ).items():
                row[key + "_raw"] = format(value, ".4f")
                row[key + "_adj"] = format(value, ".8f")
        for limit in market["price_limits"]:
            limit.update(upper="20.0000", lower="5.0000")
        market["field_catalog"] = field_catalog(SESSIONS[0])
        publish_current_data(settings, market=market)
        owner = TEST_RESEARCHER.researcher_id
        with monkeypatch.context() as old:
            # The source release stored the result itself and had no version index.
            old.setattr(
                "thesistrace.research_run.service.record_result",
                lambda pub, tx, prepared, data_ref, *, expiring_payloads: pub.record(
                    tx, prepared, expiring_payloads=expiring_payloads
                ),
            )
            old.setattr(
                services,
                "verify_core_schema",
                lambda conn: verify_schemas(conn, upgrade.previous_schemas()),
            )
            old.setattr(core_schema, "verify_core_schema", services.verify_core_schema)
            core_schema.configure_core_runtime_access(settings.database_url)
            with services.open_core_runtime(settings) as runtime:
                factor = {
                    "request_id": "archived-factor",
                    "folder_id": "folder_default",
                    "name": "Original factor",
                    "research_kind": "factor_evaluation",
                    "formula": "close",
                    "universe": "top300",
                    "neutralization": "none",
                    "start_date": SESSIONS[0],
                    "end_date": SESSIONS[2],
                }
                strategy = direct_command("archived-program")
                from thesistrace.research_definition import default_simulation_costs

                strategy["costs"] = {
                    **default_simulation_costs().model_dump(),
                    "slippage_bps": "10",
                }
                strategy["program"] = {
                    "source": "def decide(data, account, state):\n    return None\n"
                }
                ids = []
                invested = {
                    **direct_command("archived-invested"),
                    "initial_cash_cny": "1000",
                    "costs": dict.fromkeys(
                        (
                            "commission_rate_all_in",
                            "commission_min_cny",
                            "stamp_duty_sell_rate",
                            "transfer_fee_rate",
                            "slippage_bps",
                        ),
                        "0",
                    ),
                }
                final_buy = {
                    **invested,
                    "request_id": "archived-last-day-buy",
                    "start_date": SESSIONS[1],
                }
                add_to_position = {
                    **invested,
                    "request_id": "archived-accumulation",
                    "initial_cash_cny": "3000",
                    "program": {
                        "source": (
                            "from quantgrove import target_weights\n"
                            "def decide(data, account, state):\n"
                            "    weight = 1.0 if account.positions else 0.4\n"
                            "    return target_weights({data.candidates[0]: weight})\n"
                        )
                    },
                }
                weekly_portfolio = {
                    "request_id": "archived-weekly-portfolio",
                    "name": "Weekly selection",
                    "folder_id": "folder_default",
                    "research_kind": "strategy_backtest",
                    "strategy_mode": "framework",
                    "universe": "top300",
                    "neutralization": "none",
                    "formula": "close",
                    "start_date": SESSIONS[0],
                    "end_date": SESSIONS[2],
                    "initial_cash_cny": "1000",
                    "holdings_count": 1,
                    "selection_every_sessions": 5,
                }
                delayed_accumulation = {
                    **add_to_position,
                    "request_id": "archived-tracked-accumulation",
                    "end_date": SESSIONS[1],
                    "program": {
                        "source": (
                            "from quantgrove import target_weights\n"
                            "def decide(data, account, state):\n"
                            f"    weight = 0.4 if data.session < {SESSIONS[2]!r} else 1.0\n"
                            "    return target_weights({data.candidates[0]: weight})\n"
                        )
                    },
                }
                for value in (
                    factor,
                    strategy,
                    invested,
                    final_buy,
                    add_to_position,
                    weekly_portfolio,
                    delayed_accumulation,
                ):
                    cmd = TypeAdapter(ResearchRunSubmissionCommand).validate_python(value)
                    ids.append(runtime.research_runs.admit(owner, cmd).id)
                    assert runtime.research_runs.process_next()
                tracking = runtime.research_runs.start_tracking(
                    owner, ids[1], StartTrackingCommand(request_id="archive-track")
                )
                blocked = runtime.research_runs.start_tracking(
                    owner, ids[2], StartTrackingCommand(request_id="old-invested-track")
                )
                stopped = runtime.research_runs.start_tracking(
                    owner, ids[3], StartTrackingCommand(request_id="old-stopped-track")
                )
                from thesistrace.daily_track.models import StopDailyTrackCommand

                runtime.daily_tracks.stop(
                    owner, stopped.id, StopDailyTrackCommand(request_id="stop-before-upgrade")
                )
                accumulated = runtime.research_runs.start_tracking(
                    owner, ids[6], StartTrackingCommand(request_id="old-advanced-accumulation")
                )
                from thesistrace.daily_track.models import RefreshDailyTrackCommand

                runtime.daily_tracks.refresh(
                    owner, accumulated.id, RefreshDailyTrackCommand(request_id="advance-old-track")
                )
                assert runtime.daily_tracks.process_next()
                with db.transaction() as tx:
                    advanced_ref = tx.execute(
                        "SELECT manifest_sha256 FROM daily_tracks.session_checkpoints "
                        "WHERE track_id=%s AND boundary_session=%s",
                        (accumulated.id, SESSIONS[3]),
                    ).fetchone()["manifest_sha256"]
                    results = [
                        tx.execute(
                            "SELECT result_manifest_sha256 as ref,status FROM research_runs.runs "
                            "WHERE id=%s",
                            (i,),
                        ).fetchone()
                        for i in ids
                    ]
                    checkpoint = tx.execute(
                        "SELECT manifest_sha256 FROM daily_tracks.session_checkpoints "
                        "WHERE track_id=%s",
                        (tracking.id,),
                    ).fetchone()["manifest_sha256"]
                assert all(row["status"] == "succeeded" for row in results)
                refs = [r["ref"] for r in results]
                with db.transaction() as tx:
                    tx.execute(
                        "UPDATE publication.payload_retention SET published_at=published_at "
                        "-interval '10 days',expires_at=expires_at-interval '10 days' "
                        "WHERE manifest_sha256=ANY(%s)",
                        ([refs[3], refs[4], advanced_ref],),
                    )
                pg_backup = tmp_path / "research-source.sql"
                container = subprocess.check_output(
                    [
                        "docker",
                        "ps",
                        "--filter",
                        "publish=" + str(urlsplit(settings.database_url).port),
                        "--filter",
                        "label=com.docker.compose.service=postgres",
                        "--format",
                        "{{.ID}}",
                    ],
                    text=True,
                ).split()
                assert len(container) == 1
                inside = ["docker", "exec", "-i", container[0]]
                with pg_backup.open("wb") as dump:
                    subprocess.run(
                        [
                            *inside,
                            "pg_dump",
                            "--no-owner",
                            "--extension=pg_trgm",
                            *["--schema=" + s.name for s in upgrade.previous_schemas()],
                            "--schema=thesistrace_meta",
                            "-U",
                            "thesistrace_owner",
                            "thesistrace",
                        ],
                        check=True,
                        stdout=dump,
                    )
                assert pg_backup.stat().st_size > 1000
                s3 = boto3.client(
                    "s3",
                    endpoint_url=settings.s3_endpoint_url,
                    region_name=settings.s3_region,
                    aws_access_key_id=settings.s3_access_key_id,
                    aws_secret_access_key=settings.s3_secret_access_key,
                )
                restored_bucket = "restored-research-" + uuid4().hex
                s3.create_bucket(Bucket=restored_bucket)
                archive = tmp_path / "objects"
                for page in s3.get_paginator("list_objects_v2").paginate(Bucket=settings.s3_bucket):
                    for item in page["Contents"]:
                        key = item["Key"]
                        blob = archive / key
                        blob.parent.mkdir(parents=True, exist_ok=True)
                        s3.download_file(settings.s3_bucket, key, str(blob))
                        s3.upload_file(str(blob), restored_bucket, key)
                drop_product_schemas(settings)
                with pg_backup.open("rb") as dump:
                    subprocess.run(
                        [
                            *inside,
                            "psql",
                            "-X",
                            "-q",
                            "--set",
                            "ON_ERROR_STOP=on",
                            "-U",
                            "thesistrace_owner",
                            "thesistrace",
                        ],
                        check=True,
                        stdin=dump,
                        capture_output=True,
                    )
                from thesistrace.publication import Publication

                settings = replace(settings, s3_bucket=restored_bucket)
                pub = Publication(db, s3, bucket=restored_bucket)
                with db.transaction() as tx:
                    digest = tx.execute(
                        "SELECT object_sha256 FROM publication.manifest_objects "
                        "WHERE manifest_sha256=%s AND logical_name LIKE "
                        "'strategy_daily_observations%%' AND logical_name <> "
                        "'strategy_daily_observations' LIMIT 1",
                        (refs[2],),
                    ).fetchone()["object_sha256"]
                key = f"publication/v1/sha256/{digest[:2]}/{digest}"
                s3.delete_object(Bucket=restored_bucket, Key=key)
                with pytest.raises(ValueError, match="Publication object is missing"):
                    upgrade.migrate(db, pub, settings)
                verify_schemas(db, upgrade.previous_schemas())
                s3.upload_file(str(archive / key), restored_bucket, key)
                with db.transaction() as tx:
                    tx.execute(
                        "UPDATE daily_tracks.session_checkpoints SET data_generation_id=%s "
                        "WHERE manifest_sha256=%s",
                        ("0" * 64, advanced_ref),
                    )
                for apply in (False, True):
                    with pytest.raises(ValueError, match="checkpoint data generation"):
                        upgrade.migrate(db, pub, settings, apply=apply)
                    verify_schemas(db, upgrade.previous_schemas())
                with db.transaction() as tx:
                    tx.execute(
                        "UPDATE daily_tracks.session_checkpoints SET "
                        "data_generation_id=provenance->>'data_generation_id' "
                        "WHERE manifest_sha256=%s",
                        (advanced_ref,),
                    )
                assert upgrade.migrate(db, pub, settings)["status"] == "validated"
                with db.transaction() as tx:
                    tx.execute(
                        "CREATE FUNCTION thesistrace_meta.abort_versions() RETURNS trigger "
                        "LANGUAGE plpgsql "
                        "AS $$ BEGIN RAISE EXCEPTION 'test interruption'; END $$"
                    )
                    tx.execute(
                        "CREATE TRIGGER stop_versions BEFORE UPDATE ON "
                        "thesistrace_meta.schema_contract "
                        "FOR EACH ROW EXECUTE FUNCTION thesistrace_meta.abort_versions()"
                    )
                with pytest.raises(RaiseException, match="test interruption"):
                    upgrade.migrate(db, pub, settings, apply=True)
                verify_schemas(db, upgrade.previous_schemas())
                with db.transaction() as tx:
                    assert (
                        tx.execute(
                            "SELECT to_regclass('research_runs.result_versions') AS result"
                        ).fetchone()["result"]
                        is None
                    )
                    assert not tx.execute(
                        "SELECT FROM research_runs.runs WHERE immutable_input ? 'research_plan'"
                    ).fetchall()
                    tx.execute("DROP TRIGGER stop_versions ON thesistrace_meta.schema_contract")
                migrated = upgrade.migrate(db, pub, settings, apply=True)
                assert migrated["status"] == "applied" and blocked.id in {
                    r["id"] for r in migrated["requires_close_verification"]
                }, migrated
                assert upgrade.migrate(db, pub, settings, apply=True)["status"] == "already_current"
        from thesistrace.research_run.versions import read_documents

        # Exercise exactly the grants installed by the migration before the test app initializes.
        with db.transaction() as tx:
            tx.execute("SET LOCAL ROLE core_runtime")
            assert read_documents(tx, refs[0]).source.manifest_sha256 == refs[0]
        with TestClient(create_initialized_test_app(settings)) as rest:
            # The legacy report measures at open. Its certified continuation uses the close.
            runtime = rest.app.state.core_runtime
            dataset = runtime.results.references.result_documents(checkpoint).data_ref
            _, generation, _ = DatasetLifecycle(db, settings.data_mount).snapshot_publication(
                dataset
            )
            with db.transaction() as tx:
                state = tx.execute(
                    "SELECT terminal_strategy_state FROM daily_tracks.session_checkpoints "
                    "WHERE track_id=%s AND manifest_sha256=%s",
                    (tracking.id, checkpoint),
                ).fetchone()["terminal_strategy_state"]
            original_report = rest.get("/api/results/" + checkpoint).json()
            objects = BackupObjects(tmp_path / "target-report")
            exported = export_report(
                runtime.results,
                ResearchActor.owner(owner),
                checkpoint,
                {"kind": "forward_test", "forward_test_id": tracking.id},
                generation,
                objects.write,
                checkpoint=(SESSIONS[2], state, True),
            )
            packet = json.loads((objects.root / exported["manifest_key"]).read_bytes())
            retained_state = json.loads((objects.root / exported["checkpoint"]["key"]).read_bytes())
            assert original_report == rest.get("/api/results/" + checkpoint).json()
            # R2 retains the original expiry; Gateway projects current availability at read time.
            for table in original_report["tables"]:
                if table["kind"] == "evidence" and table["availability"] == "expired":
                    assert table["expires_at"]
                    table["availability"] = "available"
            assert packet["manifest"] == original_report
            assert packet["manifest"]["valuation_basis"] == "post_open"
            assert packet["manifest"]["benchmark_baseline"] is None
            assert retained_state["benchmark_baseline"]["as_of"] == SESSIONS[2] + "T15:00:00+08:00"
            assert retained_state["result_ref"] == checkpoint
            stopped_row = rest.get("/api/forward-tests/" + stopped.id).json()
            assert stopped_row["state"] == "stopped" and stopped_row["stop_cutoff"], stopped_row
            for ref in (stopped_row["result_ref"], refs[3]):
                holdings = rest.get("/api/results/" + ref + "/tables/terminal_holdings").json()
                assert holdings["rows"][0]["values"]["sellable_shares"] == 0, holdings
            old_position = rest.get("/api/results/" + refs[4] + "/tables/terminal_holdings").json()
            assert old_position["rows"][0]["values"]["sellable_shares"] == 100, old_position
            assert old_position["rows"][0]["values"]["shares"] > 100
            advanced_holdings = rest.get(
                "/api/results/" + advanced_ref + "/tables/terminal_holdings"
            ).json()
            advanced_position = advanced_holdings["rows"][0]["values"]
            assert advanced_position["sellable_shares"] == 100, advanced_position
            assert advanced_position["shares"] > 100
            periodic = rest.get("/api/experiments/" + ids[5], params={"include_plan": True}).json()
            assert periodic["plan"]["task"]["strategy"]["schedule"] == {
                "at": "after_close",
                "rule": "every_session",
            }
            rerun = rest.post(
                "/api/experiments",
                json={
                    "request_id": "rerun-weekly-portfolio",
                    "plan": {"plan_ref": periodic["plan_ref"]},
                    "run": periodic["run"],
                },
            )
            assert rerun.status_code == 202, rerun.text
            with db.transaction() as tx:
                saved = tx.execute(
                    "SELECT immutable_input->'strategy' AS strategy FROM research_runs.runs "
                    "WHERE id=%s",
                    (rerun.json()["experiment_id"],),
                ).fetchone()["strategy"]
            assert saved["selection_every_sessions"] == 5
            assert rest.app.state.core_runtime.research_runs.process_next()
            latest_week = rest.get("/api/experiments/" + rerun.json()["experiment_id"]).json()
            assert latest_week["state"] == "succeeded", latest_week
            anyio.run(
                _read_both, rest, settings, tmp_path, ids, refs, tracking.id, checkpoint, blocked.id
            )
            # Resolve a corrupt projection and a deletion between ownership and version reads.
            with db.transaction() as tx:
                tx.execute(
                    "UPDATE research_runs.result_versions SET header_ref=(SELECT header_ref FROM "
                    "research_runs.result_versions WHERE public_ref=%s) WHERE public_ref=%s",
                    (refs[1], refs[0]),
                )
            wrong_source = rest.get("/api/results/" + refs[0])
            assert wrong_source.status_code == 503, wrong_source.text
            assert wrong_source.json()["error"]["code"] == "TEMPORARILY_UNAVAILABLE"

            runtime = rest.app.state.core_runtime
            load_documents = runtime.results.references.result_documents

            for before, run_id, result_ref in [
                (True, ids[5], refs[5]),
                (False, rerun.json()["experiment_id"], latest_week["result_ref"]),
            ]:

                def delete_during_read(ref, *, before=before, run_id=run_id):
                    if not before:
                        captured = load_documents(ref)
                    removed = rest.delete(
                        "/api/experiments/" + run_id,
                        headers={"Idempotency-Key": f"remove-during-result-read-{run_id}"},
                    )
                    assert removed.status_code == 204, removed.text
                    # Simulate the transaction boundary once, also for the post-read recheck.
                    monkeypatch.setattr(
                        runtime.results.references, "result_documents", load_documents
                    )
                    return load_documents(ref) if before else captured

                monkeypatch.setattr(
                    runtime.results.references, "result_documents", delete_during_read
                )
                missing = rest.get("/api/results/" + result_ref)
                assert missing.status_code == 404, missing.text
                assert missing.json()["error"]["code"] == "NOT_FOUND"
    finally:
        db.close()
        drop_product_schemas(settings)


async def _read_both(rest, settings, tmp_path, ids, refs, track_id, checkpoint, blocked_id):
    async with _mcp_client(settings, tmp_path / "migration-mcp.log") as mcp:
        for run_id, ref in zip(ids, refs, strict=True):
            detail = rest.get("/api/experiments/" + run_id).json()
            assert detail["result_ref"] == ref and detail["state"] == "succeeded", detail
            manifest = rest.get("/api/results/" + ref).json()
            response = await mcp.call_tool("read_result", {"result_ref": ref})
            assert not response.is_error, response.structured_content
            assert response.structured_content == manifest
        assert manifest["valuation_basis"] == "post_open" and manifest["benchmark_baseline"] is None
        history = rest.get("/api/results/" + refs[1] + "/tables/portfolio_daily_account").json()
        assert [r["values"]["net_asset_value"] for r in history["rows"]] == ["100000.00"] * 3
        evidence = rest.get("/api/evidence/factor_samples." + refs[0]).json()
        assert evidence["availability"] == "not_recorded"
        versions = rest.get(
            "/api/forward-tests/" + track_id, params={"view": "publications"}
        ).json()
        assert [v["result_ref"] for v in versions["items"]] == [checkpoint]
        track_report = await mcp.call_tool("read_result", {"result_ref": checkpoint})
        assert track_report.structured_content["account_snapshot"]["cash"] == "100000.00"
        runtime = rest.app.state.core_runtime
        runtime.forward_tests.clock = lambda: datetime.fromisoformat(
            SESSIONS[3] + "T16:00:00+08:00"
        )
        advance = rest.post(
            "/api/forward-tests/" + track_id + "/refresh", json={"request_id": "after-upgrade"}
        ).json()
        assert advance["outcome"] == "queued", advance
        assert runtime.forward_worker.process_next(
            capacity=settings.tracking_execution_memory_bytes
        )
        now = rest.get("/api/forward-tests/" + track_id).json()
        assert now["decision_through"] == SESSIONS[3], now
        published = rest.get("/api/results/" + now["result_ref"]).json()
        assert published["valuation_basis"] == "session_close"
        assert published["benchmark_baseline"]["as_of"] == SESSIONS[2] + "T15:00:00+08:00"
        assert published["benchmark_baseline"]["id"] == "csi300-price-index-close"
        assert published["account_snapshot"]["cash"] == "100000.00"
        assert published["return_baseline"]["as_of"] == SESSIONS[2] + "T15:00:00+08:00"
        assert rest.get("/api/results/" + checkpoint).json() == track_report.structured_content
        old = rest.get("/api/forward-tests/" + blocked_id).json()
        assert old["state"] == "blocked" and old["decision_through"] == SESSIONS[2]
        assert old["blocked_reason"]["missing_input"]["session"] == SESSIONS[2]
        waiting = rest.post(
            "/api/forward-tests/" + blocked_id + "/refresh", json={"request_id": "verify-block"}
        ).json()
        assert waiting["outcome"] == "waiting_for_data" and not waiting["reason"]["retryable"]
        details = rest.get("/api/experiments/" + ids[2], params={"include_plan": "true"}).json()
        start = rest.post(
            "/api/experiments",
            json={
                "request_id": "same-strategy-at-close",
                "plan": {"plan_ref": details["plan_ref"]},
                "run": details["run"],
            },
        )
        assert start.status_code == 202, start.text
        assert runtime.research_runs.process_next()
        latest = rest.get("/api/experiments/" + start.json()["experiment_id"]).json()
        assert latest["state"] == "succeeded", latest
        for ref, clock, expected, ret, loss in (
            (refs[2], "post_open", ["1000.00", "900.00"], -0.1, 0.1),
            (latest["result_ref"], "session_close", ["1200.00", "1250.00"], 0.25, 0),
        ):
            manifest = rest.get("/api/results/" + ref).json()
            assert manifest["valuation_basis"] == clock
            assert manifest["account_snapshot"]["as_of"].endswith(
                "09:30:00+08:00" if clock == "post_open" else "15:00:00+08:00"
            )
            result = await mcp.call_tool(
                "read_result",
                {
                    "result_ref": ref,
                    "table": "portfolio_daily_account",
                    "where": {"session": {"gte": SESSIONS[1]}},
                    "select": ["net_asset_value"],
                },
            )
            assert not result.is_error, result.structured_content
            assert [
                r["values"]["net_asset_value"] for r in result.structured_content["rows"]
            ] == expected
            summary = rest.get("/api/results/" + ref + "/tables/portfolio_summary").json()
            metrics = {r["values"]["metric_id"]: r["values"]["value"] for r in summary["rows"]}
            assert metrics["total_return"] == pytest.approx(ret) and metrics[
                "max_drawdown"
            ] == pytest.approx(loss)
            last = rest.get("/api/results/" + ref + "/tables/terminal_holdings").json()["rows"][0][
                "values"
            ]
            assert last["shares"] == 100 and last["close_value"] == (
                "1250.00" if clock == "session_close" else None
            )
