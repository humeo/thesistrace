"""Stage the original research report pages and account evidence from a restored 0018 source."""

import hashlib
from bisect import bisect_right
from datetime import date
from pathlib import Path
from tempfile import NamedTemporaryFile

from thesistrace.data.exchange_calendar import exchange_sessions
from thesistrace.publication.serialization import canonical_json_bytes
from thesistrace.research_kernel.research_chunks import validated_research_continuation
from thesistrace.research_run.cloud_table import stage_table
from thesistrace.research_run.reports import EvidenceQuery, ResultQuery


class BackupObjects:
    """Write an immutable migration package; index both content and the R2 single-part ETag."""

    def __init__(self, root):
        self.root = Path(root)
        self.inventory = {}

    def write(self, key, value):
        dest = self.root / key
        if Path(key).is_absolute() or ".." in Path(key).parts:
            raise ValueError("Invalid retained object key")
        dest.parent.mkdir(exist_ok=True, parents=True)
        sha = hashlib.sha256()
        etag = hashlib.md5(usedforsecurity=False)
        size = 0
        with NamedTemporaryFile(dir=dest.parent, delete=False) as out:
            temporary = Path(out.name)
            try:
                if hasattr(value, "read"):
                    chunks = iter(lambda: value.read(1 << 20), b"")
                else:
                    chunks = [value if isinstance(value, bytes) else canonical_json_bytes(value)]
                for chunk in chunks:
                    out.write(chunk)
                    sha.update(chunk)
                    etag.update(chunk)
                    size += len(chunk)
                out.flush()
                receipt = {"bytes": size, "etag": etag.hexdigest(), "sha256": sha.hexdigest()}
                if key in self.inventory and self.inventory[key] != receipt:
                    raise ValueError(f"Conflicting retained object {key}")
                temporary.replace(dest)
                self.inventory[key] = receipt
                return receipt
            finally:
                temporary.unlink(missing_ok=True)


def rows(results, actor, report, descriptor, start):
    """The old reader returns cumulative forward rows. Each new publication owns one segment."""
    ref, name = report["result_ref"], descriptor["name"]
    query = {"limit": 100, "select": [col["name"] for col in descriptor["columns"]]}
    if start and name in {"input_versions", "portfolio_daily_account"}:
        query["where"] = {"session": {"gte": start}}
    if descriptor["kind"] == "evidence":
        factory = EvidenceQuery
        query["evidence_ref"] = descriptor["evidence_ref"]
    else:
        factory = ResultQuery
        query.update(result_ref=ref, table=name)
    while True:
        page = results.read(actor, factory(**query), renew_detail=False).root
        if page["result_ref"] != ref or page["table"] != name:
            raise ValueError(f"Retained rows do not belong to {ref}/{name}")
        if query.get("evidence_ref") and page["availability"] != "available":
            raise ValueError(f"Evidence expired during capture: {ref}/{name}")
        for row in page["rows"]:
            yield {**row["values"], "source_evidence": row.get("evidence_ref")}
        cursor = page["next_cursor"]
        if not cursor:
            break
        if query.get("cursor") == cursor:
            raise ValueError("Source did not advance the result cursor")
        query["cursor"] = cursor


def export_report(results, actor, ref, owner, generation, write, *, checkpoint=None, start=None):
    report = results.read(actor, ResultQuery(result_ref=ref)).root
    if report["result_ref"] != ref or report["owner"] != owner:
        raise ValueError(f"Source report ownership differs: {ref}")
    prefix = f"retained/pg0018/{actor.researcher_id}/{ref}/"
    keys, files, evidence = {}, {}, []
    for table in report["tables"]:
        name = table["name"]
        key = prefix + name + ".json"
        status = table.get("availability", "available")
        if table["kind"] == "evidence":
            # The target derives expired from the original deadline, even if old rows are gone.
            stored = "available" if status == "expired" else status
            if status == "expired" and not table.get("expires_at"):
                raise ValueError(f"Expired evidence has no source deadline: {ref}/{name}")
            evidence.append(
                {
                    "evidence_ref": table["evidence_ref"],
                    "result_ref": ref,
                    "table_name": name,
                    "availability": stored,
                    "expires_at": table.get("expires_at"),
                    "object_key": None if stored == "not_recorded" else key,
                    "purged_at": table.get("expires_at") if status == "expired" else None,
                }
            )
            table["availability"] = stored
        if status == "not_recorded":
            continue
        keys[name] = key
        if status != "expired":
            files[name] = stage_table(
                key,
                ref,
                table,
                rows(results, actor, report, table, start),
                report["coverage"],
                write,
                ordered=True,
            )
    packet = {"manifest": report, "table_files": keys, "files": files}
    if account := report.get("account_snapshot"):
        original, positions, data_ref = results.account(actor, account["account_ref"])
        if (
            data_ref != report["data_ref"]
            or dict(original, account_ref=account["account_ref"]) != account
        ):
            raise ValueError(f"Source closing account differs: {ref}")
        calendar = exchange_sessions()
        i = bisect_right(calendar, date.fromisoformat(account["as_of"][:10]))
        key = prefix + "account.json"
        packet["account_file"] = {
            "key": key,
            "next_session": calendar[i].isoformat() if i < len(calendar) else None,
            **write(
                key,
                {
                    "account": account,
                    "positions": positions,
                    "generation_sha256": generation,
                    "data_ref": data_ref,
                },
            ),
        }
    if checkpoint:
        day, state, latest = checkpoint
        if report.get("last_valued_at", "")[:10] != day:
            raise ValueError(f"Published account and checkpoint dates differ: {ref}")
        saved = {
            "forward_test_id": owner["forward_test_id"],
            "result_ref": ref,
            "through_session": day,
            "generation_sha256": generation,
        }
        # Only the latest checkpoint can become the predecessor of new work. Preserve every
        # older report even when its source release never certified a continuation.
        if latest:
            required = {
                "closing_performance",
                "closing_nav",
                "return_baseline",
                "benchmark_baseline",
                "continuation",
            }
            if not required <= state.keys():
                raise ValueError(f"Latest tracking checkpoint has no certified continuation: {ref}")
            saved.update({key: state[key] for key in required - {"continuation"}})
            saved["continuation"] = validated_research_continuation(
                state["continuation"], research_kind="strategy_backtest"
            )
        else:
            saved["published_state"] = state
        key = prefix + "checkpoint.json"
        packet["checkpoint"] = {"key": key, **write(key, saved)}
    key = prefix + "manifest-" + hashlib.sha256(canonical_json_bytes(packet)).hexdigest() + ".json"
    write(key, packet)
    return {
        "result_ref": ref,
        "published_at": report["published_at"],
        "manifest_key": key,
        "owner": owner,
        "evidence": evidence,
        "checkpoint": packet.get("checkpoint"),
    }
