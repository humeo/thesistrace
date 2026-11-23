import importlib.util
from pathlib import Path

import pytest

spec = importlib.util.spec_from_file_location(
    "cloud_timings", Path(__file__).resolve().parents[1] / "verify_cloud_timings.py"
)
timings = importlib.util.module_from_spec(spec)
spec.loader.exec_module(timings)


def receipt(node, task, phase, start, end):
    return {
        "event": "request",
        "phase": phase,
        "node_fingerprint": node,
        "task": task,
        "lease": "lease-" + task,
        "http": 200,
        "kind": "strategy_backtest",
        "start_utc": f"2026-01-01T00:00:{start:02d}+00:00",
        "end_utc": f"2026-01-01T00:00:{end:02d}+00:00",
        "lease_expires": 1767225660,
    }


def test_race_requires_simultaneous_work_by_two_nodes_for_one_expected_task():
    won = receipt("node-a", "E1", "claim", 1, 3)
    idle = {**receipt("node-b", "unused", "claim", 2, 4), "http": 204}
    assert timings.verify_race("E1", [[won], [idle]])["winning_lease"] == "lease-E1"
    with pytest.raises(ValueError, match="did not overlap"):
        timings.verify_race("E1", [[won], [{**idle, "start_utc": won["end_utc"]}]])
    with pytest.raises(ValueError, match="different nodes"):
        timings.verify_race("E1", [[won], [{**idle, "node_fingerprint": "node-a"}]])


def test_running_status_alone_or_wrong_lease_cannot_qualify_browser_latency():
    nodes = [
        [
            receipt(n, e, "claim", 0, 1),
            receipt(n, e, "renew", 1, 2),
            {**receipt(n, e, "publish", 12, 13), "result_ref": "r-" + e},
        ]
        for n, e in [("a", "E1"), ("b", "E2")]
    ]
    browser = [
        {
            "event": "browser_samples",
            "start_utc": "2026-01-01T00:00:04Z",
            "end_utc": "2026-01-01T00:00:12Z",
            "background_backtests": ["E1", "E2"],
            "sample_count": 3,
            "submit_p95_ms": 110,
            "read_p95_ms": 80,
        }
    ]
    assert timings.verify_load(browser, nodes)["load_verified"] is True
    with pytest.raises(ValueError, match="did not span"):
        timings.verify_load([{**browser[0], "end_utc": "2026-01-01T00:00:15Z"}], nodes)
    nodes[1][1]["lease"] = "replacement"
    with pytest.raises(ValueError, match="ownership changed"):
        timings.verify_load(browser, nodes)
