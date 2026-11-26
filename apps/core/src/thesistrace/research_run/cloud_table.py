"""Write immutable report tables with a byte-range directory for large tables."""

from collections.abc import Callable, Iterable
from tempfile import SpooledTemporaryFile

from thesistrace.publication.serialization import canonical_json_bytes

PART_ROWS = 256
PART_BYTES = 128 * 1024
GROUP_PARTS = 128


def _merge(bounds: dict, name: str, low, high, nulls: bool) -> None:
    entry = bounds.setdefault(name, {"min": None, "max": None, "nulls": False})
    if low is not None and (entry["min"] is None or low < entry["min"]):
        entry["min"] = low
    if high is not None and (entry["max"] is None or high > entry["max"]):
        entry["max"] = high
    entry["nulls"] |= nulls


class TableDirectory:
    """Index the original row ordinals and byte positions in a JSON array."""

    def __init__(self, table, directory):
        self.fields = [
            c["name"] for c in table["columns"] if c["filter_ops"] and c["type"] != "timestamp"
        ]
        self.directory = directory
        self.groups = []
        self.parts = []
        self.block = None
        self.ordinal = 0

    def observe(self, offset, end, values):
        block = self.block
        if block and (block["rows"] >= PART_ROWS or end - block["offset"] > PART_BYTES):
            self._finish_block()
            block = None
        if block is None:
            block = self.block = {"offset": offset, "first": self.ordinal, "rows": 0, "bounds": {}}
        block["length"] = end - block["offset"]
        block["rows"] += 1
        self.ordinal += 1
        for field in self.fields:
            value = values[field]
            _merge(block["bounds"], field, value, value, value is None)

    def _finish_block(self):
        self.parts.append(self.block)
        self.block = None
        if len(self.parts) == GROUP_PARTS:
            self._finish_group()

    def _finish_group(self):
        bounds = {}
        for part in self.parts:
            for field, interval in part["bounds"].items():
                _merge(bounds, field, interval["min"], interval["max"], interval["nulls"])
        chunk = canonical_json_bytes(self.parts)
        self.groups.append(
            {
                "offset": self.directory.tell(),
                "length": len(chunk),
                "bounds": bounds,
                "first": self.parts[0]["first"],
                "rows": sum(p["rows"] for p in self.parts),
            }
        )
        self.directory.write(chunk + b"\n")
        self.parts.clear()

    def publish(self, key, receipt, write):
        if self.block is not None:
            self._finish_block()
        if self.groups or len(self.parts) > 1:
            if self.parts:
                self._finish_group()
            self.directory.write(canonical_json_bytes({
                "table_key": key, "table_etag": receipt["etag"], "table_bytes": receipt["bytes"],
            }))
            self.directory.seek(0)
            index_key = key + ".index.jsonl"
            receipt["row_index"] = {
                "key": index_key,
                **write(index_key, self.directory),
                "groups": self.groups,
            }
        return receipt


def stage_table(
    key: str, ref: str, table: dict, values: Iterable[dict], coverage: dict, write: Callable,
    *, ordered=False,
) -> dict:
    name = table["name"]
    columns = [column["name"] for column in table["columns"]]
    primary = table["primary_key"]
    if not ordered:
        values = sorted(
            values, key=lambda row: tuple((row[k] is not None, row[k]) for k in primary)
        )
    header = {
        "view": "rows",
        "result_ref": ref,
        "table": name,
        "columns": table["columns"],
        "coverage": coverage,
        "next_cursor": None,
    }
    with (
        SpooledTemporaryFile(max_size=2**20) as payload,
        SpooledTemporaryFile(max_size=2**20) as directory,
    ):
        index = TableDirectory(table, directory)
        payload.write(canonical_json_bytes(header)[:-1] + b',"rows":[')
        for ordinal, row in enumerate(values):
            item = {"values": {col: row[col] for col in columns}}
            if name == "portfolio_daily_account" or (
                name == "factor_daily_stats" and "paired" in columns
            ):
                prefix = "factor_samples." if name == "factor_daily_stats" else "execution_events."
                evidence = row.get("source_evidence", prefix + ref)
                if evidence is not None:
                    item["evidence_ref"] = evidence
            if ordinal:
                payload.write(b",")
            start = payload.tell()
            payload.write(canonical_json_bytes(item))
            index.observe(start, payload.tell(), row)
        payload.write(b"]}")
        payload.seek(0)
        return index.publish(key, write(key, payload), write)
