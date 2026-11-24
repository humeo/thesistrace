import json

from fastapi.testclient import TestClient

from thesistrace.entrypoints.dataset_documents import create_app


def test_private_documents_expose_only_metadata_and_filter_published_versions(tmp_path):
    versions = tmp_path / "versions"
    versions.mkdir()
    selected = {
        "data_ref": "D1", "research_sessions": ["2025-09-01", "2025-09-02"],
        "fields": {"close": "equity.eod_price"},
        "generation_sha256": "1" * 64,
        "catalog_ref": "catalog_1",
        "family_coverage": {
            "equity.eod_price": {"start": "2025-09-01", "end": "2025-09-02"},
        },
    }
    (versions / "D1.json").write_text(json.dumps(selected))
    (versions / "D2.json").write_text(json.dumps({
        **selected, "data_ref": "D2", "research_sessions": ["2025-09-02"],
    }))
    (versions / "D3.json").write_text(json.dumps({
        **selected, "data_ref": "D3",
        "field_coverage": {"equity.eod_price": {
            "published_through": "2025-09-02",
            "known_gaps": [{"from": "2025-09-02", "to": "2025-09-02"}],
        }},
    }))
    (versions / "D4.json").write_text(json.dumps({
        **selected, "data_ref": "D4",
        "research_sessions": ["2025-08-29", *selected["research_sessions"]],
    }))
    digest = "9" * 64
    raw_dir = tmp_path / "financial" / "raw"
    raw_dir.mkdir(parents=True)
    (raw_dir / f"{digest}.json").write_text("{\"source\":true}")
    (versions / "linked.json").symlink_to(raw_dir / f"{digest}.json")
    with TestClient(create_app(tmp_path)) as client:
        assert client.get("/data/versions/D1.json").json() == selected
        assert client.get(f"/data/financial/raw/{digest}.json").status_code == 404
        assert client.get("/data/versions/linked.json").status_code == 404
        query = {
            "refs": ["D1", "D2", "D3"], "decision_from": "2025-09-01",
            "decision_to": "2025-09-02", "fields": ["close"],
        }
        assert client.post("/coverage", json=query).json() == {"refs": ["D1", "D3"]}
        dates = {"family": "equity.eod_price", "history": 1, "end": "2025-09-02"}
        assert client.post("/coverage", json={
            **query, "refs": ["D4", "D3", "D1"], "decision_from": "2025-09-02",
            "coverage": [dates],
        }).json() == {"refs": ["D4", "D1"]}
        assert client.post("/coverage", json={
            **query, "refs": ["D4", "D3", "D1"], "decision_from": "2025-09-02",
            "coverage": [{**dates, "history": 2}],
        }).json() == {"refs": []}
        assert client.post("/coverage", json={
            **query, "coverage": [{**dates, "history": 0}],
        }).json() == {"refs": ["D1"]}
        assert client.post("/coverage", json={**query, "coverage": [{"warmup": 1}]}).json() == {
            "refs": []
        }
        assert client.post("/coverage", json={
            **query, "refs": ["D4", "D1"], "coverage": [{"previous_session": "2025-08-29"}],
        }).json() == {"refs": ["D4"]}
        assert client.post("/coverage", json={**query, "fields": ["unknown"]}).json() == {
            "refs": []
        }
        assert client.post("/coverage", json={**query, "refs": ["D1", "missing", "D3"]}).json() == {
            "refs": ["D1"], "incomplete": True,
        }
