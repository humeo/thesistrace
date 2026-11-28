from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.request
from functools import lru_cache
from pathlib import Path
from threading import Event
from urllib.parse import urlencode, urlsplit

import boto3

from thesistrace._postgres import PostgresDatabase
from thesistrace.data import MountedDatasetHeadStore
from thesistrace.entrypoints.runtime import CoreSettings
from thesistrace.product_state import product_state_counts
from thesistrace.publication.serialization import canonical_json_bytes

EXPECTED_OVERVIEW = {
    "market_coverage": {"start": "2009-12-07", "end": "2026-08-05"},
    "financial_coverage": {
        "start": "2010-01-01",
        "discovery_baseline_session": "2026-08-05",
        "discovery_attempted_through_session": "2026-08-05",
        "discovery_complete_through_session": "2026-08-05",
        "historical_reconciliation_watermark": "2026-08-05",
        "revision_coverage": "source-dated-and-first-observed-corrections",
        "seed_policy": "annual-stock-and-ttm-dependency-seeds",
        "readiness_status": "ready",
        "pending_instrument_count": 0,
        "discovery_gap_count": 0,
        "earliest_unresolved_date": None,
        "sparse_facts": True,
    },
    "industry_coverage": {
        "start": "2009-12-07",
        "observation_through_session": "2026-08-05",
        "classification_version": "SW2021",
    },
    "benchmark_coverage": {"start": "2010-01-04", "end": "2026-08-05"},
    "data_through_session": "2026-08-05",
    "market_research_readiness": True,
    "benchmark_research_readiness": True,
    # Market warmup starts in December; statement coverage starts in January.
    "financial_research_readiness": "ready_with_gaps",
    "industry_research_readiness": True,
}
READY_DEPENDENCIES = {
    "postgresql": {"status": "ready", "code": "POSTGRESQL_READY"},
    "rustfs": {"status": "ready", "code": "RUSTFS_READY"},
    "dataset_store": {"status": "ready", "code": "DATASET_STORE_READY"},
    "auth": {"status": "ready", "code": "AUTH_READY"},
}
UNAVAILABLE_DEPENDENCY_CODES = {
    "postgresql": "POSTGRESQL_UNAVAILABLE",
    "rustfs": "RUSTFS_UNAVAILABLE",
    "dataset_store": "DATASET_STORE_UNAVAILABLE",
    "auth": "AUTH_UNAVAILABLE",
}
HTTP_REQUEST_TIMEOUT_SECONDS = 10


def main() -> None:
    phases = {
        "before",
        "persisted",
        "reset",
        "health",
        "readiness-outage",
        "observability",
        "operator-access",
        "operator-transferred",
    }
    if len(sys.argv) != 2 or sys.argv[1] not in phases:
        raise SystemExit(f"usage: production_image_smoke.py {{{'|'.join(sorted(phases))}}}")
    phase = sys.argv[1]
    api_origin = _required_environment("THESISTRACE_TEST_API_ORIGIN").rstrip("/")
    web_origin = _required_environment("THESISTRACE_TEST_WEB_ORIGIN").rstrip("/")
    state_path = Path(_required_environment("THESISTRACE_TEST_SMOKE_STATE"))
    assert "THESISTRACE_TUSHARE_TOKEN" not in os.environ
    _assert_web_image(web_origin)
    if phase == "health":
        result = _verify_health(api_origin)
    elif phase == "readiness-outage":
        result = _verify_readiness_outage(
            api_origin,
            _required_environment("THESISTRACE_TEST_UNAVAILABLE_DEPENDENCY"),
        )
    elif phase == "operator-access":
        result = _qualify_operator_access(web_origin)
    elif phase == "operator-transferred":
        result = _qualify_operator_transfer(web_origin)
    elif phase == "observability":
        batch_id = json.loads(state_path.read_text())["batch_id"]
        result = _verify_observability_evidence(state_path.parent, batch_id)
    else:
        settings = CoreSettings.from_environment()
        _ensure_researcher_bootstrap(api_origin)
        if phase == "before":
            result = _before_restart(api_origin, settings)
            state_path.write_text(json.dumps(result, sort_keys=True))
        else:
            before = json.loads(state_path.read_text())
            if phase == "persisted":
                result = _verify_persisted_state(api_origin, settings, before)
            else:
                result = _after_product_state_reset(api_origin, settings, before)
    print(json.dumps(result, sort_keys=True))


