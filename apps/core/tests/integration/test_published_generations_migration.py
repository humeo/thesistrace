from datetime import UTC, datetime
from uuid import uuid4

import psycopg
import pytest
from psycopg import sql
from psycopg.conninfo import conninfo_to_dict, make_conninfo

from thesistrace._postgres import PostgresDatabase, initialize_schemas
from thesistrace._postgres.schema import verify_schemas
from thesistrace.data.admission import DatasetAdmissionService
from thesistrace.data.generation_store import MountedGenerationStore
from thesistrace.data.head_store import DatasetHeadError
from thesistrace.fixture import build_minimal_canonical_fixture
from thesistrace.migrations.billing_0011 import release_schemas
from thesistrace.migrations.published_generations_0012 import SOURCE, migrate, target_schemas


@pytest.fixture
def prior_database(core_settings):
    name = "published_history_" + uuid4().hex
    with psycopg.connect(core_settings.database_url, autocommit=True) as admin:
        admin.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name)))
        params = {**conninfo_to_dict(core_settings.database_url), "dbname": name}
        db = PostgresDatabase(make_conninfo(**params))
        db.open()
        try:
            initialize_schemas(db, release_schemas("0011-target.zip"))
            yield db
        finally:
            db.close()
            admin.execute(sql.SQL("DROP DATABASE {} WITH (FORCE)").format(sql.Identifier(name)))


def test_backfill_preserves_verified_receipts_and_excludes_unpublished_objects(prior_database,
                                                                              tmp_path):
    store = MountedGenerationStore(tmp_path)
    def materialize(source):
        return store.materialize(
            build_minimal_canonical_fixture(), prepared_at=datetime(2026, 8, 9, tzinfo=UTC),
            source_name=source, source_lineage={"fixture": source},
        ).manifest_sha256

    prior, swapped, candidate = [materialize(label) for label in ("retired", "swapped", "prepared")]
    with prior_database.transaction() as tx:
        tx.execute(
            "INSERT INTO data.bootstrap_operations (idempotency_key, fingerprint, status, "
            "owner_token, lease_expires_at, as_of, request_start, request_end, "
            "generation_manifest_sha256, data_through_session, prepared_at) VALUES "
            "('completed', %s, 'succeeded','owner',now(),now(),CURRENT_DATE,CURRENT_DATE, "
            "%s,CURRENT_DATE,now())", ("a" * 64, prior),
        )
        for name, ref, moved in (("swapped", swapped, True), ("prepared", candidate, False)):
            tx.execute(
                "INSERT INTO data.industry_refresh_operations "
                "(idempotency_key, fingerprint, source_generation_manifest_sha256, "
                "observation_through_session, status, composed_generation_manifest_sha256, "
                "publication_prepared_at, publication_head_moved_at) VALUES "
                "(%s,%s,%s,CURRENT_DATE,'running',%s,now(),CASE WHEN %s THEN now() END)",
                (name, "b" * 64, prior, ref, moved),
            )
    assert migrate(prior_database, tmp_path)["status"] == "validated"
    assert migrate(prior_database, tmp_path, apply=True)["publications"] == 2
    verify_schemas(prior_database, target_schemas())
    assert migrate(prior_database, tmp_path, apply=True)["status"] == "already_current"
    with prior_database.transaction() as tx:
        assert tx.execute(
            "SELECT has_table_privilege('core_runtime', 'data.published_generations', 'INSERT') "
            "AND has_table_privilege('core_runtime', 'data.published_generations', 'SELECT') "
            "AND has_sequence_privilege('core_runtime', 'data.published_generations_ordinal_seq', "
            "'USAGE') AS allowed"
        ).fetchone()["allowed"]
    snapshots = DatasetAdmissionService(prior_database, tmp_path)
    assert snapshots.resolve(prior).generation_manifest_sha256 == prior
    assert snapshots.resolve(swapped).generation_manifest_sha256 == swapped
    assert snapshots.resolve(candidate) is None


