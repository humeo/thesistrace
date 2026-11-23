import json
from datetime import UTC, datetime
from hashlib import sha256

import pytest
from test_momentum_research import momentum_market

from thesistrace.data.cloud_publication import stage_dataset
from thesistrace.data.generation_store import MountedGenerationStore
from thesistrace.data.r2_generation import R2GenerationStore
from thesistrace.migrations.cloud_forward_0012 import certify as certify_forward
from thesistrace.migrations.cloud_membership_0011 import certify as certify_membership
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

    retained = {
        key: body for key, body in objects.items() if not key.startswith("data/membership/")
    }
    objects = retained.copy()
    membership_receipt = certify_membership(versions, restored, objects.__getitem__, put)
    directory = objects[f"data/membership/{generation}.json"]
    assert sha256(directory).hexdigest() in membership_receipt
    asset = "equity:000001.SZ"
    shard = sha256(asset.encode()).hexdigest()[:2]
    digest = json.loads(directory)["pages"][shard]
    spans = json.loads(objects[f"data/membership/pages/{digest}.json"])[asset]["top300"]
    assert spans and spans[0][0] <= spans[0][1]
    assert certify_membership(versions, restored, objects.__getitem__, put) == membership_receipt
    assert retained.items() <= objects.items()
    with pytest.raises(ValueError, match="verification failed"):
        certify_membership(
            versions, restored, lambda key: b"{}" if "/pages/" in key else objects[key], put
        )

    retained = {key: body for key, body in objects.items() if "/forward-coverage/" not in key}
    objects = retained.copy()
    receipt = certify_forward(versions, restored, objects.__getitem__, put)
    key = f"data/forward-coverage/{generation}.json"
    assert sha256(objects[key]).hexdigest() in receipt
    assert "top300" in json.loads(objects[key])["missing_universe_sessions"]
    assert retained.items() <= objects.items()
    assert certify_forward(versions, restored, objects.__getitem__, put) == receipt
    with pytest.raises(ValueError, match="verification failed"):
        certify_forward(
            versions, restored, lambda name: b"{}" if name == key else objects[name], put
        )