def _qualify_operator_access(
    gateway_origin: str,
) -> dict[str, object]:
    sessions = _operator_sessions()
    operator = sessions["initial_operator"]
    successor = sessions["successor_operator"]
    revocation_target = sessions["revocation_target"]
    ordinary = _auth_session()

    status, capability, capability_request_id = _gateway_json(
        gateway_origin,
        "GET",
        "/api/auth/operator/capability",
        cookie=operator["cookie"],
    )
    assert status == 200
    assert capability == {"operator": True}
    for denied_cookie, path in (
        (ordinary["cookie"], "/api/auth/operator/capability"),
        (successor["cookie"], "/api/auth/operator/researchers"),
        (ordinary["cookie"], "/operator/researchers"),
    ):
        denied_status, denied_body, _ = _gateway_json(
            gateway_origin,
            "GET",
            path,
            cookie=denied_cookie,
        )
        assert denied_status == 404
        assert denied_body is None

    page_status, page_body, _ = _gateway_bytes(
        gateway_origin,
        "GET",
        "/operator/researchers",
        cookie=operator["cookie"],
    )
    assert page_status == 200
    assert b'<div id="root"></div>' in page_body
    directory_status, directory, directory_request_id = _gateway_json(
        gateway_origin,
        "GET",
        "/api/auth/operator/researchers",
        cookie=operator["cookie"],
    )
    assert directory_status == 200
    assert isinstance(directory, dict)
    items = directory.get("items")
    assert isinstance(items, list)
    researcher_ids = {
        item.get("researcher_id") for item in items if isinstance(item, dict)
    }
    assert {
        operator["researcher_id"],
        successor["researcher_id"],
        revocation_target["researcher_id"],
    } <= researcher_ids

    revoke_proof = _operator_proof(
        gateway_origin,
        operator["cookie"],
        {
            "operation": "researcher.sessions.revoke",
            "researcher_id": revocation_target["researcher_id"],
        },
    )
    revoke_status, revoked, revoke_request_id = _gateway_json(
        gateway_origin,
        "POST",
        "/api/auth/operator/researchers/sessions/revoke",
        cookie=operator["cookie"],
        body={
            "proof": revoke_proof,
            "researcher_id": revocation_target["researcher_id"],
        },
    )
    assert revoke_status == 200
    assert isinstance(revoked, dict)
    assert revoked.get("researcher_id") == revocation_target["researcher_id"]
    assert revoked.get("revoked_session_count") == 1
    replay_status, _, _ = _gateway_json(
        gateway_origin,
        "POST",
        "/api/auth/operator/researchers/sessions/revoke",
        cookie=operator["cookie"],
        body={
            "proof": revoke_proof,
            "researcher_id": revocation_target["researcher_id"],
        },
    )
    assert replay_status == 400
    revoked_session_status, revoked_session, _ = _gateway_json(
        gateway_origin,
        "GET",
        "/api/auth/get-session",
        cookie=revocation_target["cookie"],
    )
    assert revoked_session_status == 200
    assert revoked_session is None
    preserved_status, preserved_capability, _ = _gateway_json(
        gateway_origin,
        "GET",
        "/api/auth/operator/capability",
        cookie=operator["cookie"],
    )
    assert preserved_status == 200
    assert preserved_capability == {"operator": True}

    return {
        "operator_researcher_id": operator["researcher_id"],
        "revoked_session_count": revoked["revoked_session_count"],
        "request_ids": _request_ids(capability_request_id, directory_request_id, revoke_request_id),
    }


def _qualify_operator_transfer(gateway_origin: str) -> dict[str, object]:
    sessions = _operator_sessions()
    former = sessions["initial_operator"]
    successor = sessions["successor_operator"]
    former_status, former_session, former_request_id = _gateway_json(
        gateway_origin,
        "GET",
        "/api/auth/get-session",
        cookie=former["cookie"],
    )
    assert former_status == 200
    assert former_session is None
    former_capability_status, former_capability, _ = _gateway_json(
        gateway_origin,
        "GET",
        "/api/auth/operator/capability",
        cookie=former["cookie"],
    )
    assert former_capability_status in {401, 404}
    assert former_capability is None
    successor_status, successor_capability, successor_request_id = _gateway_json(
        gateway_origin,
        "GET",
        "/api/auth/operator/capability",
        cookie=successor["cookie"],
    )
    assert successor_status == 200
    assert successor_capability == {"operator": True}
    page_status, page_body, page_request_id = _gateway_bytes(
        gateway_origin,
        "GET",
        "/operator/researchers",
        cookie=successor["cookie"],
    )
    assert page_status == 200
    assert b'<div id="root"></div>' in page_body
    ordinary_status, ordinary_data, ordinary_request_id = _gateway_json(
        gateway_origin,
        "GET",
        "/api/data",
        cookie=_auth_session()["cookie"],
    )
    assert ordinary_status == 200
    assert isinstance(ordinary_data, dict)
    denied_status, denied_body, _ = _gateway_json(
        gateway_origin,
        "GET",
        "/api/auth/operator/capability",
        cookie=_auth_session()["cookie"],
    )
    assert denied_status == 404
    assert denied_body is None
    return {
        "former_operator_session_revoked": True,
        "request_ids": _request_ids(
            former_request_id,
            successor_request_id,
            page_request_id,
            ordinary_request_id,
        ),
        "successor_researcher_id": successor["researcher_id"],
        "successor_operator_access": True,
    }


