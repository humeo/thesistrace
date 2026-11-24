"""Produce a versioned backup using the actual 0018 research publisher and original identifiers."""

import json
import os
import subprocess
from contextlib import contextmanager
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit
from uuid import UUID, uuid4

import psycopg
import pytest
from core_runtime import (
    TEST_RESEARCHER,
    create_initialized_test_app,
    drop_product_schemas,
    isolated_core_settings,
)
from fastapi.testclient import TestClient
from psycopg import sql
from test_forward_refresh import publish_tracking_data
from test_policy_backtest import monthly_cash
from test_research_plans import momentum

from thesistrace.entrypoints.runtime import core_environment_is_configured, open_core_runtime
from thesistrace.entrypoints.schema import initialize_core
from thesistrace.migrations.retained_workspace import prepare, stage
from thesistrace.migrations.retained_workspace_backup import backup, storage
from thesistrace.research_access import ResearchActor
from thesistrace.research_authoring.experiments import ExperimentCommand
from thesistrace.research_run.reports import ResultQuery
from thesistrace.researcher import ResearcherIdentity


@contextmanager
def isolated_clone(settings, root):
    name = "retained_" + uuid4().hex
    target = urlsplit(settings.database_url)
    dburl = urlunsplit(target._replace(path="/" + name))
    with psycopg.connect(settings.database_url, autocommit=True) as conn, storage(settings) as s3:
        conn.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name)))
        try:
            s3.create_bucket(Bucket=name.replace("_", "-"))
            yield replace(
                settings,
                database_url=dburl,
                s3_bucket=name.replace("_", "-"),
                data_mount=root / "clone-market",
                benchmark_mount=root / "clone-benchmarks",
            )
        finally:
            conn.execute(sql.SQL("DROP DATABASE {}").format(sql.Identifier(name)))


def use_source_postgres_tools(tmp_path, monkeypatch):
    # Use the same PostgreSQL major as the isolated source and clone.
    project = os.environ["THESISTRACE_TEST_PROJECT_NAME"]
    containers = subprocess.check_output(
        [
            "docker",
            "ps",
            "--filter",
            "label=com.docker.compose.project=" + project,
            "--filter",
            "label=com.docker.compose.service=postgres",
            "--format",
            "{{.ID}}",
        ],
        text=True,
    ).split()
    assert len(containers) == 1
    directory = tmp_path / "pg-tools"
    directory.mkdir()
    for tool in ("pg_dump", "pg_restore"):
        executable = directory / tool
        executable.write_text(
            f'#!/bin/sh\nexec docker exec -i -e PGDATABASE -e PGUSER {containers[0]} {tool} "$@"\n'
        )
        executable.chmod(0o700)
    monkeypatch.setenv("PATH", str(directory) + os.pathsep + os.environ["PATH"])


