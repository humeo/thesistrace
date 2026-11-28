import fcntl
import json
import select
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, nullcontext
from copy import deepcopy
from datetime import date
from pathlib import Path
from threading import Event

import pytest

from thesistrace.adapters.tushare_replay import ReplayTushareProvider
from thesistrace.data.generation_store import MountedGenerationStore
from thesistrace.data.market_catalog import CATALOG_FILE, locked_market_directory, read_current
from thesistrace.data.published_dataset import locked_version_file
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
    assert not list((root / "versions").glob("*.json")) and read_current(root) is None
    first = run(initial, "2026-08-05")
    assert first["outcome"] == "published" and first["published_through"] == "2026-08-05"
    history = root / CATALOG_FILE
    prior = read_current(root)
    assert prior["data_ref"] == first["data_ref"]
    receipts = root / ".operator/market-source-receipts"
    source_archive = receipts / "price" / ("a" * 64) / "original.json"
    source_archive.parent.mkdir(parents=True)
    source_archive.write_bytes(b"supplier original")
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
    assert read_current(root) is None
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
    assert {key for key in root.rglob("*") if key.is_file() and key != history} == published_files
    old_parquet = set((root / "objects").rglob("*.parquet"))
    old_sessions = json.loads(original)["research_sessions"]
    waiting = Event()

    def progress(event):
        if event.get("event") == "waiting_for_readers" and event["data_ref"] == first["data_ref"]:
            waiting.set()

    replay.write_text(json.dumps(update))
    provider = ReplayTushareProvider(replay)
    store = MountedGenerationStore(root)
    with ThreadPoolExecutor(max_workers=1) as pool:
        with manifest.open("rb") as old_reader:
            fcntl.flock(old_reader, fcntl.LOCK_SH)
            writer = pool.submit(update_market, root, date(2026, 8, 11),
                                 lambda: nullcontext((provider, provider, None)), progress=progress)
            assert waiting.wait(timeout=20), "Publisher did not reach old-version cleanup"
            published = read_current(root)
            assert published["data_ref"] != first["data_ref"]
            assert manifest.read_bytes() == original
            old_digest = prior["generation_sha256"]
            assert store.validate_generation(old_digest).manifest_sha256 == old_digest
            assert not writer.done()
            with ExitStack() as attempt:
                with locked_market_directory(root, shared=True):
                    current_file = root / "versions" / (published["data_ref"] + ".json")
                    new_reader = attempt.enter_context(current_file.open("rb"))
                    fcntl.flock(new_reader, fcntl.LOCK_SH)
                fcntl.flock(old_reader, fcntl.LOCK_UN)
                second = writer.result(timeout=10)
    assert second["outcome"] == "published" and second["published_through"] == "2026-08-11"
    assert read_current(root)["data_ref"] == second["data_ref"]
    assert not manifest.exists()
    assert not (root / "settlement" / (prior["generation_sha256"] + ".json")).exists()
    with pytest.raises(SystemExit):
        run(update, "2026-08-05")
    assert "precedes the published release" in capsys.readouterr().err

    # Replay exactly the same facts in the new overlap window for the same last session.
    current = root / "versions" / (second["data_ref"] + ".json")
    sessions = json.loads(current.read_bytes())["research_sessions"]
    assert sessions[:len(old_sessions)] == old_sessions
    current_parquet = set((root / "objects").rglob("*.parquet"))
    assert old_parquet - current_parquet and old_parquet & current_parquet
    assert list(receipts.glob("*/price/*/*.json"))
    store = MountedGenerationStore(root)
    store.validate_generation(read_current(root)["generation_sha256"])
    update["request_start"] = sessions[-20]
    start = update["request_start"].replace("-", "")
    for key, rows in update["snapshot"].items():
        update["snapshot"][key] = [
            row for row in rows if row.get("trade_date", row.get("cal_date", start)) >= start
        ]
    before_retry = history.read_bytes()
    complete_files = {path for path in root.rglob("*") if path.is_file()}
    manifest.write_bytes(original)  # Simulate interruption after the switch, before deletion.
    abandoned = next(iter(current_parquet)).parent / (".candidate-" + "a" * 24)
    abandoned.write_bytes(b"unfinished parquet")
    assert run(update, "2026-08-11") == {**second, "outcome": "no_change"}
    assert {path for path in root.rglob("*") if path.is_file()} == complete_files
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
    # that correction, but only the corrected release remains on the mount.
    update["snapshot"]["daily_basic"][-1]["pe"] = "42"
    replay.write_text(json.dumps(update))

    def fail_cleanup(*_args, **_kwargs):
        raise OSError("Interrupted cleanup")

    with monkeypatch.context() as patch:
        patch.setattr(market_publication, "reclaim_market_files", fail_cleanup)
        with pytest.raises(SystemExit) as failure:
            run(update, "2026-08-11")
    assert failure.value.code == 3
    pending = json.loads(capsys.readouterr().err.splitlines()[-1])
    assert pending["outcome"] == "published" and pending["cleanup"] == "pending"
    assert pending["data_ref"] == read_current(root)["data_ref"] != second["data_ref"]
    assert current.is_file()
    published = root / "versions" / (pending["data_ref"] + ".json")
    valid_bytes = published.read_bytes()
    published.write_bytes(b"{}")
    with pytest.raises(SystemExit) as failure:
        run(update, "2026-08-11")
    assert failure.value.code == 3
    assert current.is_file()
    published.write_bytes(valid_bytes)
    assert run(update, "2026-08-11")["outcome"] == "no_change"
    assert not current.exists()
    update["snapshot"]["daily_basic"][-1]["pe"] = "43"
    replay.write_text(json.dumps(update))

    def repeat(_):
        src = ReplayTushareProvider(replay)
        return update_market(root, date(2026, 8, 11), lambda: nullcontext((src, src, None)))

    with ThreadPoolExecutor(max_workers=2) as pool:
        corrected = list(pool.map(repeat, range(2)))
    assert sorted(row["outcome"] for row in corrected) == ["no_change", "published"]
    assert corrected[0]["data_ref"] == corrected[1]["data_ref"] != second["data_ref"]
    assert read_current(root)["data_ref"] == corrected[0]["data_ref"]
    assert [file.stem for file in (root / "versions").glob("*.json")] == [corrected[0]["data_ref"]]
    assert source_archive.read_bytes() == b"supplier original"


