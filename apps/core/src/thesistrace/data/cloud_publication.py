"""Copy an entire prepared generation to private R2 before advancing the Gateway data head."""

import base64
import hashlib
from collections.abc import Callable
from itertools import batched

from botocore.exceptions import ClientError

from thesistrace.data.generation_store import MountedGenerationStore
from thesistrace.publication.serialization import canonical_json_bytes
from thesistrace.research_authoring.edge_catalog import admission_manifest, catalog_document


def stage_dataset(
    generations: MountedGenerationStore,
    generation: str,
    benchmark: bytes | None,
    lease: str,
    put: Callable[[str, bytes, str], None],
    check: Callable[[], None],
) -> dict:
    """The inventory is derived from the validated generation graph, never a directory listing."""
    page_digests = []
    prefix = f"data-refresh/{lease}/"
    catalog = catalog_document()
    benchmark_hash = hashlib.sha256(benchmark).hexdigest() if benchmark is not None else None
    identity = {
        "generation_sha256": generation,
        "benchmark_sha256": benchmark_hash,
        "catalog_ref": catalog["catalog_ref"],
    }
    data_ref = "data_" + hashlib.sha256(canonical_json_bytes(identity)).hexdigest()
    admission = admission_manifest(data_ref, generations.open_admission(generation))
    admission["benchmark_sha256"] = benchmark_hash

    def write_json(key: str, document: dict) -> str:
        content = canonical_json_bytes(document)
        digest = hashlib.sha256(content).hexdigest()
        check()
        put(key, content, digest)
        return digest

    def members():
        for reference in sorted(generations.referenced_files(generation)):
            check()
            path, content = generations.read_file(reference)
            key = "data/" + path
            put(key, content, reference.sha256)
            yield {"key": key, "sha256": reference.sha256, "bytes": len(content)}
        if benchmark is not None:
            key = f"data/benchmarks/{benchmark_hash}.json"
            check()
            put(key, benchmark, benchmark_hash)
            yield {"key": key, "sha256": benchmark_hash, "bytes": len(benchmark)}

    for group in batched(members(), 32):
        raw = canonical_json_bytes(group)
        digest = hashlib.sha256(raw).hexdigest()
        check()
        put(f"{prefix}pages/{digest}.json", raw, digest)
        page_digests.append(digest)
    release = {
        **identity,
        "data_ref": data_ref,
        "pages": page_digests,
        "admission_sha256": write_json(f"data/versions/{data_ref}.json", admission),
        "catalog_sha256": write_json(f"data/catalogs/{catalog['catalog_ref']}.json", catalog),
    }
    return {
        "release_sha256": write_json(prefix + "release.json", release),
        "page_count": len(page_digests),
        "data_ref": data_ref,
    }


def put_immutable(s3, bucket: str, key: str, body: bytes, digest: str) -> None:
    """R2 enforces the checksum on upload and create-only semantics on reuse."""
    try:
        s3.put_object(
            Bucket=bucket,
            Key=key,
            Body=body,
            Metadata={"sha256": digest},
            IfNoneMatch="*",
            ContentMD5=base64.b64encode(hashlib.md5(body, usedforsecurity=False).digest()).decode(
                "ascii"
            ),
        )
    except ClientError as error:
        if error.response["ResponseMetadata"]["HTTPStatusCode"] != 412:
            raise
        saved = s3.head_object(Bucket=bucket, Key=key)
        if saved["ContentLength"] != len(body) or saved["Metadata"].get("sha256") != digest:
            raise ValueError("Conflicting immutable dataset file") from error