def test_unreadable_mount_rolls_back_table_history_and_fingerprint(prior_database, tmp_path):
    with pytest.raises(DatasetHeadError):
        migrate(prior_database, tmp_path / "missing", apply=True)
    with prior_database.transaction() as tx:
        assert tx.execute("SELECT to_regclass('data.published_generations') AS name"
                          ).fetchone()["name"] is None
        assert tx.execute("SELECT fingerprint FROM thesistrace_meta.schema_contract"
                          ).fetchone()["fingerprint"] == SOURCE
    assert migrate(prior_database, tmp_path, apply=True)["status"] == "applied"


def test_metric_horizon_upgrade_preserves_values_rolls_back_and_replays(prior_database, tmp_path):
    from psycopg.errors import RaiseException
    from psycopg.types.json import Jsonb

    from thesistrace.migrations import factor_metrics_0013
    from thesistrace.researcher import ResearcherIdentity, ResearcherService

    db = prior_database
    migrate(db, tmp_path, apply=True)
    owner = ResearcherIdentity(researcher_id=uuid4(), email="research@example.test",
                               display_label="Researcher")
    ResearcherService(db).bootstrap(owner)
    metrics = {"research_kind": "factor_evaluation", "one_session_rank_ic": None,
               "five_session_rank_ic": 0.125, "twenty_session_rank_ic": 0}
    immutable = {"research_kind": "factor_evaluation", "hypothesis": "unchanged"}
    with db.transaction() as tx:
        tx.execute(
            "INSERT INTO research_runs.run_ownership (researcher_id,run_id) VALUES (%s,'E1')",
            (owner.researcher_id,),
        )
        tx.execute(
            "INSERT INTO research_runs.runs (researcher_id,id,folder_id,name,"
            "requested_start_date,requested_end_date,status,immutable_input,key_metrics) "
            "VALUES (%s,'E1','folder_default','example',DATE '2025-09-01',"
            "DATE '2025-09-09','succeeded',%s,%s)",
            (owner.researcher_id, Jsonb(immutable), Jsonb(metrics)),
        )
        tx.execute("CREATE FUNCTION research_runs.reject_update() RETURNS trigger LANGUAGE plpgsql "
                   "AS $$ BEGIN RAISE EXCEPTION 'test rollback'; END $$")
        tx.execute("CREATE TRIGGER reject_update BEFORE UPDATE ON research_runs.runs FOR EACH ROW "
                   "EXECUTE FUNCTION research_runs.reject_update()")
    assert factor_metrics_0013.migrate(db)["status"] == "validated"
    with pytest.raises(RaiseException, match="test rollback"):
        factor_metrics_0013.migrate(db, apply=True)
    with db.transaction() as tx:
        assert (
            tx.execute("SELECT fingerprint FROM thesistrace_meta.schema_contract").fetchone()[
                "fingerprint"
            ]
            == factor_metrics_0013.SOURCE
        )
        assert (
            tx.execute("SELECT key_metrics FROM research_runs.runs").fetchone()["key_metrics"]
            == metrics
        )
        tx.execute("DROP TRIGGER reject_update ON research_runs.runs")
    assert factor_metrics_0013.migrate(db, apply=True)["updated_rows"] == 1
    assert factor_metrics_0013.migrate(db, apply=True)["status"] == "already_current"
    verify_schemas(db, factor_metrics_0013.target_schemas())
    with db.transaction() as tx:
        row = tx.execute("SELECT immutable_input,key_metrics FROM research_runs.runs").fetchone()
        assert row["immutable_input"] == immutable
        assert row["key_metrics"] == {
            **metrics,
            "rank_ic_by_horizon": {"1": None, "5": 0.125, "20": 0},
        }


