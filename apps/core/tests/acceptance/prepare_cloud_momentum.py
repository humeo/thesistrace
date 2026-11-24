"""Write the existing 30-stock acceptance market as a private immutable generation."""

import json
import sys
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path

from test_momentum_research import momentum_market
from test_research_plans import momentum

from thesistrace.alpha_language import alpha_language
from thesistrace.benchmark.snapshot import (
    BENCHMARK_START_SESSION,
    BenchmarkLevel,
    encode_benchmark_snapshot,
)
from thesistrace.data.cloud_publication import stage_dataset
from thesistrace.data.generation_store import MountedGenerationStore

if __name__ == "__main__":
    output = Path(sys.argv[1])
    mount = output / "data"
    mount.mkdir()
    store = MountedGenerationStore(mount)
    market = momentum_market()
    if "benchmark" in sys.argv[3:]:
        market["first_trades"] = [{
            "session": "2025-09-02",
            "instrument_id": "equity:000001.SZ",
            "first_trade_at": "2025-09-02T10:30:00+08:00",
        }]
    if "rotation" in sys.argv[3:]:
        from test_rebalance_settlement import rotation_market

        market = rotation_market("stage", False)
    generation = store.materialize(
        market,
        prepared_at=datetime(2025, 10, 1, tzinfo=UTC),
        source_name="acceptance",
        source_lineage={"scenario": "20-day momentum"},
    )

    def put(key, content, _sha256):
        path = output / "upload" / key
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)
        if key.startswith(("data/versions/", "data/benchmarks/")):
            local = mount / key.removeprefix("data/")
            local.parent.mkdir(parents=True, exist_ok=True)
            local.write_bytes(content)

    benchmark = None
    if "benchmark" in sys.argv[3:]:
        sessions = store.open_admission(generation.manifest_sha256).research_calendar
        levels = [BenchmarkLevel(BENCHMARK_START_SESSION, "100", "100")]
        levels.extend(BenchmarkLevel(day, "99", str(80 + i)) for i, day in enumerate(sessions))
        benchmark = encode_benchmark_snapshot(
            levels, published_at=datetime(2025, 10, 1, tzinfo=UTC)
        )
    receipt = stage_dataset(
        store, generation.manifest_sha256, benchmark, sys.argv[2], put, lambda: None
    )
    (output / "release-receipt.json").write_text(json.dumps(receipt))
    if "missing-close" in sys.argv[3:]:
        from test_account_handover import _suspend_first_stock

        missing_day = "2025-09-02"
        _suspend_first_stock(market, missing_day)
        market["first_trades"] = []
        for state in market["trading_states"]:
            if state["session"] == missing_day and state["instrument_id"] == "equity:000001.SZ":
                state["state"] = "data_unavailable"
    if "reprice" in sys.argv[3:]:
        first, second = market["prices"][0], market["prices"][30]
        for field in ("open", "high", "low", "close"):
            first[field + "_raw"] = "9.0000"
            first[field + "_adj"] = "9.00000000"
        first["pre_close_raw"] = second["pre_close_raw"] = "9.0000"
        delta = Decimal(second["close_raw"]) - 9
        second.update(change_raw=f"{delta:.4f}", pct_change_raw=f"{delta / 9 * 100:.6f}")
    if {"missing-close", "reprice"}.intersection(sys.argv[3:]):
        revised = store.materialize(
            market, prepared_at=datetime(2025, 10, 2, tzinfo=UTC),
            source_name="acceptance", source_lineage={"scenario": "revised market"},
        )
        revised_release = stage_dataset(
            store,
            revised.manifest_sha256,
            benchmark,
            "revision",
            put,
            lambda: None,
        )
        (output / "revision.json").write_text(json.dumps(revised_release))
    if "basis-gap" in sys.argv[3:]:
        from test_account_handover import _suspend_first_stock

        day = "2025-09-02"
        _suspend_first_stock(market, day)
        market["first_trades"] = []
        for state in market["trading_states"]:
            if state["session"] == day and state["instrument_id"] == "equity:000001.SZ":
                state["state"] = "data_unavailable"
        missing = store.materialize(
            market,
            prepared_at=datetime(2025, 10, 3, tzinfo=UTC),
            source_name="acceptance",
            source_lineage={"scenario": "missing adjustment basis"},
        )
        release = stage_dataset(
            store, missing.manifest_sha256, benchmark, "basis-gap", put, lambda: None
        )
        (output / "basis-gap.json").write_text(json.dumps(release))
    version = receipt["data_ref"]
    admission = json.loads(
        (output / "upload" / "data" / "versions" / f"{version}.json").read_bytes()
    )
    request = momentum(admission["catalog_ref"], version, admission["research_sessions"])
    request["plan"]["task"]["metrics"] = ["mean_daily_rank_ic"]
    command = {
        "request_id": "real-momentum",
        "plan": request["plan"],
        "run": {**request["context"]["run"], "evidence_level": "standard"},
    }
    (output / "request.json").write_text(json.dumps(command))
    sources = (
        "pct_change(close,20)",
        "ｃｌｏｓｅ",
        "(" * 201 + "close" + ")" * 201,
        "pct_change(close,0x14)",
        "pct_change(close,020)",
        "close + 1_000",
        "close + 1__0",
        "close + 2.",
        "close + 2.e-3",
        "close + .5",
        "close + 0x_FF",
        "close + 01",
        " pct_change(close,20)",
        "close,",
        "close, close",
        "(pct_change)(close,20)",
    )
    parity = {source: alpha_language.diagnose(source).valid for source in sources}
    (output / "formula-parity.json").write_text(json.dumps(parity))
