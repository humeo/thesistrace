"""Read the published metadata beside the data generation on Contabo."""

import json
import re
from hashlib import sha256
from pathlib import Path

from thesistrace.data.generation_store import GenerationStoreError
from thesistrace.publication.serialization import canonical_json_bytes


def read_published_dataset(
    root: Path, data_ref: str, *, expected_sha256: str | None = None
) -> dict:
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._~-]{0,127}", data_ref):
        raise GenerationStoreError("Invalid published data reference")
    try:
        path = root.resolve() / "versions" / f"{data_ref}.json"
        if path.resolve(strict=True) != path:
            raise GenerationStoreError("Published data manifest cannot be a symlink")
        content = path.read_bytes()
        if expected_sha256 is not None and sha256(content).hexdigest() != expected_sha256:
            raise GenerationStoreError("Published data manifest differs from the committed release")
        data = json.loads(content)
    except (OSError, ValueError) as error:
        raise GenerationStoreError("Published data manifest is unavailable") from error
    if not isinstance(data, dict) or data.get("data_ref") != data_ref:
        raise GenerationStoreError("Published data manifest does not match the frozen reference")
    generation = data.get("generation_sha256")
    benchmark = data.get("benchmark_sha256")
    catalog = data.get("catalog_ref")
    sessions = data.get("research_sessions")
    if (
        not isinstance(generation, str)
        or not re.fullmatch(r"[0-9a-f]{64}", generation)
        or (
            benchmark is not None
            and (not isinstance(benchmark, str) or not re.fullmatch(r"[0-9a-f]{64}", benchmark))
        )
        or not isinstance(sessions, list)
        or not sessions
        or not all(isinstance(session, str) for session in sessions)
        or not isinstance(data.get("fields"), dict)
        or not isinstance(catalog, str)
        or not catalog
    ):
        raise GenerationStoreError("Published data manifest is incomplete")
    if re.fullmatch(r"data_[0-9a-f]{64}", data_ref):
        identity = {
            "generation_sha256": generation,
            "benchmark_sha256": benchmark,
            "catalog_ref": catalog,
        }
        if sha256(canonical_json_bytes(identity)).hexdigest() != data_ref.removeprefix("data_"):
            raise GenerationStoreError("Published data manifest has the wrong generation")
    return data


def read_published_benchmark(root: Path, digest: str) -> bytes:
    if not re.fullmatch(r"[0-9a-f]{64}", digest):
        raise GenerationStoreError("Invalid published benchmark digest")
    try:
        return (root / "benchmarks" / f"{digest}.json").read_bytes()
    except OSError as error:
        raise GenerationStoreError("Published benchmark is unavailable") from error