def _before_restart(api_origin: str, settings: CoreSettings) -> dict[str, object]:
    overview = _request_json(api_origin, "GET", "/api/data")
    _assert_expected_overview(overview)
    _request_with_secret_canary(api_origin)
    expected_identifiers = {
        "open",
        "high",
        "low",
        "close",
        "volume",
        "amount",
        "revenue",
        "net_profit",
        "operating_cash_flow",
        "assets",
        "liabilities",
        "equity",
    }
    aliases = {
        "open_adj",
        "high_adj",
        "low_adj",
        "close_adj",
        "volume_shares",
        "turnover_amount_cny",
    }
    operators = {"rank", "lag", "ts_mean"}
    query = urlencode(
        {"ids": sorted(expected_identifiers | aliases | operators), "limit": 50}, doseq=True
    )
    catalog = _request_json(api_origin, "GET", f"/api/catalog/entries?{query}")
    fields = {
        item["id"]
        for item in catalog["items"]
        if item["kind"] == "field" and item["detail"]["coverage"] is not None
    }
    assert expected_identifiers <= fields
    assert aliases.isdisjoint(item["id"] for item in catalog["items"])
    assert operators == {item["id"] for item in catalog["items"] if item["kind"] == "operator"}
    _assert_market_command_installed()
    folders = _request_json(api_origin, "GET", "/api/research-folders")
    assert [folder["folder_id"] for folder in folders["items"]] == ["folder_default"]

    plan = {
        "language_version": 1,
        "catalog_ref": catalog["catalog_ref"],
        "task": {
            "kind": "factor_evaluation",
            "signal": {
                "expression": "rank(close)",
                "universe_ref": "top300",
                "decision_at": "after_close",
                "direction": "higher_is_better",
                "neutralization": "none",
                "missing": "exclude_and_count",
            },
            "label": {
                "price": "adjusted_open",
                "entry_offset_sessions": 1,
                "holding_sessions": [5],
            },
            "metrics": ["mean_daily_rank_ic"],
        },
    }
    batch = _request_json(
        api_origin,
        "POST",
        "/api/research-batches",
        {
            "request_id": "image-restart-batch",
            "batch_kind": "factor_evaluation",
            "scope": {
                "period": {"decision_from": "2026-07-20", "decision_to": "2026-07-24"},
                "universe_ref": "top300",
            },
            "items": [{"item_key": "ranked-close", "plan": plan, "evidence_level": "standard"}],
        },
    )
    assert batch["state"] == "queued"
    batch_path = f"/api/research-batches/{batch['batch_id']}"
    detail = _wait_for_success(api_origin, batch_path)
    experiment_id = batch["items"][0]["experiment_id"]
    assert detail["items"][0]["experiment_id"] == experiment_id
    experiment = _request_json(api_origin, "GET", f"/api/experiments/{experiment_id}")
    assert experiment["state"] == "succeeded" and experiment["kind"] == "factor_evaluation"
    ref = experiment["result_ref"]
    assert ref and ref == detail["items"][0]["result_ref"]
    report = _request_json(api_origin, "GET", f"/api/results/{ref}")
    assert report["owner"] == {"kind": "experiment", "experiment_id": experiment_id}
    assert report["data_ref"] == catalog["data_ref"]
    table = _request_json(api_origin, "GET", f"/api/results/{ref}/tables/factor_daily_stats")
    assert table["rows"]
    _verify_packaged_diagnostics(_auth_session()["researcher_id"], experiment_id)
    return {
        "batch_id": batch["batch_id"],
        "experiment_id": experiment_id,
        "result_ref": ref,
        "report_hash": hashlib.sha256(canonical_json_bytes(report)).hexdigest(),
        "rows_hash": hashlib.sha256(canonical_json_bytes(table["rows"])).hexdigest(),
        "overview": overview,
        "canonical_identity": _canonical_identity(settings),
        "mounted_data_sha256": _directory_sha256(settings.data_mount),
    }


