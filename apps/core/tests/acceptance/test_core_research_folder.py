import os
from concurrent.futures import ThreadPoolExecutor
from datetime import date
from threading import Barrier

import pytest
from core_runtime import TEST_RESEARCHER, drop_product_schemas
from core_runtime import create_initialized_test_app as create_app
from fastapi.testclient import TestClient
from pydantic import TypeAdapter

from thesistrace._postgres import PostgresDatabase
from thesistrace.alpha_language import alpha_language
from thesistrace.data import DatasetAdmissionSnapshot
from thesistrace.data.models import DatasetCoverage
from thesistrace.entrypoints.quota_policy import quota_policy_lookup
from thesistrace.entrypoints.runtime import CoreSettings, core_environment_is_configured
from thesistrace.research_folder import (
    BATCH_RESEARCH_FOLDER_ID,
    DEFAULT_FOLDER_ID,
)
from thesistrace.research_run import ImmutableRunInput, ResearchRunService
from thesistrace.research_run.models import ResearchRunAdmissionCommand


@pytest.mark.skipif(
    not core_environment_is_configured(),
    reason="the isolated Core PostgreSQL/RustFS runtime is not configured",
)
def test_folder_names_are_unique_per_researcher_after_trimming_and_ignoring_case():
    settings = CoreSettings.from_environment()
    drop_product_schemas(settings)
    with TestClient(create_app(settings)) as client:
        url = "/api/research-folders"
        created = client.post(url, json={"request_id": "first", "name": "Signals"})
        assert created.status_code == 201, created.text
        before = client.get(url).json()
        for index, name in enumerate(("Signals", "  Signals  ", "signals", "默认")):
            duplicate = client.post(url, json={"request_id": f"conflict-{index}", "name": name})
            assert duplicate.status_code == 409
            assert duplicate.json()["error"]["code"] == "STATE_CONFLICT"
        assert client.get(url).json() == before


@pytest.mark.skipif(
    not core_environment_is_configured(),
    reason="the isolated Core PostgreSQL/RustFS runtime is not configured",
)
@pytest.mark.parametrize(
    "operations",
    [("create", "create"), ("rename", "rename"), ("create", "rename")],
)
def test_concurrent_folder_mutations_accept_only_one_owner_of_a_name(operations) -> None:
    settings = CoreSettings.from_environment()
    drop_product_schemas(settings)

    with TestClient(create_app(settings)) as client:
        originals = [
            client.post("/api/research-folders", json={"request_id": name, "name": name}).json()
            for name in ("First", "Second")
        ]
        barrier = Barrier(2, timeout=10)

        def submit(index):
            barrier.wait()
            name = "Concurrent Signals" if index == 0 else "  concurrent signals  "
            if operations[index] == "create":
                return client.post(
                    "/api/research-folders", json={"request_id": f"race-{index}", "name": name}
                )
            return client.patch(
                f"/api/research-folders/{originals[index]['folder_id']}",
                json={"request_id": f"race-{index}", "name": name},
            )

        with ThreadPoolExecutor(max_workers=2) as executor:
            pending = [executor.submit(submit, index) for index in range(2)]
            responses = [future.result(timeout=20) for future in pending]
        assert sum(response.status_code in {200, 201} for response in responses) == 1
        rejection = next(response for response in responses if response.status_code == 409)
        assert rejection.json()["error"]["code"] == "STATE_CONFLICT"
        stored = client.get("/api/research-folders").json()["items"]
        assert sum(folder["name"].lower() == "concurrent signals" for folder in stored) == 1
        for original, operation, response in zip(originals, operations, responses, strict=True):
            if operation == "create" or response.status_code == 409:
                assert original["folder_id"] in {row["folder_id"] for row in stored}


@pytest.mark.skipif(
    not core_environment_is_configured(),
    reason="the isolated Core PostgreSQL/RustFS runtime is not configured",
)
def test_fresh_core_has_both_deterministic_system_folders_and_public_read_contract() -> None:
    settings = CoreSettings.from_environment()
    drop_product_schemas(settings)

    with TestClient(create_app(settings)) as client:
        response = client.get("/api/research-folders")
        assert response.status_code == 200
        assert response.json() == {
            "items": [{"folder_id": DEFAULT_FOLDER_ID, "name": "默认", "kind": "default"}],
            "next_cursor": None,
        }

    database = PostgresDatabase(settings.database_url)
    database.open()
    try:
        with database.transaction() as transaction:
            row = transaction.execute(
                """
                SELECT count(*) AS count,
                       count(*) FILTER (WHERE is_default) AS default_count,
                       count(*) FILTER (
                           WHERE id = 'folder_batch_research'
                       ) AS batch_folder_count
                FROM research_folders.folders
                """
            ).fetchone()
        assert row == {"count": 2, "default_count": 1, "batch_folder_count": 1}
    finally:
        database.close()

    with TestClient(create_app(settings)) as restarted:
        folders = restarted.get("/api/research-folders").json()["items"]
        assert [row["folder_id"] for row in folders] == [DEFAULT_FOLDER_ID]


