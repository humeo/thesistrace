from __future__ import annotations

import inspect
import json
from base64 import urlsafe_b64encode
from contextlib import contextmanager
from datetime import UTC, datetime
from hashlib import sha256
from typing import cast
from uuid import UUID

import pytest
from cryptography.fernet import Fernet

from thesistrace._postgres import PostgresDatabase
from thesistrace.research_access import ResearchActor
from thesistrace.research_errors import ResearchOperationError
from thesistrace.research_management import OrganizeCommand
from thesistrace.research_run.models import (
    ResearchRunCancelCommand,
    ResearchRunQuery,
    StartTrackingCommand,
)
from thesistrace.research_run.service import (
    PreparedResearchRunAdmission,
    ResearchRunService,
)

RESEARCHER_ID = UUID("11111111-1111-4111-8111-111111111111")
OTHER_RESEARCHER_ID = UUID("22222222-2222-4222-8222-222222222222")
CURSOR_SECRET = b"research-run-cursor-secret-32byt"


class _Rows:
    def __init__(self, row: dict[str, object] | None = None) -> None:
        self._row = row

    def fetchone(self) -> dict[str, object] | None:
        return self._row

    def fetchall(self) -> list[dict[str, object]]:
        return [] if self._row is None else [self._row]


class _Transaction:
    def __init__(self) -> None:
        self.parameters: tuple[object, ...] | None = None
        self.statements: list[str] = []

    def execute(self, statement: str, parameters: tuple[object, ...], *, prepare=None) -> _Rows:
        self.statements.append(statement)
        self.parameters = parameters
        if "research_runs.cursor_secrets" in statement:
            return _Rows({"secret": CURSOR_SECRET.hex()})
        if "WITH filtered" in statement:
            return _Rows({"total_count": 0, "id": None})
        return _Rows()


class _Database:
    def __init__(self) -> None:
        self.transaction_value = _Transaction()
        self.open_count = 0

    @contextmanager
    def transaction(self):  # type: ignore[no-untyped-def]
        self.open_count += 1
        yield self.transaction_value


def _cursor(
    *,
    researcher_id: UUID = RESEARCHER_ID,
    folder_id: str | None = "folder_default",
    research_kind: str | None = "factor_evaluation",
) -> str:
    query = ResearchRunQuery(folder_id=folder_id, research_kind=research_kind)
    payload = json.dumps({
        "version": 1, "researcher": str(researcher_id),
        "query": sha256(
            json.dumps(query.model_dump(mode="json"), sort_keys=True).encode()).hexdigest(),
        "created_at": datetime(2026, 8, 28, tzinfo=UTC).isoformat(),
        "value": datetime(2026, 8, 28, tzinfo=UTC).isoformat(), "id": "run_123",
    }, separators=(",", ":")).encode()
    return Fernet(urlsafe_b64encode(CURSOR_SECRET)).encrypt(payload).decode("ascii")


def _tampered_cursor() -> str:
    cursor = _cursor()
    replacement = "A" if cursor[24] != "A" else "B"
    return f"{cursor[:24]}{replacement}{cursor[25:]}"


def test_research_run_browser_service_surface_requires_explicit_researcher() -> None:
    expected = {
        "admit": ("self", "researcher_id", "command"),
        "list": (
            "self",
            "researcher_id",
            "folder_id",
            "research_kind",
            "cursor",
            "limit",
            "query_fields",
        ),
        "get": ("self", "researcher_id", "run_id"),
        "get_detail": ("self", "researcher_id", "run_id"),
        "organize": ("self", "actor", "run_id", "command"),
        "delete": ("self", "actor", "run_id", "command"),
        "cancel": ("self", "researcher_id", "run_id", "command"),
        "start_tracking": ("self", "researcher_id", "run_id", "command"),
        "prepare_child_admission": (
            "self",
            "researcher_id",
            "command",
            "dataset",
            "research_plan",
            "execution_memory_bytes",
        ),
    }

    for method_name, parameter_names in expected.items():
        signature = inspect.signature(getattr(ResearchRunService, method_name))
        assert tuple(signature.parameters) == parameter_names

    assert "researcher_id" in PreparedResearchRunAdmission.__annotations__