def _wait_for_success(api_origin: str, path: str) -> dict:
    deadline = time.monotonic() + 60
    interval = Event()
    last = None
    while time.monotonic() < deadline:
        current = _request_json_for_polling(api_origin, path)
        if current is not None:
            last = current
            if last["state"] == "succeeded":
                return last
            assert last["state"] in {"queued", "running"}, last
        interval.wait(0.1)
    raise AssertionError({"timeout": path, "last": last})


def _verify_persisted_state(api_origin: str, settings: CoreSettings, before: dict) -> dict:
    overview = _request_json(api_origin, "GET", "/api/data")
    assert overview == before["overview"]
    assert _canonical_identity(settings) == before["canonical_identity"]
    assert _directory_sha256(settings.data_mount) == before["mounted_data_sha256"]
    batch = _request_json(api_origin, "GET", f"/api/research-batches/{before['batch_id']}")
    experiment = _request_json(api_origin, "GET", f"/api/experiments/{before['experiment_id']}")
    assert batch["state"] == experiment["state"] == "succeeded"
    assert batch["items"][0]["result_ref"] == experiment["result_ref"] == before["result_ref"]
    path = f"/api/results/{before['result_ref']}"
    report = _request_json(api_origin, "GET", path)
    table = _request_json(api_origin, "GET", path + "/tables/factor_daily_stats")
    assert hashlib.sha256(canonical_json_bytes(report)).hexdigest() == before["report_hash"]
    assert hashlib.sha256(canonical_json_bytes(table["rows"])).hexdigest() == before["rows_hash"]
    counts = _product_state_counts(settings)
    assert all(
        counts[key] > 0
        for key in (
            "research_runs",
            "research_batches",
            "research_batch_attempts",
            "publication_manifests",
            "rustfs_product_objects",
        )
    ), counts
    return {"result_ref": experiment["result_ref"], "product_state_before_reset": counts}


def _after_product_state_reset(api_origin: str, settings: CoreSettings, before: dict) -> dict:
    overview = _request_json(api_origin, "GET", "/api/data")
    expected = dict(before["overview"])
    for field in (
        "last_market_refresh_at",
        "last_financial_refresh_at",
        "last_industry_refresh_at",
        "industry_refresh_status",
        "industry_refresh_failure_code",
    ):
        expected[field] = None
    assert overview == expected, {
        k: (v, overview[k]) for k, v in expected.items() if v != overview[k]
    }
    assert _directory_sha256(settings.data_mount) == before["mounted_data_sha256"]
    assert _canonical_identity(settings) == before["canonical_identity"]
    for path in (
        f"/api/experiments/{before['experiment_id']}",
        f"/api/research-batches/{before['batch_id']}",
        f"/api/results/{before['result_ref']}",
    ):
        assert _request_status(api_origin, "GET", path) == 404
    for path in ("/api/experiments", "/api/research-batches", "/api/forward-tests"):
        assert _request_json(api_origin, "GET", path)["items"] == []
    counts = _product_state_counts(settings)
    assert all(value == 0 for value in counts.values()), counts
    return {"canonical_data_preserved_by_reset": True, "product_state_after_reset": counts}


def _verify_health(api_origin: str) -> dict[str, object]:
    status, payload, elapsed = _wait_for_readiness(api_origin, unavailable=None)
    assert status == 200
    assert payload == {"status": "ready", "dependencies": READY_DEPENDENCIES}
    liveness_status, liveness, liveness_elapsed = _request_health(
        api_origin,
        "/health/live",
    )
    assert liveness_status == 200
    assert liveness == {"status": "ok"}
    assert elapsed < 3
    assert liveness_elapsed < 3
    overview = _wait_for_data_overview(api_origin)
    assert overview["data_through_session"] == EXPECTED_OVERVIEW["data_through_session"]
    return {"api_data": "ready", "liveness": "ok", "readiness": "ready"}


def _wait_for_data_overview(api_origin: str) -> dict[str, object]:
    deadline = time.monotonic() + 20
    interval = Event()
    last_error: AssertionError | None = None
    while time.monotonic() < deadline:
        try:
            return _request_json(api_origin, "GET", "/api/data")
        except AssertionError as error:
            last_error = error
            interval.wait(0.05)
    raise AssertionError({"api_data_recovery_timeout": repr(last_error)})


