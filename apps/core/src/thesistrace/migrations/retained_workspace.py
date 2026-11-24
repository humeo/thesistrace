"""Offline cutover from PostgreSQL 0018 to the empty release D1 and private R2 bucket."""

import argparse
import base64
import hashlib
import json
from pathlib import Path

from botocore.exceptions import ClientError

from thesistrace.data.generation_files import AddressedFileStore
from thesistrace.entrypoints.cloud_node import node_storage
from thesistrace.entrypoints.runtime import CoreSettings, open_core_runtime
from thesistrace.migrations.retained_workspace_backup import backup, checksum, restore, safe_path
from thesistrace.migrations.retained_workspace_receipts import translate
from thesistrace.migrations.retained_workspace_reports import BackupObjects
from thesistrace.migrations.retained_workspace_source import capture
from thesistrace.migrations.retained_workspace_sql import statements
from thesistrace.publication.serialization import canonical_json_bytes


def prepare(settings, archive, archive_sha256, identities, destination, requests=()):
    destination.mkdir(parents=True, exist_ok=False, mode=0o700)
    restore(settings, archive, archive_sha256)
    objects = BackupObjects(destination / "objects")
    with open_core_runtime(settings) as runtime:
        doc = capture(runtime, settings, identities, objects)
    translate(doc, requests, objects.root)
    doc["captured_at"] = json.loads((archive / "backup.json").read_bytes())["captured_at"]
    doc.update(backup=archive_sha256, objects=objects.inventory)
    (destination / "package.json").write_bytes(canonical_json_bytes(doc))
    return checksum(destination / "package.json"), doc


def stage(package, expected, s3, bucket, output, *, data_mount):
    manifest = package / "package.json"
    if checksum(manifest) != expected:
        raise ValueError("Retained package digest differs")
    doc = json.loads(manifest.read_bytes())
    commands = statements(doc, expected)
    local = AddressedFileStore(data_mount)
    for key, entry in doc["objects"].items():
        path = safe_path(package / "objects", key)
        if checksum(path) != entry["sha256"] or path.stat().st_size != entry["bytes"]:
            raise ValueError("Retained file differs: " + key)
        if key.startswith(("data/", "data-refresh/")):
            target = safe_path(data_mount, key.removeprefix("data/"))
            local.store(target, entry["sha256"], path.read_bytes())
            continue
        try:
            head = s3.head_object(Bucket=bucket, Key=key)
        except ClientError as error:
            if error.response["ResponseMetadata"]["HTTPStatusCode"] != 404:
                raise
            with path.open("rb") as stream:
                s3.put_object(
                    Bucket=bucket,
                    Key=key,
                    Body=stream,
                    IfNoneMatch="*",
                    ContentMD5=base64.b64encode(bytes.fromhex(entry["etag"])).decode(),
                    Metadata={"sha256": entry["sha256"]},
                )
            head = s3.head_object(Bucket=bucket, Key=key)
        if head["ETag"].strip('"') != entry["etag"] or head["ContentLength"] != entry["bytes"]:
            raise ValueError("Destination object conflicts: " + key)
        with s3.get_object(Bucket=bucket, Key=key, IfMatch=head["ETag"])["Body"] as body:
            if hashlib.file_digest(body, "sha256").hexdigest() != entry["sha256"]:
                raise ValueError("Destination object checksum differs: " + key)
    # SQL becomes available only after the mounted inputs and R2 reports are staged.
    with output.open("x") as sql:
        sql.write(";\n".join(commands) + ";\n")
    return {
        key: len(doc[key])
        for key in ("owners", "experiments", "batches", "reports", "tracks", "tombstones")
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="action", required=True)
    save = commands.add_parser(
        "backup", help="Read quiesced source storage into a new backup directory"
    )
    save.add_argument("directory", type=Path)
    prep = commands.add_parser(
        "prepare", help="Restore into empty clone stores and compile the retained package"
    )
    for name in ("backup", "identity_map", "directory"):
        prep.add_argument(name, type=Path)
    prep.add_argument("--backup-sha256", required=True)
    prep.add_argument(
        "--requests", type=Path, help="Original admission arguments for retained request keys"
    )
    publish = commands.add_parser(
        "stage", help="Verify mounted data and isolated R2 reports before the D1 import"
    )
    publish.add_argument("package", type=Path)
    publish.add_argument("--sha256", required=True)
    publish.add_argument("--sql", required=True, type=Path)
    args = parser.parse_args()
    if args.action == "backup":
        print(
            json.dumps({"backup_sha256": backup(CoreSettings.from_environment(), args.directory)})
        )
    elif args.action == "prepare":
        digest, doc = prepare(
            CoreSettings.from_environment(),
            args.backup,
            args.backup_sha256,
            json.loads(args.identity_map.read_bytes()),
            args.directory,
            json.loads(args.requests.read_bytes()) if args.requests else (),
        )
        print(
            json.dumps(
                {"package_sha256": digest, "needs_review": doc["needs_review"]}, ensure_ascii=False
            )
        )
        if doc["needs_review"]:
            raise SystemExit(2)
    else:
        with node_storage() as (s3, bucket, mount):
            counts = stage(args.package, args.sha256, s3, bucket, args.sql, data_mount=mount)
        print(json.dumps({"staged": counts, "sql_sha256": checksum(args.sql)}))


if __name__ == "__main__":
    main()
