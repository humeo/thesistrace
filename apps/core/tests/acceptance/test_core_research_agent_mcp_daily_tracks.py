from __future__ import annotations

from pathlib import Path

import pytest
from core_runtime import TEST_RESEARCHER, drop_product_schemas, isolated_core_settings
from psycopg.errors import CheckViolation
from psycopg.types.json import Jsonb

from thesistrace._postgres import PostgresDatabase
from thesistrace.entrypoints.runtime import (
    core_environment_is_configured,
)
from thesistrace.entrypoints.schema import initialize_core

pytestmark = pytest.mark.skipif(
    not core_environment_is_configured(),
    reason="the isolated Core PostgreSQL/RustFS runtime is not configured",
)


def test_daily_track_action_receipts_reject_malformed_durable_outcomes(tmp_path: Path) -> None:
    settings = isolated_core_settings(tmp_path / "receipt-data")
    settings.data_mount.mkdir(parents=True)
    settings.batch_attempt_control_directory.mkdir(parents=True)
    drop_product_schemas(settings)
    initialize_core(settings.database_url)
    database = PostgresDatabase(settings.database_url)
    database.open()
    valid = {
        "id": "track_missing",
        "status": "active",
        "seed_run_id": "run_missing",
        "result_checksum_sha256": "f" * 64,
        "origin_session": "2026-08-04",
        "strategy_session": "2026-08-04",
    }
    malformed = (
        {**valid, "result_checksum_sha256": None},
        {**valid, "result_checksum_sha256": "not-a-checksum"},
        {**valid, "origin_session": None},
        {**valid, "origin_session": "2026/08/04"},
        {**valid, "strategy_session": {}},
        {**valid, "strategy_session": "04-08-2026"},
    )
    try:
        for index, outcome in enumerate(malformed):
            with pytest.raises(CheckViolation):
                with database.transaction() as transaction:
                    transaction.execute(
                        """
                        INSERT INTO research_runs.start_tracking_receipts (
                            researcher_id, request_id, request_fingerprint,
                            seed_run_id, track_id, outcome
                        ) VALUES (%s, %s, %s, %s, %s, %s)
                        """,
                        (
                            TEST_RESEARCHER.researcher_id,
                            f"malformed_start_tracking_{index}",
                            "f" * 64,
                            "run_missing",
                            "track_missing",
                            Jsonb(outcome),
                        ),
                    )
        for table, allowed_status in (
            ("refresh_receipts", "active"),
            ("retry_receipts", "active"),
            ("stop_receipts", "stopped"),
        ):
            malformed_actions = (
                {**valid, "status": None},
                {**valid, "status": "invalid"},
                {**valid, "status": allowed_status, "result_checksum_sha256": {}},
                {**valid, "status": allowed_status, "origin_session": "invalid"},
            )
            for index, outcome in enumerate(malformed_actions):
                with pytest.raises(CheckViolation):
                    with database.transaction() as transaction:
                        if table == "retry_receipts":
                            transaction.execute(
                                """
                                INSERT INTO daily_tracks.retry_receipts (
                                    researcher_id, request_id, request_fingerprint,
                                    track_id, progression_id, outcome
                                ) VALUES (%s, %s, %s, %s, %s, %s)
                                """,
                                (
                                    TEST_RESEARCHER.researcher_id,
                                    f"malformed_retry_{index}",
                                    "f" * 64,
                                    "track_missing",
                                    "progression_missing",
                                    Jsonb(outcome),
                                ),
                            )
                        else:
                            transaction.execute(
                                f"""
                                INSERT INTO daily_tracks.{table} (
                                    researcher_id, request_id, request_fingerprint,
                                    track_id, outcome
                                ) VALUES (%s, %s, %s, %s, %s)
                                """,
                                (
                                    TEST_RESEARCHER.researcher_id,
                                    f"malformed_{table}_{index}",
                                    "f" * 64,
                                    "track_missing",
                                    Jsonb(outcome),
                                ),
                            )
    finally:
        database.close()
        drop_product_schemas(settings)