def _verify_readiness_outage(
    api_origin: str,
    unavailable: str,
) -> dict[str, object]:
    assert unavailable in READY_DEPENDENCIES
    status, payload, elapsed = _wait_for_readiness(api_origin, unavailable=unavailable)
    expected_dependencies = json.loads(json.dumps(READY_DEPENDENCIES))
    _apply_expected_readiness_outage(expected_dependencies, unavailable)
    assert status == 503
    assert payload == {"status": "unavailable", "dependencies": expected_dependencies}
    liveness_status, liveness, liveness_elapsed = _request_health(
        api_origin,
        "/health/live",
    )
    assert liveness_status == 200
    assert liveness == {"status": "ok"}
    assert elapsed < 3
    assert liveness_elapsed < 3
    return {"liveness": "ok", "unavailable_dependency": unavailable}


def _wait_for_readiness(
    api_origin: str,
    *,
    unavailable: str | None,
) -> tuple[int, dict[str, object], float]:
    timeout_seconds = 60 if unavailable is not None else 20
    deadline = time.monotonic() + timeout_seconds
    interval = Event()
    last: tuple[int, dict[str, object], float] | None = None
    expected_status = 200 if unavailable is None else 503
    expected_dependencies = json.loads(json.dumps(READY_DEPENDENCIES))
    if unavailable is not None:
        _apply_expected_readiness_outage(expected_dependencies, unavailable)
    expected_payload = {
        "status": "ready" if unavailable is None else "unavailable",
        "dependencies": expected_dependencies,
    }
    while time.monotonic() < deadline:
        try:
            last = _request_health(api_origin, "/health/ready")
        except urllib.error.URLError:
            interval.wait(0.05)
            continue
        if last[0] == expected_status and last[1] == expected_payload:
            return last
        interval.wait(0.05)
    raise AssertionError({"readiness_timeout": unavailable, "last": last})


def _apply_expected_readiness_outage(
    dependencies: dict[str, dict[str, str]],
    unavailable: str,
) -> None:
    affected = {unavailable}
    if unavailable == "postgresql":
        affected.add("auth")
    for dependency in affected:
        dependencies[dependency] = {
            "status": "unavailable",
            "code": UNAVAILABLE_DEPENDENCY_CODES[dependency],
        }


def _request_health(
    api_origin: str,
    path: str,
) -> tuple[int, dict[str, object], float]:
    started = time.monotonic()
    try:
        with urllib.request.urlopen(f"{api_origin}{path}", timeout=4) as response:
            status = response.status
            payload = json.loads(response.read())
    except urllib.error.HTTPError as error:
        status = error.code
        payload = json.loads(error.read())
    elapsed = time.monotonic() - started
    assert isinstance(payload, dict)
    return status, payload, elapsed


def _verify_packaged_diagnostics(researcher_id: str, experiment_id: str) -> None:
    completed = subprocess.run(
        ["thesistrace-core-diagnose", "research-run", researcher_id, experiment_id],
        capture_output=True, text=True, timeout=15, check=True,
    )
    assert json.loads(completed.stdout)["run"]["id"] == experiment_id
    assert not completed.stderr


def _request_with_secret_canary(api_origin: str) -> None:
    session_cookie = str(_auth_session()["cookie"])
    request = urllib.request.Request(
        f"{api_origin}/api/data?token=observability-request-canary",
        headers={
            "Authorization": "Bearer observability-request-canary",
            "Cookie": (
                f"observability=observability-request-canary; {session_cookie}"
            ),
        },
        method="GET",
    )
    try:
        with urllib.request.urlopen(request, timeout=5):
            raise AssertionError("API accepted an invalid bearer credential")
    except urllib.error.HTTPError as error:
        with error:
            assert error.code == 401
            assert json.load(error) == {"detail": "Authentication required"}