@pytest.mark.skipif(
    not core_environment_is_configured(),
    reason="the isolated Core PostgreSQL/RustFS runtime is not configured",
)
def test_custom_folder_mutations_and_database_guards_are_transactional() -> None:
    settings = CoreSettings.from_environment()
    drop_product_schemas(settings)

    with TestClient(create_app(settings)) as client:
        blank = client.post("/api/research-folders", json={"request_id": "blank", "name": "   "})
        assert blank.status_code == 422
        nested = client.post(
            "/api/research-folders",
            json={"request_id": "nested", "name": "Momentum", "parent_id": DEFAULT_FOLDER_ID},
        )
        assert nested.status_code == 422

        created = client.post(
            "/api/research-folders", json={"request_id": "create", "name": "  Momentum  "}
        )
        assert created.status_code == 201
        folder = created.json()
        assert folder["name"] == "Momentum"
        assert folder["kind"] == "regular"
        assert (
            client.get("/api/research-folders").json()["items"][-1]["folder_id"]
            == folder["folder_id"]
        )

        renamed = client.patch(
            f"/api/research-folders/{folder['folder_id']}",
            json={"request_id": "rename", "name": "Signals"},
        )
        assert renamed.status_code == 200
        assert renamed.json() == {**folder, "request_id": "rename", "name": "Signals"}
        for system_id in (DEFAULT_FOLDER_ID, BATCH_RESEARCH_FOLDER_ID):
            rename_system = client.patch(
                f"/api/research-folders/{system_id}",
                json={"request_id": system_id, "name": "Other"},
            )
            assert rename_system.status_code == 409
            assert rename_system.json()["error"]["code"] == "STATE_CONFLICT"
            delete_system = client.delete(
                f"/api/research-folders/{system_id}", headers={"Idempotency-Key": system_id}
            )
            assert delete_system.status_code == 409
            assert delete_system.json()["error"]["code"] == "STATE_CONFLICT"

        sessions = (date(2026, 8, 3), date(2026, 8, 4))
        snapshot = DatasetAdmissionSnapshot(
            family_coverage={
                "equity.eod_price": DatasetCoverage(start=sessions[0], end=sessions[-1]),
            },
            generation_manifest_sha256="a" * 64,
            data_through_session=sessions[-1],
            coverage_start=sessions[0],
            coverage_end=sessions[-1],
            research_sessions=sessions,
            available_field_ids=frozenset({"price.close.adjusted"}),
            maximum_universe_cardinality=lambda _universe, _start, _end: 1,
            universe_member_union_cardinalities=lambda _universe, windows: tuple(
                1 for _ in windows
            ),
            financial_research_readiness="not_ready",
        )
        admitted = ResearchRunService(
            client.app.state.core_runtime.database,
            quota_policy=quota_policy_lookup(os.environ["THESISTRACE_AUTH_INTERNAL_ORIGIN"]),
            compile_formula=alpha_language.compile,
            current_dataset=lambda: snapshot,
        ).admit(
            TEST_RESEARCHER.researcher_id,
            TypeAdapter(ResearchRunAdmissionCommand).validate_python(
                {
                    "request_id": "folder-guard",
                    "folder_id": folder["folder_id"],
                    "name": "Folder guard",
                    "formula": "close",
                    "start_date": sessions[0].isoformat(),
                    "end_date": sessions[-1].isoformat(),
                    "universe": "top300",
                    "neutralization": "none",
                    "research_kind": "factor_evaluation",
                }
            ),
        )
        assert admitted.status == "queued"

        nonempty = client.delete(
            f"/api/research-folders/{folder['folder_id']}", headers={"Idempotency-Key": "delete"}
        )
        assert nonempty.status_code == 409
        assert nonempty.json()["error"]["code"] == "STATE_CONFLICT"
        assert client.get("/api/research-folders").json()["items"][-1]["name"] == "Signals"

        second = client.post(
            "/api/research-folders",
            json={
                "request_id": "second",
                "name": "Disposable",
            },
        ).json()
        url = f"/api/research-folders/{second['folder_id']}"
        assert client.delete(url, headers={"Idempotency-Key": "remove"}).status_code == 204
        assert client.delete(url, headers={"Idempotency-Key": "remove"}).status_code == 204
        assert client.delete(url, headers={"Idempotency-Key": "another"}).status_code == 404

        database = PostgresDatabase(settings.database_url)
        database.open()
        try:
            with database.transaction() as transaction:
                columns = transaction.execute(
                    """
                    SELECT column_name
                    FROM information_schema.columns
                    WHERE table_schema = 'research_folders' AND table_name = 'folders'
                    ORDER BY ordinal_position
                    """
                ).fetchall()
                stored_run = transaction.execute(
                    """
                    SELECT folder_id, status, immutable_input
                    FROM research_runs.runs
                    WHERE id = %s
                    """,
                    (admitted.id,),
                ).fetchone()
            assert [row["column_name"] for row in columns] == [
                "researcher_id",
                "id",
                "name",
                "is_default",
                "created_at",
                "updated_at",
            ]
            assert stored_run is not None
            assert stored_run["folder_id"] == folder["folder_id"]
            assert stored_run["status"] == "queued"
            immutable_input = ImmutableRunInput.model_validate(stored_run["immutable_input"])
            assert immutable_input.research_kind == "factor_evaluation"
            assert immutable_input.canonical_value() == stored_run["immutable_input"]
        finally:
            database.close()
