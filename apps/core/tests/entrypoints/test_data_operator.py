from __future__ import annotations

import json
from datetime import UTC, date, datetime
from pathlib import Path

import pytest

from thesistrace.adapters.tushare_provider import TushareSourceError
from thesistrace.data import (
    DataOperatorError,
    DataSourceError,
    FinancialCollectionError,
)
from thesistrace.entrypoints import data_operator, market


@pytest.mark.parametrize("damage", (None, "missing", "corrupt"))
def test_explicit_generation_audit_is_offline_and_preserves_head(
    tmp_path, monkeypatch, capsys, damage,
):
    from thesistrace.data.generation_store import MountedGenerationStore
    from thesistrace.data.head_store import MountedDatasetHeadStore
    from thesistrace.fixture import build_minimal_canonical_fixture

    store = MountedGenerationStore(tmp_path)
    generation = store.materialize(
        build_minimal_canonical_fixture(), prepared_at=datetime(2026, 8, 9, tzinfo=UTC),
        source_name="fixture", source_lineage={"fixture": "audit"},
    )
    heads = MountedDatasetHeadStore(tmp_path)
    with heads.resolved_pointer_candidate(generation.manifest_sha256) as candidate:
        heads.compare_and_swap_pointer_resolved(
            expected_generation_manifest_sha256=None, candidate=candidate,
        )
    head_bytes = (tmp_path / "HEAD.json").read_bytes()
    monkeypatch.setenv("THESISTRACE_DATA_MOUNT", str(tmp_path))
    monkeypatch.delenv("THESISTRACE_DATABASE_URL", raising=False)
    monkeypatch.delenv("THESISTRACE_TUSHARE_TOKEN", raising=False)
    if damage:
        path = next((tmp_path / "objects").rglob("*.parquet"))
        if damage == "missing":
            path.unlink()
        else:
            path.write_bytes(b"corrupt previously published object")
        with pytest.raises(SystemExit):
            data_operator.main([
                "audit-generation", "--generation-manifest-sha256", generation.manifest_sha256,
            ])
        assert json.loads(capsys.readouterr().err)["code"] == "GENERATION_AUDIT_FAILED"
    else:
        data_operator.main([
            "audit-generation", "--generation-manifest-sha256", generation.manifest_sha256,
        ])
        assert json.loads(capsys.readouterr().out) == {
            "status": "validated", "generation_manifest_sha256": generation.manifest_sha256,
            "data_through_session": generation.data_through_session,
        }
    assert (tmp_path / "HEAD.json").read_bytes() == head_bytes


def test_bootstrap_cli_exposes_an_explicit_start_date(
    capsys: pytest.CaptureFixture[str],
) -> None:
    with pytest.raises(SystemExit) as exit_status:
        data_operator.main(["bootstrap", "--help"])

    assert exit_status.value.code == 0
    assert "--start-date START_DATE" in capsys.readouterr().out


@pytest.mark.parametrize(
    ("command", "expected"),
    [
        (
            "probe-financial",
            ("--reference-instrument", "--comparison-shard"),
        ),
        (
            "collect-financial",
            ("--generation-manifest-sha256", "--capability-report"),
        ),
        (
            "bootstrap-financial",
            (
                "--generation-manifest-sha256",
                "--capability-report",
                "--observation-through-session",
            ),
        ),
    ],
)
def test_private_financial_operator_exposes_explicit_contract_inputs(
    capsys: pytest.CaptureFixture[str],
    command: str,
    expected: tuple[str, ...],
) -> None:
    with pytest.raises(SystemExit) as exit_status:
        data_operator.main([command, "--help"])

    assert exit_status.value.code == 0
    output = capsys.readouterr().out
    assert all(item in output for item in expected)
    if command in {"collect-financial", "bootstrap-financial"}:
        assert "--date-shard" not in output