def _verify_observability_evidence(evidence_dir: Path, batch_id: str) -> dict[str, object]:
    api = _container_events(evidence_dir / "api-events.jsonl")
    auth = _container_events(evidence_dir / "auth-events.jsonl")
    caddy = _container_events(evidence_dir / "caddy-events.jsonl")
    workers = _container_events(evidence_dir / "worker-events.jsonl")
    completions = [event for event in api if event.get("event") == "http_request_completed"]
    assert completions
    assert any(
        event.get("component") == "core_api"
        and event.get("method") == "GET"
        and event.get("route") == "/api/data"
        and event.get("status_code") == 200
        and isinstance(event.get("http_request_id"), str)
        for event in completions
    )
    batch_events = {
        event["event"]
        for event in workers
        if event.get("worker_role") == "batch-research" and event.get("batch_id") == batch_id
    }
    assert {"worker_claim", "research_batch_execution_batch_succeeded"} <= batch_events, (
        batch_events
    )
    auth_completions = [
        event
        for event in auth
        if event.get("component") == "auth_http" and event.get("event") == "http_request_completed"
    ]
    assert auth_completions
    assert any(
        event.get("method") == "POST"
        and event.get("route") == "/api/auth/sign-in/email-otp"
        and event.get("status_code") in {400, 401}
        for event in auth_completions
    )
    assert all(
        set(event)
        == {
            "component",
            "duration_ms",
            "event",
            "http_request_id",
            "level",
            "method",
            "route",
            "status_code",
            "timestamp",
        }
        for event in auth_completions
    )
    caddy_access = [
        event for event in caddy if "http.log.access" in str(event.get("logger", ""))
    ]
    assert caddy_access
    assert any(event.get("path") == "/api/auth/*" for event in caddy_access)
    assert all(
        set(event)
        <= {
            "duration",
            "level",
            "logger",
            "method",
            "msg",
            "path",
            "request_id",
            "status",
            "ts",
        }
        for event in caddy_access
    )
    canaries = {
        "mcp-image-action-token-canary",
        "mcp-image-read-token-canary",
        "observability-access-canary",
        "observability-outage-canary",
        "observability-secret-canary",
        "observability-request-canary",
    }
    for path in evidence_dir.rglob("*"):
        if not path.is_file():
            continue
        content = path.read_text(errors="replace")
        for canary in canaries:
            assert canary not in content, {"secret_canary_detected_in": path.name}
    return {
        "api_completion_event_verified": True,
        "auth_completion_event_verified": True,
        "caddy_access_event_verified": True,
        "secret_canaries_absent": True,
    }


def _container_events(path: Path) -> list[dict[str, object]]:
    events: list[dict[str, object]] = []
    for line in path.read_text().splitlines():
        payload = line.partition("|")[2].strip()
        if not payload.startswith("{"):
            continue
        value = json.loads(payload)
        if isinstance(value, dict):
            events.append(value)
    return events


def _assert_market_command_installed() -> None:
    result = subprocess.run(
        ["thesistrace-market", "--help"], check=True, capture_output=True, text=True, timeout=10,
    )
    assert "update" in result.stdout and "adopt" in result.stdout


def _assert_expected_overview(overview: dict[str, object]) -> None:
    actual = {key: overview[key] for key in EXPECTED_OVERVIEW}
    assert actual == EXPECTED_OVERVIEW, actual
    families = {family["family_id"]: family for family in overview["field_families"]}
    statements = families["equity.financial_pit"]
    indicators = families["equity.financial_indicator"]
    assert statements["readiness"] == "partial", statements
    assert statements["coverage_start"] == "2010-01-01", statements
    assert len(statements["available_field_ids"]) == 41, statements
    assert indicators["readiness"] == "ready", indicators
    assert indicators["coverage_start"] == "2009-12-07", indicators
    assert len(indicators["available_field_ids"]) == 163, indicators
    snapshot_sha256 = overview.get("benchmark_snapshot_sha256")
    assert isinstance(snapshot_sha256, str)
    assert len(snapshot_sha256) == 64
    assert all(character in "0123456789abcdef" for character in snapshot_sha256)
    benchmark_published_at = overview.get("benchmark_last_published_at")
    assert isinstance(benchmark_published_at, str)
    assert benchmark_published_at.endswith(("+00:00", "Z"))


def _canonical_identity(settings: CoreSettings) -> dict[str, object]:
    heads = MountedDatasetHeadStore(settings.data_mount)
    pointer = heads.current_pointer()
    assert pointer is not None
    descriptor = heads.resolve_descriptor(pointer)
    assert descriptor.manifest_sha256 == pointer.generation_manifest_sha256
    return {
        "data_identity": pointer.data_identity,
        "data_through_session": pointer.data_through_session,
        "dataset_coverage": pointer.dataset_coverage,
        "generation_manifest_sha256": pointer.generation_manifest_sha256,
        "prepared_at": pointer.prepared_at,
    }


def _product_state_counts(settings: CoreSettings) -> dict[str, int]:
    database = PostgresDatabase(settings.database_url)
    s3 = boto3.client(
        "s3",
        endpoint_url=settings.s3_endpoint_url,
        aws_access_key_id=settings.s3_access_key_id,
        aws_secret_access_key=settings.s3_secret_access_key,
        region_name=settings.s3_region,
    )
    try:
        database.open()
        return product_state_counts(database, s3, bucket=settings.s3_bucket)
    finally:
        s3.close()
        database.close()


