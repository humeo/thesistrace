"""Certify the file inventory for one existing D1 data version during migration to 0007."""

import argparse
import base64
import hashlib
import json
from pathlib import Path
from tempfile import TemporaryDirectory

from botocore.exceptions import ClientError

from thesistrace.data.cloud_publication import (
    put_immutable,
    restore_dataset,
    stage_inventory,
    stage_settlement_coverage,
    write_json,
)
from thesistrace.data.generation_store import MountedGenerationStore
from thesistrace.entrypoints.cloud_node import node_storage
from thesistrace.publication.serialization import canonical_json_bytes
from thesistrace.research_authoring.edge_catalog import admission_manifest, catalog_document


def certify(source, version, manifest_key, read, put):
    admission_bytes = read(manifest_key)
    admission = json.loads(admission_bytes)
    if admission.get("data_ref") != version:
        raise ValueError("Original admission manifest belongs to another data version")
    generation = admission["generation_sha256"]
    descriptor = source.validate_generation(generation)
    if list(descriptor.research_sessions) != admission["research_sessions"]:
        raise ValueError("Original generation and published research sessions differ")
    raw_hash = admission.get("benchmark_sha256")
    benchmark = read(f"data/benchmarks/{raw_hash}.json") if raw_hash else None
    if benchmark is not None and hashlib.sha256(benchmark).hexdigest() != raw_hash:
        raise ValueError("Original benchmark differs from the admission manifest")
    admission_hash = hashlib.sha256(admission_bytes).hexdigest()
    lease = "migration-0007-" + admission_hash

    def check():
        pass

    current = admission_manifest(version, source.open_admission(generation))
    if (
        current["catalog_ref"] != admission["catalog_ref"]
        or current["fields"] != admission["fields"]
    ):
        raise ValueError("Retained language catalog differs from the published generation")
    current["benchmark_sha256"] = raw_hash
    stage_settlement_coverage(source, generation, put, check)
    catalog = catalog_document()
    write_json(f"data/catalogs/{catalog['catalog_ref']}.json", catalog, put, check)
    body = canonical_json_bytes(current)
    updated_hash = hashlib.sha256(body).hexdigest()
    current_key = manifest_key
    if updated_hash != admission_hash:
        current_key = f"data/versions/{version}/{updated_hash}.json"
        put(current_key, body, updated_hash)
    industry = descriptor.industry_publication_coordinate
    if (
        industry
        and not (
            source.root / "industry" / "raw" / "sha256" / industry[:2] / f"{industry}.json"
        ).is_file()
    ):
        industry = None
    pages = stage_inventory(
        source, generation, benchmark, lease, put, check, industry_source_sha256=industry
    )
    coverage = json.dumps(
        {
            field: current[field]
            for field in ("research_sessions", "fields", "family_coverage", "field_coverage")
        },
        separators=(",", ":"),
    )
    release = {
        "data_ref": version,
        "catalog_ref": admission["catalog_ref"],
        "generation_sha256": generation,
        "benchmark_sha256": raw_hash,
        "admission_sha256": updated_hash,
        "pages": pages,
    }
    digest = write_json(f"data-refresh/{lease}/release.json", release, put, check)
    proof = {"lease_id": lease, "release_sha256": digest}
    with TemporaryDirectory() as directory:
        restored = MountedGenerationStore(Path(directory))
        restored_generation, _ = restore_dataset(
            restored, {"base_ref": version, "base_inventory": proof}, read, check
        )
        restored.validate_generation(restored_generation)

    def literal(text):
        return "'" + text.replace("'", "''") + "'"

    # The exact original coordinates must still exist. A conflicting certificate aborts the write.
    return f"""INSERT INTO dataset_inventories(data_ref,lease_id,release_sha256)
SELECT (SELECT data_ref FROM data_versions WHERE data_ref={literal(version)}
    AND catalog_ref={literal(admission["catalog_ref"])}
    AND manifest_key IN ({literal(manifest_key)},{literal(current_key)})),
    {literal(lease)},{literal(digest)}
ON CONFLICT(data_ref) DO NOTHING;
UPDATE data_versions SET manifest_key={literal(current_key)}
    WHERE data_ref={literal(version)} AND manifest_key={literal(manifest_key)};
INSERT INTO dataset_search_bounds(data_ref,first_session,last_session,fields_json,coverage_json)
    VALUES ({literal(version)},{literal(descriptor.research_sessions[0])},
      {literal(descriptor.research_sessions[-1])},{literal(json.dumps(sorted(current["fields"])))},
      {literal(coverage)})
    ON CONFLICT(data_ref) DO NOTHING;
"""


def put_retained(s3, bucket, key, body, digest):
    """Add checksums to verified pre-0006 objects without changing their published bytes."""
    try:
        saved = s3.head_object(Bucket=bucket, Key=key)
    except ClientError as error:
        if error.response["ResponseMetadata"]["HTTPStatusCode"] != 404:
            raise
    else:
        if saved["Metadata"].get("sha256") is None:
            with s3.get_object(Bucket=bucket, Key=key, IfMatch=saved["ETag"])["Body"] as stream:
                original = stream.read()
            if original != body or hashlib.sha256(original).hexdigest() != digest:
                raise ValueError("Existing object differs from the retained source")
            s3.put_object(
                Bucket=bucket,
                Key=key,
                Body=original,
                IfMatch=saved["ETag"],
                Metadata={**saved["Metadata"], "sha256": digest},
                ContentMD5=base64.b64encode(
                    hashlib.md5(original, usedforsecurity=False).digest()
                ).decode("ascii"),
            )
            return
    put_immutable(s3, bucket, key, body, digest)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data-ref", required=True)
    parser.add_argument("--manifest-key", required=True)
    parser.add_argument("--output-sql", type=Path, required=True)
    args = parser.parse_args()
    with node_storage() as (s3, bucket, mount):

        def read(key):
            with s3.get_object(Bucket=bucket, Key=key)["Body"] as stream:
                return stream.read()

        statement = certify(
            MountedGenerationStore(mount),
            args.data_ref,
            args.manifest_key,
            read,
            lambda key, body, digest: put_retained(s3, bucket, key, body, digest),
        )
    args.output_sql.write_text(statement)


if __name__ == "__main__":
    main()