@pytest.mark.parametrize(
    "cursor_case,folder_id,research_kind",
    [
        ("malformed", "folder_default", "factor_evaluation"),
        ("tampered", "folder_default", "factor_evaluation"),
        ("other_researcher", "folder_default", "factor_evaluation"),
        ("other_folder", "folder_default", "factor_evaluation"),
        ("other_kind", "folder_default", "factor_evaluation"),
    ],
)
def test_list_cursor_rejects_malformed_or_context_mismatched_values_before_resource_query(
    cursor_case: str,
    folder_id: str,
    research_kind: str,
) -> None:
    cursor = {
        "malformed": "not-a-cursor",
        "tampered": _tampered_cursor(),
        "other_researcher": _cursor(researcher_id=OTHER_RESEARCHER_ID),
        "other_folder": _cursor(folder_id="folder_other"),
        "other_kind": _cursor(research_kind="strategy_backtest"),
    }[cursor_case]
    database = _Database()
    service = ResearchRunService(cast(PostgresDatabase, database))

    with pytest.raises(ValueError, match="ResearchRun cursor is invalid"):
        service.list(
            RESEARCHER_ID,
            folder_id=folder_id,
            research_kind=research_kind,  # type: ignore[arg-type]
            cursor=cursor,
            limit=20,
        )

    assert database.open_count == 1
    assert len(database.transaction_value.statements) == 1
    assert "research_runs.cursor_secrets" in database.transaction_value.statements[0]


def test_list_cursor_allows_limit_change_and_scopes_the_query_to_researcher() -> None:
    database = _Database()
    service = ResearchRunService(cast(PostgresDatabase, database))

    result = service.list(
        RESEARCHER_ID,
        folder_id="folder_default",
        research_kind="factor_evaluation",
        cursor=_cursor(),
        limit=7,
    )

    assert result.items == []
    assert result.next_cursor is None
    assert database.open_count == 1
    assert database.transaction_value.parameters is not None
    assert database.transaction_value.parameters[0] == RESEARCHER_ID


def test_cross_researcher_mutations_stop_before_receipt_or_target_state_checks() -> None:
    database = _Database()
    service = ResearchRunService(
        cast(PostgresDatabase, database),
        publication=object(),  # type: ignore[arg-type]
        activate_track=lambda _transaction, _researcher_id, _origin: None,  # type: ignore[arg-type]
    )

    with pytest.raises(ResearchOperationError) as missing:
        service.organize(
            ResearchActor.owner(RESEARCHER_ID), "run_owned_elsewhere",
            OrganizeCommand(request_id="rename-cross-owner", name="rename"),
        )
    assert missing.value.response.error.code == "NOT_FOUND"
    assert not any("INSERT INTO" in sql for sql in database.transaction_value.statements)
    assert database.transaction_value.parameters[-2:] == (RESEARCHER_ID, "run_owned_elsewhere")

    database.transaction_value.statements.clear()
    assert (
        service.cancel(
            RESEARCHER_ID,
            "run_owned_elsewhere",
            ResearchRunCancelCommand(request_id="cancel-cross-owner"),
        )
        is None
    )
    assert not any(
        "INSERT INTO" in sql or sql.lstrip().startswith("UPDATE")
        for sql in database.transaction_value.statements
    )
    assert database.transaction_value.parameters == (RESEARCHER_ID, "run_owned_elsewhere")

    database.transaction_value.statements.clear()
    assert (
        service.start_tracking(
            RESEARCHER_ID,
            "run_owned_elsewhere",
            StartTrackingCommand(request_id="track-cross-owner"),
        )
        is None
    )
    assert len(database.transaction_value.statements) == 1
    assert "start_tracking_receipts" not in database.transaction_value.statements[0]