def _request_json(
    api_origin: str,
    method: str,
    path: str,
    body: dict[str, object] | None = None,
) -> dict[str, object]:
    status, value, response_body = _request_json_response(
        api_origin,
        method,
        path,
        body,
    )
    if status >= 300:
        raise AssertionError(
            {"status": status, "method": method, "path": path, "body": response_body}
        )
    return value


def _gateway_json(
    gateway_origin: str,
    method: str,
    path: str,
    *,
    cookie: str,
    body: dict[str, object] | None = None,
) -> tuple[int, object | None, str | None]:
    status, content, request_id = _gateway_bytes(
        gateway_origin,
        method,
        path,
        cookie=cookie,
        body=body,
    )
    if not content:
        return status, None, request_id
    value = json.loads(content)
    return status, value, request_id


def _gateway_bytes(
    gateway_origin: str,
    method: str,
    path: str,
    *,
    cookie: str,
    body: dict[str, object] | None = None,
) -> tuple[int, bytes, str | None]:
    public_origin = urlsplit(_required_environment("THESISTRACE_PUBLIC_ORIGIN"))
    if not public_origin.netloc:
        raise RuntimeError("THESISTRACE_PUBLIC_ORIGIN has no host")
    payload = None if body is None else json.dumps(body).encode()
    headers = {
        "Cookie": cookie,
        "Host": public_origin.netloc,
    }
    if method in {"POST", "PATCH", "DELETE"}:
        headers["Origin"] = _required_environment("THESISTRACE_PUBLIC_ORIGIN")
    if payload is not None:
        headers["Content-Type"] = "application/json"
    request = urllib.request.Request(
        f"{gateway_origin}{path}",
        data=payload,
        headers=headers,
        method=method,
    )
    try:
        with urllib.request.urlopen(
            request, timeout=HTTP_REQUEST_TIMEOUT_SECONDS
        ) as response:
            return (
                response.status,
                response.read(),
                response.headers.get("X-Request-ID"),
            )
    except urllib.error.HTTPError as error:
        return error.code, error.read(), error.headers.get("X-Request-ID")


def _operator_proof(
    gateway_origin: str,
    cookie: str,
    request_body: dict[str, object],
) -> str:
    mailbox_url = "http://resend-fake:8300/__test/emails"
    with urllib.request.urlopen(
        mailbox_url, timeout=HTTP_REQUEST_TIMEOUT_SECONDS
    ) as response:
        before = len(json.load(response)["emails"])
    code_status, _, _ = _gateway_json(
        gateway_origin,
        "POST",
        "/api/auth/operator/proofs/send-code",
        cookie=cookie,
        body={},
    )
    assert code_status == 200
    with urllib.request.urlopen(
        mailbox_url, timeout=HTTP_REQUEST_TIMEOUT_SECONDS
    ) as response:
        messages = json.load(response)["emails"]
    assert len(messages) == before + 1
    match = re.search(r"\b([0-9]{6})\b", messages[-1]["text"])
    assert match is not None
    body = {**request_body, "otp": match.group(1)}
    status, value, _ = _gateway_json(
        gateway_origin,
        "POST",
        "/api/auth/operator/proofs",
        cookie=cookie,
        body=body,
    )
    assert status == 200, {
        "status": status,
        "code": value.get("code") if isinstance(value, dict) else None,
    }
    assert isinstance(value, dict)
    proof = value.get("proof")
    assert isinstance(proof, str) and proof
    return proof


@lru_cache(maxsize=1)
def _operator_sessions() -> dict[str, dict[str, str]]:
    path = Path(_required_environment("THESISTRACE_TEST_OPERATOR_SESSION_FILE"))
    value = json.loads(path.read_text())
    expected_roles = {
        "initial_operator",
        "revocation_target",
        "successor_operator",
    }
    if not isinstance(value, dict) or set(value) != expected_roles:
        raise RuntimeError("Production Image Operator Sessions are invalid")
    sessions: dict[str, dict[str, str]] = {}
    for role, item in value.items():
        if (
            not isinstance(role, str)
            or not isinstance(item, dict)
            or set(item) != {"cookie", "researcher_id"}
            or not all(isinstance(field, str) and field for field in item.values())
        ):
            raise RuntimeError("Production Image Operator Session is invalid")
        sessions[role] = item
    return sessions


