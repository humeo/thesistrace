"""Write a complete sorted table and an optional private byte-range index for large tables."""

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


def stage_table(
    key: str, ref: str, table: dict, values: Iterable[dict], coverage: dict, write: Callable
) -> dict:
    name = table["name"]
    columns = [column["name"] for column in table["columns"]]
    filterable = [
        c["name"] for c in table["columns"] if c["filter_ops"] and c["type"] != "timestamp"
    ]
    primary = table["primary_key"]
    ordered = sorted(values, key=lambda row: tuple((row[k] is not None, row[k]) for k in primary))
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
        SpooledTemporaryFile(max_size=2**20) as index,
    ):
        payload.write(canonical_json_bytes(header)[:-1] + b',"rows":[')
        groups = []
        parts = []
        bounds = {}
        count = 0
        start = payload.tell()

        def finish_part():
            parts.append({"offset": start, "length": payload.tell() - start, "bounds": bounds})

        def finish_group():
            combined = {}
            for part in parts:
                for field, interval in part["bounds"].items():
                    _merge(combined, field, interval["min"], interval["max"], interval["nulls"])
            chunk = canonical_json_bytes(parts)
            groups.append({"offset": index.tell(), "length": len(chunk), "bounds": combined})
            index.write(chunk)
            index.write(b"\n")
            parts.clear()

        for ordinal, row in enumerate(ordered):
            item = {"values": {col: row[col] for col in columns}}
            if name == "factor_daily_stats":
                item["evidence_ref"] = "factor_samples." + ref
            raw = canonical_json_bytes(item)
            if count and (count >= PART_ROWS or payload.tell() - start + len(raw) + 1 > PART_BYTES):
                finish_part()
                if len(parts) == GROUP_PARTS:
                    finish_group()
                count = 0
                bounds = {}
            if ordinal:
                payload.write(b",")
            if count == 0:
                start = payload.tell()
            payload.write(raw)
            count += 1
            for field in filterable:
                value = row[field]
                _merge(bounds, field, value, value, value is None)
        if count:
            finish_part()
        payload.write(b"]}")
        payload.seek(0)
        receipt = write(key, payload)
        if groups or len(parts) > 1:
            if parts:
                finish_group()
            index.seek(0)
            index_key = key + ".index.jsonl"
            receipt["row_index"] = {"key": index_key, **write(index_key, index), "groups": groups}
        return receipt