@pytest.mark.skipif(not core_environment_is_configured(), reason="isolated source cluster required")
def test_retained_workspace(tmp_path, monkeypatch):
    from thesistrace.researcher.quota import QuotaPolicy

    policy = QuotaPolicy(
        timezone="Asia/Shanghai",
        weekly_model_budget_nanodollars=None,
        daily_run_limit=20,
        active_daily_track_limit=10,
    )
    monkeypatch.setattr(
        "thesistrace.entrypoints.runtime.quota_policy_lookup", lambda _origin: lambda _id: policy
    )
    evidence_dir = Path(os.getenv("THESISTRACE_RETAINED_EVIDENCE", tmp_path))
    evidence_dir.mkdir(exist_ok=True, parents=True)
    journal = evidence_dir / f"retained-{uuid4().hex}.jsonl"

    def record(phase, **observed):
        with journal.open("a") as log:
            log.write(
                json.dumps({"time": datetime.now(UTC).isoformat(), "phase": phase, **observed})
                + "\n"
            )

    settings = isolated_core_settings(tmp_path / "data")
    use_source_postgres_tools(tmp_path, monkeypatch)
    settings.data_mount.mkdir(parents=True)
    drop_product_schemas(settings)
    initialize_core(settings.database_url)
    try:
        days = publish_tracking_data(settings)
        with TestClient(create_initialized_test_app(settings)) as rest:
            runtime = rest.app.state.core_runtime

            originals = []

            def post(route, body):
                op = {
                    "research-batches": "submit_research_batch",
                    "experiments": "run_experiment",
                }.get(route)
                if op:
                    originals.append(
                        {
                            "owner": str(TEST_RESEARCHER.researcher_id),
                            "operation": op,
                            "arguments": json.loads(json.dumps(body)),
                        }
                    )
                response = rest.post("/api/" + route, json=body)
                assert response.is_success, response.text
                return response.json()

            catalog = rest.get("/api/catalog/entries", params={"ids": "close"}).json()
            draft = momentum(catalog["catalog_ref"], catalog["data_ref"], days)
            folder = post("research-folders", {"request_id": "folder", "name": "迁移样本"})[
                "folder_id"
            ]
            factor = {
                "plan": draft["plan"],
                "run": {**draft["context"]["run"], "evidence_level": "detailed"},
                "request_id": "factor",
            }
            owner_id = str(TEST_RESEARCHER.researcher_id)
            other = UUID("a9d358bd-8cf7-4e09-bb8c-92a631284797")
            identities = {owner_id: "user_retained", str(other): "user_other"}
            runtime.researchers.bootstrap(
                ResearcherIdentity(
                    researcher_id=other, email="another@example.test", display_label="another"
                )
            )
            first = post("experiments", {**factor, "folder_id": folder})
            second = runtime.experiments.submit(
                ResearchActor.owner(other), ExperimentCommand(**factor)
            )
            for _ in range(2):
                assert runtime.research_runs.process_next()
            strategy = monthly_cash(catalog, days)
            scope = {
                "data_ref": catalog["data_ref"],
                "universe_ref": "top300",
                "period": strategy["run"]["period"],
            }
            member = {"plan": strategy["plan"], "initial_state": strategy["run"]["initial_state"]}
            batch = post(
                "research-batches",
                {
                    "request_id": "batch",
                    "batch_kind": "independent_strategies",
                    "scope": scope,
                    "items": [{**member, "item_key": k} for k in ("kept", "deleted")],
                },
            )
            assert runtime.research_batches.process_next()
            deleted = batch["items"][1]["experiment_id"]
            assert rest.delete(
                "/api/experiments/" + deleted, headers={"Idempotency-Key": "erase"}
            ).is_success
            standalone = post("experiments", {**strategy, "request_id": "deleted-strategy"})
            assert runtime.research_runs.process_next()
            assert rest.delete(
                "/api/experiments/" + standalone["experiment_id"],
                headers={"Idempotency-Key": "erase-standalone"},
            ).is_success
            strategy["plan"]["task"]["strategy"]["execution"]["cost_model_ref"] = "zero_costs_v1"
            runtime.forward_tests.clock = lambda: datetime.fromisoformat(
                "2025-09-01T14:59:00+08:00"
            )
            track = post(
                "forward-tests",
                {
                    "request_id": "start",
                    "plan": strategy["plan"],
                    "initial_state": strategy["run"]["initial_state"],
                    "data_source_ref": "cn_a_daily",
                },
            )
            path = "forward-tests/" + track["forward_test_id"]
            for day in ("2025-09-02", "2025-09-03"):
                runtime.forward_tests.clock = lambda day=day: datetime.fromisoformat(
                    day + "T16:00:00+08:00"
                )
                assert post(path + "/refresh", {"request_id": day})["outcome"] == "queued"
                assert runtime.forward_worker.process_next(
                    capacity=settings.tracking_execution_memory_bytes
                )
            refs = [
                rest.get("/api/experiments/" + first["experiment_id"]).json()["result_ref"],
                *[
                    p["result_ref"]
                    for p in rest.get("/api/" + path, params={"view": "publications"}).json()[
                        "items"
                    ]
                ],
            ]
            expected = {
                "admissions": originals,
                "erased_strategy": standalone["experiment_id"],
                "reports": {ref: rest.get("/api/results/" + ref).json() for ref in refs},
                "factor_rows": rest.get(
                    "/api/results/" + refs[0] + "/tables/factor_summary"
                ).json()["rows"],
                "batch": rest.get("/api/research-batches/" + batch["batch_id"]).json(),
                "track": rest.get("/api/" + path).json(),
                "detail": rest.get("/api/experiments/" + first["experiment_id"]).json(),
                "track_rows": {
                    r: {
                        k: rest.get(f"/api/results/{r}/tables/{k}").json()["rows"]
                        for k in ("portfolio_daily_account", "terminal_holdings", "input_versions")
                    }
                    for r in refs[1:]
                },
            }
        with isolated_clone(settings, tmp_path) as clone:
            archive = tmp_path / "backup"
            original = backup(settings, archive)
            record(
                "source_backup",
                sha256=original,
                original_report_refs=refs,
                decision_through=expected["track"]["decision_through"],
                terminal_cash=expected["reports"][refs[1]]["account_snapshot"]["cash"],
            )
            target = tmp_path / "package"
            digest, package = prepare(clone, archive, original, identities, target, originals)
            record(
                "restored_source_inventory",
                source=package["source"],
                target=package["target"],
                package_sha256=digest,
                selected=package["selected_owners"],
                excluded=package["excluded_owners"],
                needs_review=package["needs_review"],
            )
            assert not package["needs_review"], package["needs_review"]
            assert {e["detail"]["experiment_id"] for e in package["experiments"]} == {
                first["experiment_id"],
                second.experiment_id,
                batch["items"][0]["experiment_id"],
            }
            assert len(package["tracks"][0]["publications"]) == 2
            assert {r["id"] for r in package["tombstones"]} >= {deleted}
            mounted = target / "mounted"
            mounted.mkdir()
            with storage(clone) as s3:
                dest_bucket = "retained-r2-" + uuid4().hex
                s3.create_bucket(Bucket=dest_bucket)
                counts = stage(
                    target, digest, s3, dest_bucket, target / "import.sql", data_mount=mounted,
                )
                assert not s3.list_objects_v2(Bucket=dest_bucket, Prefix="data/")["KeyCount"]
                record("staged_objects_verified", counts=counts)
                assert counts["reports"] == 5
            (target / "expected.json").write_text(json.dumps(expected))
            subprocess.run(
                ["node", "--test", "apps/web/worker/test/retained-workspace.acceptance.mjs"],
                check=True,
                cwd=Path(__file__).resolve().parents[4],
                env={
                    **os.environ,
                    "THESISTRACE_RETAINED_PACKAGE": str(target),
                    "THESISTRACE_RETAINED_DATA_MOUNT": str(mounted),
                    "THESISTRACE_RETAINED_LOG": str(journal),
                },
            )
            with open_core_runtime(clone) as restored:
                from thesistrace.research_authoring.forward import GetForward

                track_record = restored.forward_tests.get(
                    ResearchActor.owner(TEST_RESEARCHER.researcher_id),
                    GetForward(id=track["forward_test_id"]),
                )
                assert track_record.result_ref == expected["track"]["result_ref"]
                assert str(track_record.decision_through) == "2025-09-03"
                account, positions, _ = restored.results.account(
                    ResearchActor.owner(TEST_RESEARCHER.researcher_id),
                    "account." + track_record.result_ref,
                )
                assert (
                    account["cash"]
                    == expected["reports"][track_record.result_ref]["account_snapshot"]["cash"]
                )
                holdings = expected["track_rows"][track_record.result_ref]["terminal_holdings"]
                assert positions[0]["execution_shares"] == holdings[0]["values"]["shares"]
                page = restored.results.read(
                    ResearchActor.owner(TEST_RESEARCHER.researcher_id),
                    ResultQuery(result_ref=track_record.result_ref, table="terminal_holdings"),
                )
                assert page.root["rows"] == holdings
                assert holdings[0]["values"]["sellable_shares"] > 0
                with restored.database.transaction() as tx:
                    assert (
                        tx.execute("SELECT COUNT(*) n FROM research_runs.runs").fetchone()["n"] == 3
                    )
                record(
                    "source_after_rollback",
                    result_ref=track_record.result_ref,
                    through=str(track_record.decision_through),
                    cash=account["cash"],
                    holdings=[p["values"] for p in holdings],
                    experiment_count=3,
                )
            if destination := os.getenv("THESISTRACE_RETAINED_EVIDENCE"):
                (Path(destination) / "retained-acceptance.json").write_text(
                    json.dumps(
                        {
                            "backup_sha256": original,
                            "package_sha256": digest,
                            "counts": counts,
                            "journal": journal.name,
                            "verified": list(expected),
                        }
                    )
                )
    except Exception as error:
        record("failed", error_type=type(error).__name__)
        raise
    finally:
        drop_product_schemas(settings)


