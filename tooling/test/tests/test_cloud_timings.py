import importlib.util
from pathlib import Path

import pytest

spec = importlib.util.spec_from_file_location(
    "cloud_timings", Path(__file__).resolve().parents[1] / "verify_cloud_timings.py"
)
timings = importlib.util.module_from_spec(spec)
spec.loader.exec_module(timings)


def receipt(node, task, phase, start, end):
    request = {
        "event": "request",
        "phase": phase,
        "node_fingerprint": node,
        "start_utc": f"2026-01-01T00:00:{start:02d}+00:00",
        "end_utc": f"2026-01-01T00:00:{end:02d}+00:00",
    }
    if task is None:
        return {**request, "http": 204}
    lease = "lease-" + task
    payload = {"result_ref": "result_" + lease} if phase == "publish" else {
        "lease_expires": 1767225660,
    }
    return {
        **request, **payload, "http": 200, "task": task, "lease": lease,
        "kind": "strategy_backtest",
    }


def test_race_requires_simultaneous_work_by_two_nodes_for_one_expected_task():
    won = {**receipt("node-a", "E1", "claim", 1, 3), "lease_expires": 1767225607}
    idle = receipt("node-b", None, "claim", 2, 4)
    renew = receipt("node-a", "E1", "renew", 3, 5)
    publish = receipt("node-a", "E1", "publish", 8, 9)
    winner = [won, renew, publish]
    expected = {
        "race_verified": "E1", "winning_lease": "lease-E1", "result_ref": "result_lease-E1"
    }
    assert timings.verify_race("E1", [winner, [idle]]) == expected
    assert timings.verify_race("E1", [[idle], winner]) == expected
    final_heartbeat = {**receipt("node-a", "E1", "renew", 7, 10), "http": 409}
    del final_heartbeat["lease_expires"]
    assert timings.verify_race("E1", [[*winner, final_heartbeat], [idle]]) == expected
    with pytest.raises(ValueError, match="did not overlap"):
        timings.verify_race("E1", [winner, [{**idle, "start_utc": won["end_utc"]}]])
    with pytest.raises(ValueError, match="different nodes"):
        timings.verify_race("E1", [winner, [{**idle, "node_fingerprint": "node-a"}]])


def test_race_rejects_incomplete_or_conflicting_publication_receipts():
    won = receipt("node-a", "E1", "claim", 1, 3)
    idle = receipt("node-b", None, "claim", 2, 4)
    renew = receipt("node-a", "E1", "renew", 3, 5)
    publish = receipt("node-a", "E1", "publish", 8, 9)
    with pytest.raises(ValueError, match="one publication"):
        timings.verify_race("E1", [[won], [idle]])
    with pytest.raises(ValueError, match="acknowledged renewal"):
        timings.verify_race("E1", [[won, publish], [idle]])
    with pytest.raises(ValueError, match="idle node"):
        competing = receipt("node-b", "E1", "publish", 8, 9)
        timings.verify_race("E1", [[won, renew, publish], [idle, competing]])
    with pytest.raises(ValueError, match="lease ownership changed"):
        timings.verify_race("E1", [[won, renew, {**publish, "lease": "different-lease"}], [idle]])
    with pytest.raises(ValueError, match="lease coverage"):
        timings.verify_race("E1", [[won, {**renew, "lease_expires": 1767225608}, publish], [idle]])
    with pytest.raises(ValueError, match="follow the successful claim"):
        premature = {**renew, "start_utc": won["start_utc"]}
        timings.verify_race("E1", [[won, premature, publish], [idle]])
    with pytest.raises(ValueError, match="expiry"):
        timings.verify_race("E1", [[won, {**renew, "lease_expires": None}, publish], [idle]])
    for http in (200, 409):
        with pytest.raises(ValueError, match="renewal was sent after publication"):
            late = {**receipt("node-a", "E1", "renew", 10, 12), "http": http}
            timings.verify_race("E1", [[won, renew, publish, late], [idle]])
    with pytest.raises(ValueError, match="lease request did not succeed"):
        failed = {**receipt("node-a", "E1", "renew", 6, 7), "http": 409}
        timings.verify_race("E1", [[won, renew, failed, publish], [idle]])
    with pytest.raises(ValueError, match="Unexpected request"):
        timings.verify_race("E1", [[won, renew, publish, {**publish, "phase": "fail"}], [idle]])
    with pytest.raises(ValueError, match="report for the claimed lease"):
        timings.verify_race("E1", [[won, renew, {**publish, "result_ref": "wrong-result"}], [idle]])


def test_running_status_alone_or_wrong_lease_cannot_qualify_browser_latency():
    nodes = [
        [
            receipt(n, e, "claim", 0, 1),
            receipt(n, e, "renew", 1, 2),
            receipt(n, e, "publish", 12, 13),
        ]
        for n, e in [("a", "E1"), ("b", "E2")]
    ]
    browser = browser_receipts()
    assert timings.verify_load(browser, nodes)["load_verified"] is True
    with pytest.raises(ValueError, match="did not span"):
        timings.verify_load(
            [*browser[:-1], {**browser[-1], "end_utc": "2026-01-01T00:00:15Z"}], nodes
        )
    nodes[1][1]["lease"] = "replacement"
    with pytest.raises(ValueError, match="ownership changed"):
        timings.verify_load(browser, nodes)


def browser_receipts():
    samples = [
        {"request_id": "req-1", "experiment": "E3", "submit_ms": 110, "report_ms": 35},
        {"request_id": "req-2", "experiment": "E4", "submit_ms": 30, "report_ms": 80},
        {"request_id": "req-3", "experiment": "E5", "submit_ms": 25, "report_ms": 40},
    ]
    rows = []
    for sample in samples:
        rows.extend(
            [
                {"event": "submitting", "request_id": sample["request_id"]},
                {
                    "event": "accepted",
                    "request_id": sample["request_id"],
                    "experiment_id": sample["experiment"],
                },
            ]
        )
    rows.append(
        {
            "event": "browser_samples",
            "start_utc": "2026-01-01T00:00:04Z",
            "end_utc": "2026-01-01T00:00:12Z",
            "background_backtests": ["E1", "E2"],
            "sample_count": 3,
            "submit_p95_ms": 110,
            "read_p95_ms": 80,
            "samples": samples,
        }
    )
    return rows


@pytest.mark.parametrize(
    "damage", ["missing_receipt", "wrong_p95", "wrong_count", "reused_experiment"]
)
def test_browser_summary_requires_complete_admissions_and_reproducible_p95(damage):
    browser = browser_receipts()
    nodes = [
        [
            receipt(node, experiment, "claim", 0, 1),
            receipt(node, experiment, "renew", 1, 2),
            receipt(node, experiment, "publish", 12, 13),
        ]
        for node, experiment in [("a", "E1"), ("b", "E2")]
    ]
    if damage == "missing_receipt":
        del browser[3]
    elif damage == "wrong_p95":
        browser[-1]["read_p95_ms"] = 1
    elif damage == "wrong_count":
        browser[-1]["sample_count"] = 30
    else:
        browser[3]["experiment_id"] = "E3"
        browser[-1]["samples"][1]["experiment"] = "E3"
    with pytest.raises(ValueError, match="Browser"):
        timings.verify_load(browser, nodes)