def test_result_pages_backfill_reads_verified_reports_and_rolls_back(
    prior_database, rustfs_admin, tmp_path
):
    from psycopg.types.json import Jsonb

    from thesistrace.migrations import experiment_pages_0014 as pages
    from thesistrace.migrations import factor_metrics_0013
    from thesistrace.publication import JsonPayload, Publication, PublicationVerificationError
    from thesistrace.researcher import ResearcherIdentity, ResearcherService

    db = prior_database
    migrate(db, tmp_path, apply=True)
    factor_metrics_0013.migrate(db, apply=True)
    owner = ResearcherIdentity(
        researcher_id=uuid4(), email="reader@example.test", display_label="Reader"
    )
    ResearcherService(db).bootstrap(owner)
    bucket = "index-backfill-" + uuid4().hex
    rustfs_admin.create_bucket(Bucket=bucket)
    publication = Publication(db, rustfs_admin, bucket=bucket)
    row = dict(
        metric_id="mean_daily_rank_ic",
        metric_version="1",
        horizon_sessions=65,
        period_from="2025-01-02",
        period_to="2025-12-31",
        unit="ratio",
        value=0,
        reason=None,
    )
    prepared = publication.prepare(
        kind="research.result",
        payloads={"research_report": JsonPayload({"summary": [row]})},
        provenance={"id": "E1"},
    )
    immutable = {"research_kind": "factor_evaluation", "research_plan": {}}
    with db.transaction() as tx:
        published = publication.record(tx, prepared)
        tx.execute(
            "INSERT INTO research_runs.run_ownership(researcher_id,run_id) VALUES (%s,'E1')",
            (owner.researcher_id,),
        )
        tx.execute(
            "INSERT INTO research_runs.runs(researcher_id,id,name,folder_id,"
            "requested_start_date,requested_end_date,status,immutable_input,"
            "result_manifest_sha256,result_provenance) VALUES "
            "(%s,'E1','existing','folder_default','2025-01-02','2025-12-31',"
            "'succeeded',%s,%s,%s)",
            (owner.researcher_id, Jsonb(immutable), published.manifest_sha256, Jsonb({})),
        )
    with pytest.raises(PublicationVerificationError):
        pages.migrate(db, publication, apply=True)
    with db.transaction() as tx:
        assert (
            tx.execute("SELECT to_regclass('research_runs.list_snapshots') name").fetchone()["name"]
            is None
        )
        assert (
            tx.execute("SELECT fingerprint FROM thesistrace_meta.schema_contract").fetchone()[
                "fingerprint"
            ]
            == pages.SOURCE
        )
        tx.execute("UPDATE research_runs.runs SET result_provenance=%s", (Jsonb({"id": "E1"}),))
    assert pages.migrate(db, publication)["status"] == "validated"
    assert pages.migrate(db, publication, apply=True)["reports"] == 1
    assert pages.migrate(db, publication, apply=True)["status"] == "already_current"
    verify_schemas(db, pages.target_schemas())
    with db.transaction() as tx:
        stored = tx.execute(
            "SELECT immutable_input,result_manifest_sha256,report_metrics FROM research_runs.runs"
        ).fetchone()
        assert stored["immutable_input"] == immutable
        assert stored["result_manifest_sha256"] == published.manifest_sha256
        assert stored["report_metrics"] == [
            {
                "key": {
                    "id": "mean_daily_rank_ic",
                    "version": "1",
                    "horizon_sessions": 65,
                    "period": {"from": "2025-01-02", "to": "2025-12-31"},
                },
                "value": 0,
                "unit": "ratio",
                "reason": None,
            }
        ]

    with db.transaction() as tx:
        tx.execute("GRANT USAGE ON SCHEMA research_runs TO core_runtime")
        tx.execute("SET LOCAL ROLE core_runtime")
        tx.execute(
            "INSERT INTO research_runs.list_snapshots(id,expires_at) VALUES(%s,now())", (uuid4(),)
        )
        row = tx.execute("DELETE FROM research_runs.list_snapshots WHERE id=(SELECT id FROM "
                         "research_runs.list_snapshots WHERE expires_at<=now() ORDER BY expires_at "
                         "LIMIT 1 FOR UPDATE SKIP LOCKED) RETURNING id").fetchone()
        assert row


