"""Back up a quiesced 0018 source and restore only into a new, isolated source clone."""

import hashlib
import json
import os
import shutil
import subprocess
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path

import boto3
import psycopg
from psycopg.conninfo import conninfo_to_dict

from thesistrace.entrypoints.schema import CORE_SCHEMAS
from thesistrace.migrations.research_versions_0018 import TARGET as SOURCE
from thesistrace.publication.serialization import canonical_json_bytes


def checksum(file):
    with file.open("rb") as reader:
        return hashlib.file_digest(reader, "sha256").hexdigest()


def db_env(settings):
    connection = conninfo_to_dict(settings.database_url)
    return {
        **os.environ,
        **{"PG" + key.upper(): val for key, val in connection.items() if key != "dbname"},
        "PGDATABASE": connection["dbname"],
    }


def storage(settings):
    return closing(
        boto3.client(
            "s3",
            endpoint_url=settings.s3_endpoint_url,
            region_name=settings.s3_region,
            aws_access_key_id=settings.s3_access_key_id,
            aws_secret_access_key=settings.s3_secret_access_key,
        )
    )


def safe_path(root, key):
    path = Path(key)
    if not key or path.is_absolute() or ".." in path.parts or path.as_posix() != key:
        raise ValueError("Invalid source archive path")
    dest = root / path
    if not dest.resolve().is_relative_to(root.resolve()) or dest.is_symlink():
        raise ValueError("Source archive path escapes the backup")
    return dest


def backup(settings, directory):
    if any(
        directory.resolve().is_relative_to(p.resolve())
        for p in (settings.data_mount, settings.benchmark_mount)
    ):
        raise ValueError("The backup directory must be outside both source mounts")
    directory.mkdir(parents=True, exist_ok=False, mode=0o700)
    with psycopg.connect(settings.database_url) as db:
        if db.execute(
            "SELECT fingerprint FROM thesistrace_meta.schema_contract WHERE singleton"
        ).fetchone() != (SOURCE,):
            raise ValueError("Expected the fixed 0018 PostgreSQL schema")
    dbfile = directory / "postgres.dump"
    with dbfile.open("xb") as stream:
        subprocess.run(
            [
                "pg_dump",
                "--format=custom",
                "--no-owner",
                "--extension=pg_trgm",
                "--schema=thesistrace_meta",
                *["--schema=" + schema for schema in CORE_SCHEMAS],
            ],
            env=db_env(settings),
            stdout=stream,
            check=True,
        )
    for name, path in (("data", settings.data_mount), ("benchmarks", settings.benchmark_mount)):
        dest = directory / name
        if path.exists():
            if any(p.is_symlink() for p in path.rglob("*")):
                raise ValueError("A source mount contains a symbolic link")
            shutil.copytree(path, dest)
        else:
            dest.mkdir()
    with storage(settings) as s3:
        for page in s3.get_paginator("list_objects_v2").paginate(Bucket=settings.s3_bucket):
            for entry in page.get("Contents", []):
                target = safe_path(directory / "objects", entry["Key"])
                target.parent.mkdir(parents=True, exist_ok=True)
                with (
                    s3.get_object(
                        Bucket=settings.s3_bucket, Key=entry["Key"], IfMatch=entry["ETag"]
                    )["Body"] as stream,
                    target.open("xb") as out,
                ):
                    shutil.copyfileobj(stream, out)
    files = {
        file.relative_to(directory).as_posix(): checksum(file)
        for file in sorted(directory.rglob("*"))
        if file.is_file()
    }
    (directory / "backup.json").write_bytes(
        canonical_json_bytes(
            {"source": SOURCE, "captured_at": datetime.now(UTC).isoformat(), "files": files}
        )
    )
    return checksum(directory / "backup.json")


def verify(directory, expected):
    manifest = directory / "backup.json"
    if checksum(manifest) != expected:
        raise ValueError("Source backup manifest checksum differs")
    doc = json.loads(manifest.read_bytes())
    if doc["source"] != SOURCE or "postgres.dump" not in doc["files"]:
        raise ValueError("Missing 0018 database backup")
    found = {
        f.relative_to(directory).as_posix()
        for f in directory.rglob("*")
        if f.is_file() and f != manifest
    }
    if found != set(doc["files"]):
        raise ValueError("Source backup file inventory differs")
    for name, digest in doc["files"].items():
        if checksum(safe_path(directory, name)) != digest:
            raise ValueError("Source backup bytes differ: " + name)
    return doc


def restore(settings, directory, expected):
    doc = verify(directory, expected)
    with psycopg.connect(settings.database_url) as db:
        if db.execute(
            "SELECT EXISTS(SELECT 1 FROM pg_namespace WHERE nspname NOT IN "
            "('public','information_schema') AND nspname NOT LIKE 'pg_%') OR EXISTS(SELECT 1 FROM "
            "pg_class WHERE relnamespace='public'::regnamespace)"
        ).fetchone()[0]:
            raise ValueError("Restore requires an empty source-clone database")
    if any(
        path.exists() and (not path.is_dir() or any(path.iterdir()))
        for path in (settings.data_mount, settings.benchmark_mount)
    ):
        raise ValueError("Restore requires empty source-clone mounts")
    with storage(settings) as s3:
        if s3.list_objects_v2(Bucket=settings.s3_bucket, MaxKeys=1).get("KeyCount"):
            raise ValueError("Restore requires an empty source-clone bucket")
        for name, digest in doc["files"].items():
            if name.startswith("objects/"):
                key = name.removeprefix("objects/")
                s3.upload_file(str(directory / name), settings.s3_bucket, key)
                with s3.get_object(Bucket=settings.s3_bucket, Key=key)["Body"] as stream:
                    if hashlib.file_digest(stream, "sha256").hexdigest() != digest:
                        raise ValueError("Restored object checksum differs: " + key)
    for name, target in (("data", settings.data_mount), ("benchmarks", settings.benchmark_mount)):
        shutil.copytree(directory / name, target, dirs_exist_ok=True)
    with (directory / "postgres.dump").open("rb") as stream:
        subprocess.run(
            [
                "pg_restore",
                "--single-transaction",
                "--exit-on-error",
                "--no-owner",
                "--dbname",
                conninfo_to_dict(settings.database_url)["dbname"],
            ],
            env=db_env(settings),
            stdin=stream,
            check=True,
        )
