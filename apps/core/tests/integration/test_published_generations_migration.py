from datetime import UTC, datetime
from uuid import uuid4

import psycopg
import pytest
from psycopg import sql
from psycopg.conninfo import conninfo_to_dict, make_conninfo

from thesistrace._postgres import PostgresDatabase, initialize_schemas
from thesistrace.data.admission import DatasetAdmissionService
from thesistrace.data.generation_store import MountedGenerationStore
from thesistrace.data.head_store import DatasetHeadError
from thesistrace.entrypoints.schema import verify_core_schema
from thesistrace.fixture import build_minimal_canonical_fixture
from thesistrace.migrations.billing_0011 import release_schemas
from thesistrace.migrations.published_generations_0012 import SOURCE, migrate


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
    verify_core_schema(prior_database)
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