def test_management_upgrade_preserves_notes_and_rolls_back_late_failure(prior_database, tmp_path):
    from psycopg.errors import UniqueViolation
    from psycopg.types.json import Jsonb

    from thesistrace.migrations import experiment_pages_0014, factor_metrics_0013
    from thesistrace.migrations import research_management_0015 as management
    from thesistrace.researcher import ResearcherIdentity, ResearcherService

    db = prior_database
    migrate(db, tmp_path, apply=True)
    factor_metrics_0013.migrate(db, apply=True)
    experiment_pages_0014.migrate(db, None, apply=True)
    owner = ResearcherIdentity(
        researcher_id=uuid4(), email="notes@example.test", display_label="Owner"
    )
    ResearcherService(db).bootstrap(owner)
    original = {"research_kind": "factor_evaluation", "hypothesis": "旧假设"}
    with db.transaction() as tx:
        tx.execute(
            "INSERT INTO research_runs.run_ownership(researcher_id,run_id) VALUES(%s,'old')",
            (owner.researcher_id,),
        )
        tx.execute(
            "INSERT INTO research_runs.runs(researcher_id,id,folder_id,name,requested_start_date,"
            "requested_end_date,status,immutable_input) VALUES(%s,'old',"
            "'folder_default','existing',"
            "'2025-01-02','2025-01-02','queued',%s)",
            (owner.researcher_id, Jsonb(original)),
        )
        tx.execute(
            "INSERT INTO thesistrace_meta.migration_history(id,"
            "source_fingerprint,target_fingerprint,updated_rows) "
            "VALUES(%s,'test','test',0)",
            (management.MIGRATION,),
        )
    with db.transaction() as tx:
        tx.execute(
            "INSERT INTO research_runs.run_ownership(researcher_id,run_id) VALUES(%s,'lost')",
            (owner.researcher_id,),
        )
        tx.execute(
            "INSERT INTO research_batches.batches(researcher_id,id,batch_kind,status,scope) "
            "VALUES(%s,'batch','factor_evaluation','succeeded',%s)",
            (owner.researcher_id, Jsonb({"research_scope": {}})),
        )
        tx.execute(
            "INSERT INTO research_batches.items(researcher_id,batch_id,ordinal,item_key,"
            "research_run_id,dependency_role,outcome,run_deleted_at) "
            "VALUES(%s,'batch',1,'missing','lost','factor','succeeded',now())",
            (owner.researcher_id,),
        )
    repair = management.migrate(db)
    assert repair["status"] == "needs_repair"
    assert repair["unrecoverable_batch_results"] == [
        {"batch_id": "batch", "item_key": "missing", "experiment_id": "lost", "public_batch": True}
    ]
    with pytest.raises(ValueError, match="missing public batch"):
        management.migrate(db, apply=True)
    with db.transaction() as tx:
        tx.execute("UPDATE research_batches.batches SET scope='{}' WHERE id='batch'")
    assert management.migrate(db)["experiments"] == 1
    with pytest.raises(UniqueViolation):
        management.migrate(db, apply=True)
    with db.transaction() as tx:
        assert (
            tx.execute("SELECT to_regclass('research_runs.owner_receipts') rel").fetchone()["rel"]
            is None
        )
        assert (
            tx.execute("SELECT fingerprint FROM thesistrace_meta.schema_contract").fetchone()[
                "fingerprint"
            ]
            == management.SOURCE
        )
        tx.execute(
            "DELETE FROM thesistrace_meta.migration_history WHERE id=%s", (management.MIGRATION,)
        )
    assert management.migrate(db, apply=True)["experiments"] == 1
    assert management.migrate(db, apply=True)["status"] == "already_current"
    with db.transaction() as tx:
        assert tx.execute(
            "SELECT immutable_input,hypothesis,search_notes FROM research_runs.runs"
        ).fetchone() == {
            "immutable_input": original,
            "hypothesis": "旧假设",
            "search_notes": "旧假设",
        }