def test_financial_probe_does_not_require_database_or_data_mount(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    class FakeTransport:
        def close(self) -> None:
            pass

    class FakeReport:
        @staticmethod
        def descriptor() -> dict[str, str]:
            return {"status": "probed"}

    def reject_database(_url: str) -> object:
        raise AssertionError("financial probe opened the database")

    monkeypatch.delenv("THESISTRACE_DATABASE_URL", raising=False)
    monkeypatch.delenv("THESISTRACE_DATA_MOUNT", raising=False)
    monkeypatch.setenv("THESISTRACE_TUSHARE_TOKEN", "test-token")
    monkeypatch.setattr(data_operator, "PostgresDatabase", reject_database)
    monkeypatch.setattr(market, "HttpTushareTransport", lambda **_kwargs: FakeTransport())
    monkeypatch.setattr(market, "TushareAdapter", lambda **_kwargs: object())
    monkeypatch.setattr(data_operator, "TushareFinancialSource", lambda provider: provider)
    monkeypatch.setattr(
        data_operator,
        "probe_financial_capability",
        lambda *_args, **_kwargs: FakeReport(),
    )

    data_operator.main(
        [
            "probe-financial",
            "--reference-instrument",
            "000001.SZ",
            "--comparison-shard",
            "2026:20260101:20261231",
        ]
    )

    assert json.loads(capsys.readouterr().out) == {"status": "probed"}


def test_bootstrap_cli_passes_the_explicit_start_date_to_the_operator(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
) -> None:
    received: dict[str, object] = {}

    class FakeDatabase:
        def __init__(self, _url: str) -> None:
            pass

        def open(self) -> None:
            pass

        def close(self) -> None:
            pass

    class FakeOperator:
        def __init__(self, *_args: object, **_kwargs: object) -> None:
            pass

        def bootstrap(self, **arguments: object) -> dict[str, str]:
            received.update(arguments)
            return {"status": "succeeded"}

    monkeypatch.setenv("THESISTRACE_DATABASE_URL", "postgresql://unused")
    monkeypatch.setenv("THESISTRACE_DATA_MOUNT", str(tmp_path))
    monkeypatch.setenv(
        "THESISTRACE_BENCHMARK_MOUNT",
        str(tmp_path.parent / f"{tmp_path.name}-benchmark-data"),
    )
    monkeypatch.setattr(data_operator, "PostgresDatabase", FakeDatabase)
    monkeypatch.setattr(data_operator, "verify_core_schema", lambda _database: None)
    monkeypatch.setattr(data_operator, "ReplayTushareProvider", lambda _path: object())
    monkeypatch.setattr(
        data_operator,
        "TushareDataSource",
        lambda *, provider, progress, checkpoint_root: provider,
    )
    monkeypatch.setattr(data_operator, "DataOperator", FakeOperator)

    data_operator.main(
        [
            "bootstrap",
            "--idempotency-key",
            "one-month",
            "--start-date",
            "2026-07-03",
            "--as-of",
            "2026-08-03T18:00:00+08:00",
            "--replay",
            str(tmp_path / "unused-replay.json"),
        ]
    )

    assert json.loads(capsys.readouterr().out) == {"status": "succeeded"}
    assert received == {
        "idempotency_key": "one-month",
        "start_date": date(2026, 7, 3),
        "as_of": datetime.fromisoformat("2026-08-03T18:00:00+08:00"),
    }


def test_data_operator_cli_preserves_tushare_failure_diagnostic(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    source_failure = TushareSourceError(
        "UPSTREAM_RATE_LIMITED",
        source_code=40203,
        api_name="adj_factor",
    )
    data_failure = DataSourceError("unavailable", detail_code="UPSTREAM_RATE_LIMITED")
    data_failure.__cause__ = source_failure
    operator_failure = DataOperatorError("SOURCE_UNAVAILABLE")
    operator_failure.__cause__ = data_failure

    def fail(_arguments: list[str] | None = None) -> None:
        raise operator_failure

    monkeypatch.setattr(data_operator, "_run", fail)

    with pytest.raises(SystemExit) as failure:
        data_operator.main(["bootstrap"])

    assert failure.value.code == 2
    assert json.loads(capsys.readouterr().err) == {
        "status": "failed",
        "code": "SOURCE_UNAVAILABLE",
        "error": {
            "category": "unavailable",
            "reason_code": "UPSTREAM_RATE_LIMITED",
            "source_code": 40203,
            "api_name": "adj_factor",
        },
    }


def test_financial_operator_failure_identifies_only_the_failed_shard(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    def fail(_arguments: list[str] | None = None) -> None:
        raise FinancialCollectionError(
            "UPSTREAM_RATE_LIMITED",
            endpoint="cashflow",
            instrument="000001.SZ",
            shard="complete-history",
        )

    monkeypatch.setattr(data_operator, "_run", fail)

    with pytest.raises(SystemExit) as failure:
        data_operator.main(["collect-financial"])

    assert failure.value.code == 2
    assert json.loads(capsys.readouterr().err) == {
        "status": "failed",
        "code": "UPSTREAM_RATE_LIMITED",
        "error": {
            "endpoint": "cashflow",
            "instrument": "000001.SZ",
            "shard": "complete-history",
        },
    }


@pytest.mark.parametrize("command", [
    "refresh", "inspect-refresh", "worker", "work-refresh", "refresh-financial", "refresh-industry",
    "inspect-financial-refresh", "inspect-industry-refresh", "reproject-financial",
])
def test_retired_family_cli_cannot_publish_independently(command, capsys):
    with pytest.raises(SystemExit) as failure:
        data_operator.main([command, "--help"])
    assert failure.value.code == 2
    assert "invalid choice" in capsys.readouterr().err
