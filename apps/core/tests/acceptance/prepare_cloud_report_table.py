"""Stage current or migrated score tables for Gateway range-read acceptance."""

import hashlib
import json
import sys
from datetime import date, timedelta
from pathlib import Path

from thesistrace.migrations.cloud_report_evidence import certify
from thesistrace.research_run.cloud_table import stage_table
from thesistrace.research_run.reporting import report_tables


def prepare(directory: Path, retained: bool) -> None:
    def write(key, body):
        path = directory / key
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(body)
        return {"bytes": len(body), "etag": hashlib.md5(body, usedforsecurity=False).hexdigest()}

    def read(key):
        body = (directory / key).read_bytes()
        return body, hashlib.md5(body, usedforsecurity=False).hexdigest()

    start = date(2025, 1, 2)
    days = [start + timedelta(days=offset) for offset in range(220)]
    dates = [day.isoformat() for day in days if day.weekday() < 5]
    rows = (
        {
            "session": session,
            "asset": f"A{i:03}",
            "horizon_sessions": 5,
            "score": i,
            "forward_return": None,
            "label_status": "unavailable",
            "reason": None,
        }
        for session in dates
        for i in range(240)
    )
    table = report_tables()["factor_samples"]
    key = "factor_samples.json"
    if retained:
        old = {
            "research_note": "有中文字符",
            "table": table["name"],
            "result_ref": "R1",
            "rows": [{"values": row} for row in rows],
            "next_cursor": None,
        }
        write(key, json.dumps(old, ensure_ascii=False).encode())
        table = {**table, "availability": "available", "evidence_ref": "scores"}
        packet = {
            "manifest": {
                "owner": {"kind": "experiment", "experiment_id": "E1"},
                "result_ref": "R1",
                "tables": [table],
            },
            "table_files": {table["name"]: key},
        }
        write("report.json", json.dumps(packet).encode())
        record = {
            "result_ref": "R1",
            "owner_kind": "experiment",
            "owner_id": "E1",
            "manifest_key": "report.json",
            "published_at": "2020-01-01T00:00:00Z",
        }
        try:
            certify(record, None, read, write)
        except ValueError as error:
            assert "successful publication time" in str(error)
        else:
            raise AssertionError("An upload timestamp cannot establish completion")
        statement = certify(record, "2020-01-02T00:00:00Z", read, write)
        assert certify(record, "2020-01-02T00:00:00Z", read, write) == statement
        (directory / "register.sql").write_text(statement)
        converted = next((directory / "migrations/0009/reports").glob("*.json"))
        metadata = json.loads(converted.read_bytes())["files"][table["name"]]
    else:
        metadata = stage_table(key, "R1", table, rows, {}, lambda k, f: write(k, f.read()))
    (directory / "receipt.json").write_text(json.dumps({"file": metadata, "last": dates[-1]}))


if __name__ == "__main__":
    prepare(Path(sys.argv[1]), "retained" in sys.argv[2:])
