import json
from datetime import UTC, datetime
from hashlib import sha256

import pytest
from test_momentum_research import momentum_market

from thesistrace.data.cloud_publication import stage_dataset
from thesistrace.data.generation_store import MountedGenerationStore
from thesistrace.data.r2_generation import R2GenerationStore
from thesistrace.migrations.cloud_settlement_0010 import certify


def test_existing_certified_snapshot_acquires_settlement_evidence_without_republishing(tmp_path):
    initial = MountedGenerationStore(tmp_path / "original")
    market = momentum_market()
    generation = initial.materialize(
        market, prepared_at=datetime(2025, 10, 1, tzinfo=UTC),
        source_name="acceptance", source_lineage={"scenario": "retained 0009 version"},
    ).manifest_sha256
    objects = {}

    def put(key, body, digest):
        assert sha256(body).hexdigest() == digest
        assert objects.setdefault(key, body) == body

    receipt = stage_dataset(initial, generation, None, "retained", put, lambda: None)
    original = {
        key: body for key, body in objects.items() if not key.startswith("data/settlement/")
    }
    objects = original.copy()
    version = receipt["data_ref"]
    versions = [{"data_ref": version, "manifest_key": f"data/versions/{version}.json"}]
    restored = R2GenerationStore(tmp_path / "empty-cache", lambda key, out: out.write(objects[key]))
    sql = certify(versions, restored, objects.__getitem__, put)
    index = objects[f"data/settlement/{generation}.json"]
    assert sha256(index).hexdigest() in sql
    records = json.loads(index)
    marks = objects["data/settlement/marks/" + records["sessions"]["2025-09-02"] + ".json"]
    assert "equity:000001.SZ" in json.loads(marks)["valued"]
    assert certify(versions, restored, objects.__getitem__, put) == sql
    assert original.items() <= objects.items()

    def corrupt(key):
        return b"{}" if key.startswith("data/settlement/marks/") else objects[key]

    with pytest.raises(ValueError, match="verification failed"):
        certify(versions, restored, corrupt, put)
