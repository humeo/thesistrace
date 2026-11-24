"""Verify concurrency in saved qualification JSONL receipts. No service access."""

import argparse
import json
from datetime import UTC, datetime
from math import ceil, isfinite
from pathlib import Path


def utc(value):
    stamp = datetime.fromisoformat(value)
    if stamp.utcoffset() is None:
        raise ValueError("A UTC offset is required")
    return stamp


def requests(rows, phase):
    return [r for r in rows if r.get("event") == "request" and r["phase"] == phase]


def one(rows, label):
    if len(rows) != 1:
        raise ValueError("Expected one " + label)
    return rows[0]


def verify_race(task, nodes):
    claims = [one(requests(rows, "claim"), "claim from each node") for rows in nodes]
    if len({r["node_fingerprint"] for r in claims}) != 2 or sorted(r["http"] for r in claims) != [
        200,
        204,
    ]:
        raise ValueError("Expected one winner among two different nodes")
    if max(utc(r["start_utc"]) for r in claims) >= min(utc(r["end_utc"]) for r in claims):
        raise ValueError("The claim requests did not overlap")
    winner = next(r for r in claims if r["http"] == 200)
    if winner.get("task") != task or not winner.get("lease"):
        raise ValueError("The winner did not claim the specified experiment")
    return {"race_verified": task, "winning_lease": winner["lease"]}


def browser_measurements(rows, summary):
    samples = summary["samples"]
    if not 1 <= len(samples) <= 100 or len(samples) != summary["sample_count"]:
        raise ValueError("Browser sample count does not match the captured rows")
    request_ids = [sample["request_id"] for sample in samples]
    experiments = [sample["experiment"] for sample in samples]
    if (
        any(not isinstance(value, str) or not value for value in request_ids + experiments)
        or len(set(request_ids)) != len(samples)
        or len(set(experiments)) != len(samples)
    ):
        raise ValueError("Browser samples must identify distinct requests and experiments")
    expected = []
    for request_id, experiment_id in zip(request_ids, experiments, strict=True):
        expected.extend([("submitting", request_id, None), ("accepted", request_id, experiment_id)])
    recorded = [
        (row["event"], row.get("request_id"), row.get("experiment_id"))
        for row in rows
        if row.get("event") in {"submitting", "accepted"}
    ]
    if recorded != expected:
        raise ValueError("Browser submission and acceptance receipts do not match the samples")
    rank = ceil(len(samples) * 0.95) - 1
    result = {"sample_count": len(samples)}
    for duration, metric in (
        ("submit_ms", "submit_p95_ms"),
        ("report_ms", "read_p95_ms"),
    ):
        times = [sample[duration] for sample in samples]
        if any(
            type(value) not in (int, float) or not isfinite(value) or value < 0 for value in times
        ):
            raise ValueError("Browser samples must contain finite nonnegative durations")
        result[metric] = sorted(times)[rank]
        if result[metric] != summary[metric]:
            raise ValueError("Browser P95 does not match the captured durations")
    return result


def verify_load(browser, nodes):
    sample = one(
        [r for r in browser if r.get("event") == "browser_samples"],
        "completed browser measurement",
    )
    start, end = utc(sample["start_utc"]), utc(sample["end_utc"])
    if start >= end:
        raise ValueError("Empty browser measurement")
    tasks, identities = set(), set()
    for rows in nodes:
        first = one(requests(rows, "claim"), "background claim")
        published = one(requests(rows, "publish"), "background publication")
        if (
            first["kind"] != "strategy_backtest"
            or first["http"] != 200
            or utc(first["end_utc"]) > start
        ):
            raise ValueError(
                "The background strategy had not started before the browser measurement"
            )
        if (
            published["http"] != 200
            or not published.get("result_ref")
            or utc(published["start_utc"]) < end
        ):
            raise ValueError("The background strategy did not span the browser measurement")
        expires = first["lease_expires"]
        for entry in sorted(requests(rows, "renew") + [published], key=lambda r: utc(r["end_utc"])):
            if (
                any(entry.get(key) != first[key] for key in ("node_fingerprint", "task", "lease"))
                or entry["http"] != 200
            ):
                raise ValueError("Background lease ownership changed")
            if utc(entry["end_utc"]) >= datetime.fromtimestamp(expires, UTC):
                raise ValueError("Continuous lease coverage could not be established")
            expires = entry.get("lease_expires", expires)
        tasks.add(first["task"])
        identities.add(first["node_fingerprint"])
    if len(identities) != 2 or len(tasks) != 2 or tasks != set(sample["background_backtests"]):
        raise ValueError("Expected two matching strategy backtests on distinct nodes")
    return {
        "load_verified": True,
        **browser_measurements(browser, sample),
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("race", "load"))
    parser.add_argument("experiment_or_browser_log")
    parser.add_argument("node_logs", nargs=2)
    args = parser.parse_args()

    def read(name):
        return [json.loads(line) for line in Path(name).read_text().splitlines() if line.strip()]

    nodes = [read(name) for name in args.node_logs]
    result = (
        verify_race(args.experiment_or_browser_log, nodes)
        if args.mode == "race"
        else verify_load(read(args.experiment_or_browser_log), nodes)
    )
    print(json.dumps(result))


if __name__ == "__main__":
    main()