def test_update_preserves_unregistered_source_files(tmp_path, monkeypatch, capsys):
    original = tmp_path / "financial" / "raw.json"
    original.parent.mkdir()
    original.write_bytes(b"existing source")
    monkeypatch.setenv("THESISTRACE_DATA_MOUNT", str(tmp_path))
    with pytest.raises(SystemExit):
        market.main(["update", "--through", "2026-08-05"])
    assert "Retained market data" in capsys.readouterr().err
    assert original.read_bytes() == b"existing source"
    assert not (tmp_path / CATALOG_FILE).exists()


def test_killed_reader_releases_its_manifest_without_waiting_for_a_lease(tmp_path):
    manifest = tmp_path / "versions/D1.json"
    manifest.parent.mkdir()
    manifest.write_text("{}")
    waiting = Event()

    def drain():
        with locked_version_file(tmp_path, "D1", exclusive=True, on_wait=lambda _: waiting.set()):
            return True

    reader = (
        "import fcntl, signal, sys\n"
        "with open(sys.argv[1], 'rb') as manifest:\n"
        "    fcntl.flock(manifest, fcntl.LOCK_SH)\n"
        "    print('reading', flush=True)\n"
        "    signal.pause()\n"
    )
    with ThreadPoolExecutor(max_workers=1) as pool, subprocess.Popen(
        [sys.executable, "-c", reader, str(manifest)], stdout=subprocess.PIPE,
    ) as worker:
        try:
            assert select.select([worker.stdout], [], [], 10)[0]
            assert worker.stdout.readline() == b"reading\n"
            cleanup = pool.submit(drain)
            assert waiting.wait(10)
        finally:
            worker.kill()
        assert cleanup.result(timeout=10)


def test_old_collector_cannot_remove_market_versions(tmp_path, monkeypatch, capsys):
    root = tmp_path / "mount"
    root.mkdir()
    (root / CATALOG_FILE).write_text('{"current":null}')
    monkeypatch.setenv("THESISTRACE_DATA_MOUNT", str(root))
    monkeypatch.setenv("THESISTRACE_DATABASE_URL", "unused")
    with pytest.raises(SystemExit):
        data_operator.main(["collect", "--idempotency-key", "old-collection"])
    assert json.loads(capsys.readouterr().err)["code"] == "MARKET_MOUNT_OWNED_BY_PUBLISHER"