def test_forward_registration_migration_retries_and_rolls_back(prior_database, tmp_path):
    from psycopg.errors import UniqueViolation

    from thesistrace.migrations import (
        experiment_pages_0014,
        factor_metrics_0013,
        research_management_0015,
    )
    from thesistrace.migrations import forward_registration_0016 as registration

    db = prior_database
    migrate(db, tmp_path, apply=True)
    factor_metrics_0013.migrate(db, apply=True)
    experiment_pages_0014.migrate(db, None, apply=True)
    research_management_0015.migrate(db, apply=True)
    assert registration.migrate(db)["status"] == "validated"
    with db.transaction() as tx:
        tx.execute(
            "INSERT INTO "
            "thesistrace_meta.migration_history(id,source_fingerprint,"
            "target_fingerprint,updated_rows) "
            "VALUES(%s,'test','test',0)",
            (registration.MIGRATION,),
        )
    with pytest.raises(UniqueViolation):
        registration.migrate(db, apply=True)
    with db.transaction() as tx:
        assert tx.execute(
            "SELECT attnotnull FROM pg_attribute WHERE "
            "attrelid='daily_tracks.tracks'::regclass AND attname='seed_run_id'"
        ).fetchone()["attnotnull"]
        tx.execute(
            "DELETE FROM thesistrace_meta.migration_history WHERE id=%s", (registration.MIGRATION,)
        )
    assert registration.migrate(db, apply=True)["status"] == "applied"
    assert registration.migrate(db, apply=True)["status"] == "already_current"


def test_source_grant_migration_retains_archived_receipts_and_rolls_back(prior_database, tmp_path):
    from psycopg.errors import UniqueViolation
    from psycopg.types.json import Jsonb

    from thesistrace.migrations import (
        experiment_pages_0014,
        factor_metrics_0013,
        forward_registration_0016,
        research_management_0015,
        source_grants_0017,
    )
    from thesistrace.researcher import ResearcherIdentity, ResearcherService

    db = prior_database
    migrate(db, tmp_path, apply=True)
    factor_metrics_0013.migrate(db, apply=True)
    experiment_pages_0014.migrate(db, None, apply=True)
    research_management_0015.migrate(db, apply=True)
    forward_registration_0016.migrate(db, apply=True)
    owner = ResearcherIdentity(
        researcher_id=uuid4(), email="archive@example.test", display_label="Owner"
    )
    ResearcherService(db).bootstrap(owner)
    with db.transaction() as tx:
        tx.execute(
            "INSERT INTO research_runs.owner_receipts(researcher_id,operation,request_id,"
            "fingerprint,outcome) "
            "VALUES(%s,'deleted_submission','removed','hash',%s)",
            (owner.researcher_id, Jsonb({"plan_ref": "original"})),
        )
        tx.execute(
            "INSERT INTO thesistrace_meta.migration_history(id,source_fingerprint,"
            "target_fingerprint,updated_rows) "
            "VALUES(%s,'test','test',0)",
            (source_grants_0017.MIGRATION,),
        )

    def outcome():
        with db.transaction() as tx:
            return tx.execute(
                "SELECT outcome FROM research_runs.owner_receipts WHERE request_id='removed'"
            ).fetchone()["outcome"]

    with pytest.raises(UniqueViolation):
        source_grants_0017.migrate(db, apply=True)
    assert outcome() == {"plan_ref": "original"}
    with db.transaction() as tx:
        tx.execute(
            "DELETE FROM thesistrace_meta.migration_history WHERE id=%s",
            (source_grants_0017.MIGRATION,),
        )
    assert source_grants_0017.migrate(db, apply=True)["status"] == "applied"
    assert outcome() == {"plan_ref": "original", "source_grants": [["research:read"]]}
    assert source_grants_0017.migrate(db, apply=True)["status"] == "already_current"
