"""Translate verified admission receipts while the original request is still available."""

import json
import subprocess
from copy import deepcopy
from hashlib import sha256
from pathlib import Path

from pydantic import TypeAdapter

from thesistrace.publication.serialization import canonical_json_bytes
from thesistrace.research_authoring.batches import BatchCommand, member_command
from thesistrace.research_authoring.experiments import ExperimentCommand, _request_fingerprint
from thesistrace.research_authoring.forward import StartForward
from thesistrace.research_contract import canonical_json_numbers
from thesistrace.research_run.models import ResearchRunSubmissionCommand
from thesistrace.research_run.service import _admission_fingerprint


def source_hash(op, raw):
    if op == "run_experiment":
        return _request_fingerprint(ExperimentCommand.model_validate(raw))
    if op == "submit_research_batch":
        cmd = BatchCommand.model_validate(raw)
        values = [
            [m["item_key"], _request_fingerprint(member_command(cmd.scope, m))] for m in cmd.items
        ]
        intent = [cmd.batch_kind, cmd.scope["universe_ref"], values]
    elif op == "start_forward_test":
        cmd = StartForward.model_validate(raw)
        intent = [
            None,
            canonical_json_numbers(
                cmd.model_dump(mode="json", exclude={"request_id"}, exclude_unset=True)
            ),
        ]
    elif op in {"refresh_forward_test", "stop_forward_test"}:
        fields = {k: v for k, v in raw.items() if k != "request_id"}
        if op == "refresh_forward_test" and fields.get("selected_ids") is not None:
            fields["selected_ids"] = sorted(fields["selected_ids"])
        intent = [raw["id"], canonical_json_numbers(fields)]
    else:
        raise ValueError("Unknown original admission operation")
    return sha256(canonical_json_bytes(intent)).hexdigest()


def tracking_requests(detail, key):
    plan = detail["plan"]
    candidates = [plan, {"plan_ref": detail["plan_ref"]}]
    policy = plan["task"]["strategy"]["policy"]
    if policy["kind"] in {"top_k_equal_weight", "framework"}:
        inline = deepcopy(plan)
        terms = inline["task"]["strategy"]["policy"]
        signals = detail["resolved_signals"]
        if terms["kind"] == "top_k_equal_weight":
            terms["score"] = signals["selection"]["definition"]
        else:
            terms["signals"] = {name: value["definition"] for name, value in signals.items()}
        candidates.append(inline)
    for p in candidates:
        for candidate in (p, deepcopy(p)):
            if candidate is not p:
                if (
                    "task" not in candidate
                    or candidate["task"]["strategy"]["execution"].pop("unfilled", None)
                    != "cancel_remainder"
                ):
                    continue
            yield {
                "plan": candidate,
                "initial_state": detail["initial_state"],
                "data_source_ref": detail["data_source_ref"],
                "request_id": key,
            }


