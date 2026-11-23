"""Stage a many-session score table with the production range writer for Gateway acceptance."""

import hashlib
import json
import sys
from datetime import date, timedelta
from pathlib import Path

from thesistrace.research_run.cloud_table import stage_table
from thesistrace.research_run.reporting import report_tables


def prepare(directory: Path) -> None:
    def write(key, stream):
        content = stream.read()
        (directory / key).write_bytes(content)
        return {
            "bytes": len(content),
            "etag": hashlib.md5(content, usedforsecurity=False).hexdigest(),
        }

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
    metadata = stage_table("factor_samples.json", "R1", table, rows, {}, write)
    (directory / "receipt.json").write_text(json.dumps({"file": metadata, "last": dates[-1]}))


if __name__ == "__main__":
    prepare(Path(sys.argv[1]))
