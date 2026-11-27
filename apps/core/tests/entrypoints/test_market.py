import json
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from copy import deepcopy
from datetime import date
from pathlib import Path

import pytest

from thesistrace.adapters.tushare_replay import ReplayTushareProvider
from thesistrace.data.market_catalog import CATALOG_FILE, read_versions
from thesistrace.entrypoints import data_operator, market, market_publication
from thesistrace.entrypoints.market_publication import update_market

FIXTURES = Path(__file__).resolve().parents[4] / "tests/fixtures"


def test_publish_and_adopt_complete_local_releases(tmp_path, monkeypatch, capsys):
    root = tmp_path / "mount"
    monkeypatch.setenv("THESISTRACE_DATA_MOUNT", str(root))
    for key in ("THESISTRACE_COMPUTE_TOKEN", "THESISTRACE_INTERNAL_API_ORIGIN",
                "THESISTRACE_DATABASE_URL", "THESISTRACE_TUSHARE_TOKEN"):
        monkeypatch.delenv(key, raising=False)
    initial = json.loads((FIXTURES / "tushare-financial-product-replay.json").read_bytes())
    update = json.loads((FIXTURES / "tushare-financial-dataset-refresh-replay.json").read_bytes())
    initial["snapshot"]["industry_classification"] = update["snapshot"]["industry_classification"]
    replay = tmp_path / "replay.json"

    def run(source, through):
        replay.write_text(json.dumps(source))
        market.main(["update", "--through", through, "--replay", str(replay),
                     "--capability-report", str(FIXTURES / "tushare-financial-capability.json")])
        return json.loads(capsys.readouterr().out)

    def interrupted(*_args):
        raise RuntimeError("Interrupted immediately before committing a complete release")

    with monkeypatch.context() as patch:
        patch.setattr(market_publication, "commit_release", interrupted)
        with pytest.raises(SystemExit):
            run(initial, "2026-08-05")
    assert "Interrupted" in capsys.readouterr().err
    assert list((root / "versions").glob("*.json")) and read_versions(root) == []
    first = run(initial, "2026-08-05")
    assert first["outcome"] == "published" and first["published_through"] == "2026-08-05"
    history = root / CATALOG_FILE
    prior = read_versions(root)[0]
    assert prior["data_ref"] == first["data_ref"]
    published_files = {
        key for key in root.rglob("*") if key.is_file() and key != history
    }
    history.unlink()  # This is the mounted layout retained from before the local catalog.
    with pytest.raises(SystemExit):
        market.main(["update", "--through", "2026-08-05"])
    assert "adopt --data-ref" in capsys.readouterr().err
    assert not history.exists()
    manifest = root / "versions" / (first["data_ref"] + ".json")
    original = manifest.read_bytes()
    damaged = json.loads(original)
    damaged["fields"] = {}
    manifest.write_text(json.dumps(damaged))
    with pytest.raises(SystemExit):
        market.main(["adopt", "--data-ref", first["data_ref"]])
    assert json.loads(capsys.readouterr().err)["outcome"] == "failed"
    assert read_versions(root) == []
    manifest.write_bytes(original)
    market.main(["adopt", "--data-ref", first["data_ref"]])
    assert json.loads(capsys.readouterr().out) == first
    assert {key for key in root.rglob("*") if key.is_file() and key != history} == published_files
    adopted = history.read_bytes()
    market.main(["adopt", "--data-ref", first["data_ref"]])
    assert json.loads(capsys.readouterr().out)["outcome"] == "no_change"
    assert history.read_bytes() == adopted

    incomplete = deepcopy(update)
    incomplete["snapshot"]["industry_classification"] = []
    with pytest.raises(SystemExit):
        run(incomplete, "2026-08-11")
    reason = json.loads(capsys.readouterr().err)
    assert reason["outcome"] == "failed" and reason["phase"] == "industry"
    assert history.read_bytes() == adopted
    second = run(update, "2026-08-11")
    assert second["outcome"] == "published" and second["published_through"] == "2026-08-11"
    assert [row["data_ref"] for row in read_versions(root)] == [
        second["data_ref"], first["data_ref"],
    ]
    assert manifest.read_bytes() == original
    with pytest.raises(SystemExit):
        run(update, "2026-08-05")
    assert "precedes the published release" in capsys.readouterr().err

    # Replay exactly the same facts in the new overlap window for the same last session.
    current = root / "versions" / (second["data_ref"] + ".json")
    update["request_start"] = json.loads(current.read_bytes())["research_sessions"][-20]
    start = update["request_start"].replace("-", "")
    for key, rows in update["snapshot"].items():
        update["snapshot"][key] = [
            row for row in rows if row.get("trade_date", row.get("cal_date", start)) >= start
        ]
    before_retry = history.read_bytes()
    assert run(update, "2026-08-11") == {**second, "outcome": "no_change"}
    assert history.read_bytes() == before_retry
    late = deepcopy(update)
    late["request_end"] = "2026-08-12"
    with pytest.raises(SystemExit):
        run(late, "2026-08-12")
    failure = json.loads(capsys.readouterr().err)
    assert failure["phase"] == "market" and failure["requested_through"] == "2026-08-12"
    assert failure["error"] == "INCOMPLETE_NEW_SESSION_CALENDAR"
    assert history.read_bytes() == before_retry

    # The provider changes a valuation on an already published session. Two writers observe
    # that correction, while previously accepted references keep their original values.
    update["snapshot"]["daily_basic"][-1]["pe"] = "42"
    replay.write_text(json.dumps(update))

    def repeat(_):
        src = ReplayTushareProvider(replay)
        return update_market(root, date(2026, 8, 11), lambda: nullcontext((src, src, None)))

    with ThreadPoolExecutor(max_workers=2) as pool:
        corrected = list(pool.map(repeat, range(2)))
    assert sorted(row["outcome"] for row in corrected) == ["no_change", "published"]
    assert corrected[0]["data_ref"] == corrected[1]["data_ref"] != second["data_ref"]
    assert [row["data_ref"] for row in read_versions(root)] == [
        corrected[0]["data_ref"], second["data_ref"], first["data_ref"],
    ]


def test_old_collector_cannot_remove_market_versions(tmp_path, monkeypatch, capsys):
    root = tmp_path / "mount"
    root.mkdir()
    (root / CATALOG_FILE).write_text('{"versions":[]}')
    monkeypatch.setenv("THESISTRACE_DATA_MOUNT", str(root))
    monkeypatch.setenv("THESISTRACE_DATABASE_URL", "unused")
    with pytest.raises(SystemExit):
        data_operator.main(["collect", "--idempotency-key", "old-collection"])
    assert json.loads(capsys.readouterr().err)["code"] == "MARKET_MOUNT_OWNED_BY_PUBLISHER"