def translate(doc, supplied, root):
    originals = {}
    for entry in supplied:
        key = (entry["owner"], entry["operation"], entry["arguments"]["request_id"])
        if key in originals:
            raise ValueError("Duplicate original command: " + key[2])
        originals[key] = entry["arguments"]
    verified = []
    destinations = []

    def admit(
        owner,
        op,
        id_,
        record,
        key,
        source_field,
        target_field,
        candidates=(),
        *,
        proof_required=True,
    ):
        if not key:
            return
        raw = originals.get((owner, op, key))
        if raw:
            candidates = (raw,)
        elif not proof_required:
            record[target_field] = record[source_field]
            return
        for candidate in candidates:
            if source_hash(op, candidate) == record[source_field]:
                verified.append({"operation": op, "args": candidate})
                destinations.append((record, target_field))
                return
        doc["needs_review"].append(
            {
                "kind": op,
                "id": id_,
                "request_id": key,
                "reason": "Supply the original admission arguments matching this source receipt",
            }
        )

    def retired(item, identifier, fingerprint):
        key = item["request_id"]
        original = originals.get((item["owner"], "research-runs.admit/v1", key))
        if not key or (original is None and not item.get("archived_header_ref")):
            return False
        if original is not None:
            command = TypeAdapter(ResearchRunSubmissionCommand).validate_python(original)
            if _admission_fingerprint(command) != fingerprint:
                doc["needs_review"].append(
                    {
                        "kind": "research-runs.admit/v1",
                        "id": identifier,
                        "request_id": key,
                        "reason": "Original v1 admission fingerprint differs",
                    }
                )
                return True
        # The historical command reserves its key, including after deletion. A v2 intent
        # using the same key must still conflict.
        doc["retired_admissions"].append(
            {
                "operation": "research-runs.admit/v1",
                "owner": item["owner"],
                "id": identifier,
                "request_id": key,
                "source_hash": fingerprint,
                "header_ref": item.get("archived_header_ref"),
            }
        )
        return True

    for item in doc["experiments"]:
        d = item["detail"]
        if retired(item, d["experiment_id"], item["request_hash"]):
            continue
        candidates = (
            [
                {
                    "plan": d["plan"],
                    "run": d["run"],
                    "folder_id": d["folder_id"],
                    "name": d["name"],
                    "hypothesis": d["hypothesis"],
                    "request_id": item["request_id"],
                }
            ]
            if item["request_id"]
            else []
        )
        admit(
            item["owner"],
            "run_experiment",
            d["experiment_id"],
            item,
            item["request_id"],
            "request_hash",
            "request_hash",
            candidates,
            proof_required=d["kind"] == "strategy_backtest",
        )
    for item in doc["archived_submissions"]:
        if retired(item, item["outcome"]["summary"]["id"], item["fingerprint"]):
            continue
        # A deleted strategy's original plan is not recoverable from its archived summary.
        admit(
            item["owner"],
            "run_experiment",
            item["outcome"]["summary"]["id"],
            item,
            item["request_id"],
            "fingerprint",
            "fingerprint",
            proof_required=True,
        )
    for item in doc["batches"]:
        admit(
            item["owner"],
            "submit_research_batch",
            item["id"],
            item,
            item["request_id"],
            "request_fingerprint",
            "request_fingerprint",
            proof_required=item["detail"]["batch_kind"] != "factor_evaluation",
        )
    for item in doc["tracks"]:
        for r in item["start_receipts"]:
            admit(
                item["owner"],
                "start_forward_test",
                item["detail"]["forward_test_id"],
                r,
                r["request_id"],
                "fingerprint",
                "target_hash",
                tracking_requests(item["detail"], r["request_id"]),
            )
    for item in doc["tombstones"]:
        if item["kind"] == "forward_test" and item.get("request_id"):
            admit(
                item["owner"],
                "start_forward_test",
                item["id"],
                item,
                item["request_id"],
                "fingerprint",
                "fingerprint",
            )
    for action in doc["forward_actions"]:
        op = (
            "refresh_forward_test"
            if action["operation"] == "forward_refresh"
            else "stop_forward_test"
        )
        id_ = action["outcome"]["forward_test_id"]
        args = {"request_id": action["request_id"], "id": id_}
        admit(
            action["owner"],
            op,
            id_,
            action,
            action["request_id"],
            "fingerprint",
            "target_hash",
            [args],
        )
    for track in doc["tracks"]:
        version = next(v for v in doc["versions"] if v["ref"] == track["catalog_data_ref"])
        manifest = json.loads((root / version["manifest_key"]).read_bytes())
        verified.append(
            {
                "operation": "tracking_dependencies",
                "args": {
                    "plan": track["detail"]["plan"],
                    "resolved": track["detail"]["resolved_signals"],
                    "manifest": manifest,
                },
            }
        )
        destinations.append((track, "dependencies"))
    if verified:
        script = (
            Path(__file__).resolve().parents[5] / "apps/web/scripts/retained-request-hashes.mjs"
        )
        result = subprocess.run(
            ["node", str(script)],
            input=canonical_json_bytes(verified),
            stdout=subprocess.PIPE,
            check=True,
        )
        for (record, field), digest in zip(destinations, json.loads(result.stdout), strict=True):
            record[field] = digest
