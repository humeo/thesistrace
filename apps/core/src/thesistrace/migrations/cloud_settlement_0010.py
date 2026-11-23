"""Stage settlement indexes and D1 receipts for all retained versions from schema 0009."""

import argparse
import json
from hashlib import sha256
from pathlib import Path

from thesistrace.data.cloud_publication import put_immutable, stage_settlement_coverage
from thesistrace.data.r2_generation import R2GenerationStore
from thesistrace.entrypoints.cloud_node import node_storage


def certify(versions, store, read, put):
    return certify_index(
        versions, store, read, put, stage_settlement_coverage, "settlement_upgrade_0009"
    )


def certify_index(versions, store, read, put, stage, table):
    receipts = []
    for row in versions:
        ref, key = row["data_ref"], row["manifest_key"]
        manifest = json.loads(read(key))
        if ref != manifest["data_ref"]:
            raise ValueError("Retained data manifest differs from its index")
        generation = manifest["generation_sha256"]
        def store_verified(path, raw, digest):
            put(path, raw, digest)
            if sha256(read(path)).hexdigest() != digest:
                raise ValueError("Retained data index verification failed")

        digest = stage(store, generation, store_verified, lambda: None)
        values = ", ".join("'" + s.replace("'", "''") + "'" for s in (ref, key, digest))
        receipts.append(f"INSERT OR REPLACE INTO {table} VALUES ({values});")
    return (
        f"CREATE TABLE IF NOT EXISTS {table} ("
        "data_ref TEXT PRIMARY KEY NOT NULL,manifest_key TEXT NOT NULL,"
        "index_sha256 TEXT NOT NULL CHECK(length(index_sha256)=64));\n"
        + "\n".join(receipts) + "\n"
    )


def main(certifier=certify, description=__doc__):
    parser = argparse.ArgumentParser(description=description)
    parser.add_argument("--versions", required=True, type=Path)
    parser.add_argument("--output-sql", required=True, type=Path)
    args = parser.parse_args()
    result, = json.loads(args.versions.read_text())
    if not result["success"]:
        raise ValueError("D1 version export failed")
    with node_storage() as (s3, bucket, mount):
        def read(key):
            with s3.get_object(Bucket=bucket, Key=key)["Body"] as stream:
                return stream.read()

        def download(key, output):
            s3.download_fileobj(bucket, key, output)

        statement = certifier(
            result["results"], R2GenerationStore(mount, download), read,
            lambda key, raw, digest: put_immutable(s3, bucket, key, raw, digest),
        )
    args.output_sql.write_text(statement)


if __name__ == "__main__":
    main()
