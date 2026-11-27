import json
from hashlib import sha256

from fastapi.testclient import TestClient

from thesistrace.entrypoints.dataset_documents import create_app


def test_only_current_documents_and_pages_are_served(tmp_path, monkeypatch):
    def put(name, data):
        path = tmp_path / name
        path.parent.mkdir(exist_ok=True, parents=True)
        content = json.dumps(data).encode()
        path.write_bytes(content)
        return sha256(content).hexdigest()

    generation = "1" * 64
    digest = sha256(b"{}").hexdigest()
    put(f"membership/pages/{digest}.json", {})
    retired = sha256(b"[]").hexdigest()
    put(f"membership/pages/{retired}.json", [])
    row = {
        "data_ref": "D2", "generation_sha256": generation,
        "catalog_ref": "catalog_1", "admission_sha256": put("versions/D2.json", {"data_ref": "D2"}),
        "membership_sha256": put(f"membership/{generation}.json", {"pages": {"11": digest}}),
    }
    put("versions/D1.json", {"data_ref": "D1"})
    with TestClient(create_app(tmp_path)) as client:
        assert client.get("/current").json() is None
        monkeypatch.setattr(
            "thesistrace.entrypoints.dataset_documents.read_current", lambda root: row
        )
        assert client.get("/current").json() == row
        assert client.get("/data/versions/D2.json").json() == {"data_ref": "D2"}
        assert client.get("/data/versions/D1.json").status_code == 404
        assert client.get(f"/data/membership/pages/{digest}.json").json() == {}
        assert client.get(f"/data/membership/pages/{retired}.json").status_code == 404
        assert client.get(f"/data/financial/raw/{digest}.json").status_code == 404
        put("versions/D2.json", {"data_ref": "D1"})
        assert client.get("/data/versions/D2.json").status_code == 503
        path = tmp_path / "versions/D2.json"
        path.unlink()
        path.symlink_to(tmp_path / "versions/D1.json")
        assert client.get("/data/versions/D2.json").status_code == 404