def _request_ids(*values: str | None) -> list[str]:
    request_ids = [value for value in values if isinstance(value, str) and value]
    assert request_ids
    assert all(len(value) <= 128 for value in request_ids)
    return request_ids


def _request_json_for_polling(
    api_origin: str,
    path: str,
) -> dict[str, object] | None:
    status, value, response_body = _request_json_response(api_origin, "GET", path)
    if status == 503 and value == {"detail": "Authentication unavailable"}:
        return None
    if status >= 300:
        raise AssertionError(
            {"status": status, "method": "GET", "path": path, "body": response_body}
        )
    return value


def _request_json_response(
    api_origin: str,
    method: str,
    path: str,
    body: dict[str, object] | None = None,
) -> tuple[int, dict[str, object], str]:
    payload = None if body is None else json.dumps(body).encode()
    headers = _authenticated_headers(method, has_body=payload is not None)
    request = urllib.request.Request(
        f"{api_origin}{path}",
        data=payload,
        headers=headers,
        method=method,
    )
    try:
        with urllib.request.urlopen(
            request,
            timeout=HTTP_REQUEST_TIMEOUT_SECONDS,
        ) as response:
            status = response.status
            response_body = response.read().decode()
    except urllib.error.HTTPError as error:
        status = error.code
        response_body = error.read().decode()
    try:
        value = json.loads(response_body)
    except json.JSONDecodeError as error:
        if status < 300:
            raise AssertionError(
                {
                    "status": status,
                    "method": method,
                    "path": path,
                    "body": response_body,
                }
            ) from error
        value = {}
    assert isinstance(value, dict)
    return status, value, response_body


def _request_status(
    api_origin: str,
    method: str,
    path: str,
    body: dict[str, object] | None = None,
) -> int:
    payload = None if body is None else json.dumps(body).encode()
    request = urllib.request.Request(
        f"{api_origin}{path}",
        data=payload,
        headers=_authenticated_headers(method, has_body=payload is not None),
        method=method,
    )
    try:
        with urllib.request.urlopen(request, timeout=5) as response:
            return response.status
    except urllib.error.HTTPError as error:
        error.read()
        return error.code


def _ensure_researcher_bootstrap(api_origin: str) -> None:
    response = _request_json(api_origin, "POST", "/api/researcher/bootstrap")
    assert response == {
        "researcher_id": _auth_session()["researcher_id"],
        "system_folders": {
            "default": "folder_default",
            "batch_research": "folder_batch_research",
        },
    }


def _authenticated_headers(method: str, *, has_body: bool) -> dict[str, str]:
    headers = {"Cookie": str(_auth_session()["cookie"])}
    if method in {"POST", "PATCH", "DELETE"}:
        headers["Origin"] = _required_environment("THESISTRACE_PUBLIC_ORIGIN")
    if has_body:
        headers["Content-Type"] = "application/json"
    return headers


@lru_cache(maxsize=1)
def _auth_session() -> dict[str, str]:
    path = Path(_required_environment("THESISTRACE_TEST_AUTH_SESSION_FILE"))
    value = json.loads(path.read_text())
    if (
        not isinstance(value, dict)
        or set(value) != {"cookie", "researcher_id"}
        or not all(isinstance(item, str) and item for item in value.values())
    ):
        raise RuntimeError("Production Image Smoke Auth Session is invalid")
    return value


def _assert_web_image(web_origin: str) -> None:
    public_origin = urlsplit(_required_environment("THESISTRACE_PUBLIC_ORIGIN"))
    if not public_origin.netloc:
        raise RuntimeError("THESISTRACE_PUBLIC_ORIGIN has no host")
    request = urllib.request.Request(
        f"{web_origin}/data",
        headers={"Host": public_origin.netloc},
    )
    with urllib.request.urlopen(request, timeout=5) as response:
        assert response.status == 200
        assert response.headers.get("Cache-Control") == "no-cache"
        body = response.read().decode()
    assert '<div id="root"></div>' in body


def _directory_sha256(root: Path) -> str:
    digest = hashlib.sha256()
    for path in sorted(candidate for candidate in root.rglob("*") if candidate.is_file()):
        relative_path = path.relative_to(root)
        digest.update(relative_path.as_posix().encode())
        digest.update(b"\0")
        digest.update(path.read_bytes())
        digest.update(b"\0")
    return digest.hexdigest()


def _required_environment(name: str) -> str:
    value = os.environ.get(name)
    if not value:
        raise RuntimeError(f"{name} is required")
    return value


if __name__ == "__main__":
    main()
