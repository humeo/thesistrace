"""Write the existing 30-stock acceptance market as a private immutable generation."""

import json
import sys
from datetime import UTC, datetime
from pathlib import Path

from test_momentum_research import momentum_market
from test_research_plans import momentum

from thesistrace.alpha_language import alpha_language
from thesistrace.data.cloud_publication import stage_dataset
from thesistrace.data.generation_store import MountedGenerationStore

if __name__ == "__main__":
    output = Path(sys.argv[1])
    mount = output / "data"
    mount.mkdir()
    store = MountedGenerationStore(mount)
    generation = store.materialize(
        momentum_market(),
        prepared_at=datetime(2025, 10, 1, tzinfo=UTC),
        source_name="acceptance",
        source_lineage={"scenario": "20-day momentum"},
    )

    def put(key, content, _sha256):
        path = output / "upload" / key
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)

    receipt = stage_dataset(store, generation.manifest_sha256, None, sys.argv[2], put, lambda: None)
    (output / "release-receipt.json").write_text(json.dumps(receipt))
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
