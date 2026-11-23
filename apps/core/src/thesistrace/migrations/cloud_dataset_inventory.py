"""Certify the file inventory for one existing D1 data version during migration to 0007."""

import argparse
import hashlib
import json
from pathlib import Path
from tempfile import TemporaryDirectory

from thesistrace.data.cloud_publication import (
    put_immutable,
    restore_dataset,
    stage_inventory,
    write_json,
)
from thesistrace.data.generation_store import MountedGenerationStore
from thesistrace.entrypoints.cloud_node import node_storage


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

    pages = stage_inventory(source, generation, benchmark, lease, put, check)
    release = {
        "data_ref": version,
        "catalog_ref": admission["catalog_ref"],
        "generation_sha256": generation,
        "benchmark_sha256": raw_hash,
        "admission_sha256": admission_hash,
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
    AND catalog_ref={literal(admission["catalog_ref"])} AND manifest_key={literal(manifest_key)}),
    {literal(lease)},{literal(digest)}
ON CONFLICT(data_ref) DO UPDATE SET release_sha256=CASE WHEN
    dataset_inventories.lease_id=excluded.lease_id
    AND dataset_inventories.release_sha256=excluded.release_sha256
    THEN dataset_inventories.release_sha256 ELSE NULL END;
INSERT INTO dataset_search_bounds(data_ref,first_session,last_session,fields_json)
    VALUES ({literal(version)},{literal(descriptor.research_sessions[0])},
      {literal(descriptor.research_sessions[-1])},{literal(json.dumps(sorted(admission["fields"])))})
    ON CONFLICT(data_ref) DO NOTHING;
"""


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
            lambda key, body, digest: put_immutable(s3, bucket, key, body, digest),
        )
    args.output_sql.write_text(statement)


if __name__ == "__main__":
    main()
