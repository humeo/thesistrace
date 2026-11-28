"""Operate the local, versioned market data mount."""

import argparse
import json
import os
import stat
import sys
from collections.abc import Callable
from contextlib import contextmanager
from datetime import date
from functools import partial
from pathlib import Path

from thesistrace.adapters.tushare_financial import TushareFinancialSource
from thesistrace.adapters.tushare_provider import HttpTushareTransport, TushareAdapter
from thesistrace.adapters.tushare_replay import ReplayTushareProvider
from thesistrace.data.financial_collection import (
    FinancialCapabilityReport,
    FinancialCollectionContract,
    FinancialCollectionError,
)
from thesistrace.entrypoints.market_publication import (
    MarketCleanupPending,
    MarketPreparationError,
    adopt_market,
    update_market,
)


def create_live_tushare_provider(
    *,
    rate_limit_events: dict[str, list[float]],
    bootstrap_checkpoint: Path | None,
    operational_progress: Callable[[dict[str, object]], None] | None,
    token: str | None = None,
) -> tuple[HttpTushareTransport, TushareAdapter]:
    transport = HttpTushareTransport(
        endpoint=os.environ.get("THESISTRACE_TUSHARE_ENDPOINT", "https://api.tushare.pro")
    )

    def progress(event: dict[str, object]) -> None:
        if event.get("event") == "rate_limited":
            api_name = str(event.get("api_name", ""))
            retry_seconds = event.get("retry_in_seconds")
            if isinstance(retry_seconds, (int, float)):
                rate_limit_events.setdefault(api_name, []).append(float(retry_seconds))
        if operational_progress is not None:
            operational_progress(event)

    try:
        provider = TushareAdapter(
            token=token or os.environ["THESISTRACE_TUSHARE_TOKEN"],
            transport=transport,
            progress=progress,
            bootstrap_checkpoint=bootstrap_checkpoint,
        )
    except Exception:
        transport.close()
        raise
    return transport, provider


def read_capability_report(path: Path) -> FinancialCapabilityReport:
    flags = os.O_RDONLY | os.O_NONBLOCK | getattr(os, "O_NOFOLLOW", 0)
    try:
        descriptor = os.open(path, flags)
        try:
            metadata = os.fstat(descriptor)
            if not stat.S_ISREG(metadata.st_mode) or metadata.st_size > 1024 * 1024:
                raise ValueError
            content = bytearray()
            while chunk := os.read(descriptor, min(64 * 1024, 1024 * 1024 + 1 - len(content))):
                content.extend(chunk)
                if len(content) > 1024 * 1024:
                    raise ValueError
            if len(content) != metadata.st_size:
                raise ValueError
        finally:
            os.close(descriptor)
        value = json.loads(content)
        if not isinstance(value, dict):
            raise ValueError
        return FinancialCapabilityReport.from_descriptor(value)
    except (OSError, UnicodeDecodeError, ValueError, json.JSONDecodeError) as error:
        raise FinancialCollectionError("INVALID_FINANCIAL_CAPABILITY_REPORT") from error


def _live_token() -> str:
    raw_value = os.environ.get("THESISTRACE_TUSHARE_TOKEN", "")
    value = raw_value.strip()
    lowered = value.lower()
    invalid = (
        raw_value != value
        or not 8 <= len(value) <= 512
        or any(character.isspace() for character in value)
        or lowered.startswith(("test-", "development-", "placeholder"))
        or lowered in {"changeme", "dummy", "example", "tushare-test-token"}
        or (value.startswith("<") and value.endswith(">"))
    )
    if invalid:
        raise ValueError("TUSHARE_TOKEN_INVALID")
    return value


@contextmanager
def _update_sources(replay, capability_report):
    contract = (
        FinancialCollectionContract.from_capability(read_capability_report(capability_report))
        if capability_report else None
    )
    if replay:
        recorded = ReplayTushareProvider(replay)
        yield recorded, recorded, contract
        return
    transport, provider = create_live_tushare_provider(
        rate_limit_events={}, bootstrap_checkpoint=None, operational_progress=None,
        token=_live_token(),
    )
    try:
        yield provider, TushareFinancialSource(provider), contract
    finally:
        transport.close()


def main(arguments: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    update = commands.add_parser("update", help="Publish through a completed market date")
    update.add_argument("--through", type=date.fromisoformat, required=True)
    update.add_argument("--replay", type=Path)
    update.add_argument("--capability-report", type=Path)
    adopt = commands.add_parser("adopt", help="Verify and adopt a retained release")
    adopt.add_argument("--data-ref", required=True)
    args = parser.parse_args(arguments)

    def progress(event):
        print(json.dumps(event), file=sys.stderr, flush=True)

    try:
        root = Path(os.environ["THESISTRACE_DATA_MOUNT"])
        if args.command == "adopt":
            receipt = adopt_market(root, args.data_ref, progress=progress)
        else:
            sources = partial(_update_sources, args.replay, args.capability_report)
            receipt = update_market(root, args.through, sources, progress=progress)
    except MarketCleanupPending as error:
        print(json.dumps({**error.receipt, "cleanup": "pending", "error": str(error)}),
              file=sys.stderr, flush=True)
        raise SystemExit(3) from None
    except (KeyError, OSError, RuntimeError, ValueError) as error:
        failure = {"outcome": "failed", "error": str(error)}
        if args.command == "update":
            failure["requested_through"] = args.through.isoformat()
        if isinstance(error, MarketPreparationError):
            failure["phase"] = error.phase
        print(json.dumps(failure), file=sys.stderr)
        raise SystemExit(2) from None
    print(json.dumps(receipt))


if __name__ == "__main__":
    main()
