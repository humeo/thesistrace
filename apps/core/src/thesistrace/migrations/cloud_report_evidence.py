"""Certify a version 0008 report and prepare its D1 migration to 0009."""

import argparse
import hashlib
import json
import re
from datetime import UTC, datetime
from pathlib import Path
from tempfile import SpooledTemporaryFile

from thesistrace.data.cloud_publication import put_immutable
from thesistrace.entrypoints.cloud_node import node_storage
from thesistrace.publication.serialization import canonical_json_bytes
from thesistrace.research_run.cloud_table import TableDirectory

SPACE = re.compile(r"[ \t\r\n]*")


def index_existing(body, table, result_ref, directory):
    """Decode top-level members once, keeping UTF-8 byte offsets in the original row order."""
    source = body.decode("utf-8")
    decoder = json.JSONDecoder()
    pos = byte_offset = 0

    def advance(end):
        nonlocal pos, byte_offset
        byte_offset += len(source[pos:end].encode())
        pos = end

    def skip():
        advance(SPACE.match(source, pos).end())

    def take(literal):
        skip()
        if not source.startswith(literal, pos):
            raise ValueError("Invalid retained report table")
        advance(pos + len(literal))

    def value():
        skip()
        item, end = decoder.raw_decode(source, pos)
        advance(end)
        return item

    fields = {}
    take("{")
    while True:
        key = value()
        if not isinstance(key, str) or key in fields:
            raise ValueError("Invalid or repeated table member")
        take(":")
        if key == "rows":
            fields[key] = True
            take("[")
            skip()
            while not source.startswith("]", pos):
                first = byte_offset
                item = value()
                directory.observe(first, byte_offset, item["values"])
                skip()
                if source.startswith("]", pos):
                    break
                take(",")
                skip()
            take("]")
        else:
            fields[key] = value()
        skip()
        if source.startswith("}", pos):
            break
        take(",")
    take("}")
    skip()
    if (
        pos != len(source)
        or fields.get("result_ref") != result_ref
        or fields.get("table") != table["name"]
        or not fields.get("rows")
        or fields.get("next_cursor") is not None
    ):
        raise ValueError("Retained table identity or completeness differs from its report")


def certify(record, completed_at, read, write):
    ref, old_key = record["result_ref"], record["manifest_key"]
    raw, _ = read(old_key)
    packet = json.loads(raw)
    manifest = packet["manifest"]
    owner = manifest["owner"]
    if (
        manifest["result_ref"] != ref
        or owner["kind"] != record["owner_kind"]
        or owner.get("experiment_id", owner.get("forward_test_id")) != record["owner_id"]
    ):
        raise ValueError("Retained report identity differs from the D1 record")
    evidence = []
    files = {}
    for table in manifest["tables"]:
        name = table["name"]
        available = table["availability"] == "available"
        key = packet["table_files"].get(name)
        if bool(key) != available:
            raise ValueError("Table availability differs from the retained file map")
        if table["kind"] == "evidence":
            if table["availability"] not in {"available", "not_recorded"}:
                raise ValueError("Unsupported report evidence state in version 0008")
            if available and name == "factor_samples" and not completed_at:
                raise ValueError(f"{ref} needs the original successful publication time")
            evidence.append(
                {
                    "ref": table["evidence_ref"],
                    "table": name,
                    "availability": table["availability"],
                    "key": key,
                }
            )
        if not available:
            continue
        body, etag = read(key)
        receipt = {"bytes": len(body), "etag": etag}
        old_receipt = packet.get("files", {}).get(name)
        if old_receipt is not None and old_receipt != receipt:
            raise ValueError("Retained table differs from its original file receipt")
        with SpooledTemporaryFile(max_size=2**20) as spool:
            directory = TableDirectory(table, spool)
            index_existing(body, table, ref, directory)
            files[name] = directory.publish(key, receipt, lambda k, f: write(k, f.read()))
    packet["files"] = files
    encoded = canonical_json_bytes(packet)
    new_key = f"migrations/0009/reports/{hashlib.sha256(encoded).hexdigest()}.json"
    write(new_key, encoded)
    stamp = record["published_at"]
    if completed_at is not None:
        completed = datetime.fromisoformat(completed_at)
        if completed.tzinfo is None:
            raise ValueError("Completion timestamp must include a timezone")
        stamp = completed.astimezone(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")
    values = [ref, old_key, new_key, stamp, json.dumps(evidence)]
    literals = ",".join("'" + v.replace("'", "''") + "'" for v in values)
    return f"""CREATE TABLE IF NOT EXISTS report_upgrade_0008 (
        result_ref TEXT PRIMARY KEY,old_key TEXT NOT NULL,new_key TEXT NOT NULL,
        completed_at TEXT NOT NULL,evidence_json TEXT NOT NULL);
    INSERT OR REPLACE INTO report_upgrade_0008 VALUES ({literals});"""


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--record", type=Path, required=True, help="One original published_results row in JSON"
    )
    parser.add_argument(
        "--completed-at", help="Verified successful publication time for retained stock scores"
    )
    parser.add_argument("--output-sql", type=Path, required=True)
    args = parser.parse_args()
    with node_storage() as (s3, bucket, _):

        def read(key):
            obj = s3.get_object(Bucket=bucket, Key=key)
            with obj["Body"] as stream:
                return stream.read(), obj["ETag"].strip('"')

        def write(key, body):
            put_immutable(s3, bucket, key, body, hashlib.sha256(body).hexdigest())
            saved = s3.head_object(Bucket=bucket, Key=key)
            return {"bytes": saved["ContentLength"], "etag": saved["ETag"].strip('"')}

        args.output_sql.write_text(
            certify(json.loads(args.record.read_bytes()), args.completed_at, read, write)
        )


if __name__ == "__main__":
    main()