@pytest.mark.skipif(not core_environment_is_configured(), reason="isolated source cluster required")
def test_archived_strategy_keeps_its_request_and_runs_with_original_costs(
    tmp_path, monkeypatch, pro_quota_policy
):
    from pydantic import TypeAdapter
    from research_agent_mcp_runtime import field_catalog, publish_current_data
    from test_core_current_head_research_run_execution import _canonical
    from test_python_direct_strategy import SESSIONS, command

    from thesistrace._postgres import PostgresDatabase, initialize_schemas
    from thesistrace._postgres.schema import verify_schemas
    from thesistrace.entrypoints import runtime as services
    from thesistrace.entrypoints import schema as core_schema
    from thesistrace.migrations import research_versions_0018 as upgrade
    from thesistrace.research_definition import default_simulation_costs
    from thesistrace.research_run.models import ResearchRunSubmissionCommand, StartTrackingCommand
    from thesistrace.researcher import ResearcherService

    settings = isolated_core_settings(tmp_path / "market")
    settings.data_mount.mkdir(parents=True)
    use_source_postgres_tools(tmp_path, monkeypatch)
    drop_product_schemas(settings)
    db = PostgresDatabase(settings.database_url)
    db.open()
    try:
        initialize_schemas(db, upgrade.previous_schemas())
        ResearcherService(db).bootstrap(TEST_RESEARCHER)
        market = _canonical(SESSIONS, price_offset=0, available_field_id="price.close.adjusted")
        market["field_catalog"] = field_catalog(SESSIONS[0])
        publish_current_data(settings, market=market)
        owner = TEST_RESEARCHER.researcher_id
        raw = command("archived-private-cost")
        raw["costs"] = {**default_simulation_costs().model_dump(mode="json"), "slippage_bps": "10"}
        raw["program"] = {
            "source": "from quantgrove import target_weights\n"
            "def decide(data, account, state):\n"
            f"    if data.session >= {SESSIONS[3]!r}:\n"
            "        return target_weights({data.candidates[0]: 0.5})\n"
            "    return None\n"
        }
        with monkeypatch.context() as old:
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
            with open_core_runtime(settings) as runtime:
                run = runtime.research_runs.admit(
                    owner, TypeAdapter(ResearchRunSubmissionCommand).validate_python(raw)
                )
                assert runtime.research_runs.process_next()
                deleted_raw = {**raw, "request_id": "archived-then-erased"}
                erased = runtime.research_runs.admit(
                    owner, TypeAdapter(ResearchRunSubmissionCommand).validate_python(deleted_raw)
                )
                assert runtime.research_runs.process_next()
                track = runtime.research_runs.start_tracking(
                    owner, run.id, StartTrackingCommand(request_id="original-track")
                )
                assert (
                    upgrade.migrate(db, runtime.publication, settings, apply=True)["status"]
                    == "applied"
                )
        with TestClient(create_initialized_test_app(settings)) as rest:
            old_ref = rest.get("/api/experiments/" + erased.id).json()["result_ref"]
            assert (
                rest.delete(
                    "/api/experiments/" + erased.id, headers={"Idempotency-Key": "old-deletion"}
                ).status_code
                == 204
            )
        archive = tmp_path / "backup"
        digest = backup(settings, archive)
        target = tmp_path / "target"
        with isolated_clone(settings, tmp_path) as clone:
            key, doc = prepare(
                clone,
                archive,
                digest,
                {str(owner): "user_archived"},
                target,
                [
                    {
                        "owner": str(owner),
                        "operation": "research-runs.admit/v1",
                        "arguments": original,
                    }
                    for original in (raw, deleted_raw)
                ],
            )
            assert not doc["needs_review"], doc["needs_review"]
            receipts = {r["id"]: r for r in doc["retired_admissions"]}
            assert set(receipts) == {run.id, erased.id}
            assert receipts[run.id]["header_ref"] and receipts[erased.id]["header_ref"] is None
            rule = next(iter(doc["tracks"][0]["resolved_rules"].values()))
            assert str(rule["slippage_bps"]) == "10"
            mounted = target / "mounted"
            mounted.mkdir()
            with storage(clone) as s3:
                bucket = "retained-r2-" + uuid4().hex
                s3.create_bucket(Bucket=bucket)
                stage(target, key, s3, bucket, target / "import.sql", data_mount=mounted)
                assert not s3.list_objects_v2(Bucket=bucket, Prefix="data/")["KeyCount"]
        with TestClient(create_initialized_test_app(settings)) as rest:
            runtime = rest.app.state.core_runtime
            runtime.forward_tests.clock = lambda: datetime.fromisoformat(
                SESSIONS[-1] + "T16:00:00+08:00"
            )
            path = "/api/forward-tests/" + track.id
            original = rest.get(path).json()
            assert (
                rest.post(path + "/refresh", json={"request_id": "advance"}).json()["outcome"]
                == "queued"
            )
            assert runtime.forward_worker.process_next(
                capacity=settings.tracking_execution_memory_bytes
            )
            now = rest.get(path).json()
            assert now["decision_through"] == SESSIONS[-1], now
            report = rest.get("/api/results/" + now["result_ref"]).json()
            positions = rest.get(
                "/api/results/" + now["result_ref"] + "/tables/terminal_holdings"
            ).json()["rows"]
            assert positions
            expected = {
                "track": track.id,
                "experiment": run.id,
                "key": raw["request_id"],
                "deleted_key": deleted_raw["request_id"],
                "erased_id": erased.id,
                "erased_ref": old_ref,
                "old_ref": original["result_ref"],
                "day": SESSIONS[-1],
                "cash": report["account_snapshot"]["cash"],
                "positions": positions,
            }
            (target / "expected.json").write_text(json.dumps(expected))
        subprocess.run(
            ["node", "--test", "apps/web/worker/test/retained-archive.acceptance.mjs"],
            cwd=Path(__file__).resolve().parents[4],
            check=True,
            env={
                **os.environ,
                "THESISTRACE_RETAINED_PACKAGE": str(target),
                "THESISTRACE_RETAINED_DATA_MOUNT": str(mounted),
            },
        )
    finally:
        db.close()
        drop_product_schemas(settings)
