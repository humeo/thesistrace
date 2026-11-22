"""Verify account boundaries by replaying retained inputs with the target engine."""

from copy import deepcopy
from decimal import Decimal

from thesistrace.alpha_language import alpha_language
from thesistrace.data.admission import DatasetAdmissionService
from thesistrace.research_access import ResearchActor
from thesistrace.research_authoring.experiments import ResearchExperiments
from thesistrace.research_authoring.forward_worker import ForwardWorker
from thesistrace.research_authoring.plans import (
    CompleteValidation,
    PlanRequest,
    ResearchPlans,
    signal_locations,
)
from thesistrace.research_run.execution import ResearchExecutionRequest
from thesistrace.research_run.service import ResearchRunService
from thesistrace.research_run.versions import ResearchReferences


def without_contract_hashes(value):
    if isinstance(value, dict):
        return {k: without_contract_hashes(v) for k, v in value.items() if k != "contract_checksum"}
    if isinstance(value, list):
        return [without_contract_hashes(v) for v in value]
    return value


class PrefixVerification:
    def __init__(self, db, publication, settings):
        self.capacity = settings.tracking_execution_memory_bytes
        snapshots = DatasetAdmissionService(db, settings.data_mount, settings.benchmark_mount)
        runs = ResearchRunService(
            db,
            compile_formula=alpha_language.compile,
            max_chunk_sessions=settings.research_max_chunk_sessions,
        )
        self.rules = {}
        references = ResearchReferences(db)

        def find_rule(actor, kind, ref, *, tx=None):
            if kind in {"cost", "module"}:
                return self.rules.get(ref)
            return references.find_definition(actor, kind, ref, tx=tx)

        self.plans = ResearchPlans(snapshots, find_rule, None)
        experiments = ResearchExperiments(runs, self.plans, None, references)
        self.worker = ForwardWorker(
            db, experiments, runs, publication, settings.data_mount, self.capacity
        )

    def interval(
        self, track_id, owner, public, target, terminal, expected, previous, previous_generation
    ):
        self.rules = public["resolved_rules"]
        plan = deepcopy(public["plan"])
        for name, parent, key, _ in signal_locations(plan["task"]):
            parent[key] = public["resolved_signals"][name]["definition"]
        run = {
            "period": {
                "decision_from": target["from_session"],
                "decision_to": target["through_session"],
            },
            "data_ref": target["data_ref"],
            "initial_state": public["calculation_initial_state"],
        }
        compiled = self.plans.compile(
            ResearchActor.owner(owner),
            PlanRequest(plan=plan, context={"mode": "historical", "run": run}),
        )
        preview = compiled.preview.root
        if not isinstance(preview, CompleteValidation):
            raise ValueError(preview.issues[0].message)
        public.update(
            field_lookbacks=compiled.field_lookbacks,
            warmup_sessions=preview.warmup_sessions,
            dependencies=[d.model_dump(mode="json") for d in preview.dependencies],
        )
        generation = compiled.snapshot.generation_manifest_sha256
        job = {
            "id": "verify_prefix",
            "planning_data_generation_id": generation,
            "provenance": {"target": target},
        }
        immutable = self.worker.prepare_interval(
            {"id": track_id, "researcher_id": owner, "origin": public}, job, self.capacity
        )
        execution = self.worker.executor.execute(
            ResearchExecutionRequest(
                track_id,
                job["id"],
                generation,
                immutable,
                forward_continuation={
                    "state": previous["continuation"],
                    "data_generation_id": previous_generation,
                }
                if previous
                else None,
            ),
            cancel_requested=lambda: False,
            emit=lambda _: None,
        )
        peak = Decimal(previous["closing_performance"]["peak"] if previous else terminal["net_nav"])
        drawdown = Decimal(previous["closing_performance"]["drawdown"] if previous else 0)
        seen = set()
        try:
            while True:
                chunk = execution.chunk
                for row in chunk["strategy_daily_observations"]:
                    day = row["session"]
                    if day not in expected:
                        if previous:
                            raise ValueError("Unexpected replay date " + day)
                        continue
                    source = expected[day]
                    closing = Decimal(row["net_nav"])
                    if (
                        closing != Decimal(source["close_risk_nav_cny"])
                        or Decimal(row["net_cash"]) != Decimal(source["net_cash"])
                        or row["holdings_count"] != source["holdings_count"]
                    ):
                        raise ValueError(
                            "Cannot verify frozen closing equity, cash or holdings on " + day
                        )
                    if previous is None and closing != Decimal(terminal["net_nav"]):
                        raise ValueError(
                            "Original tracking account baseline differs from the closing equity on "
                            + day
                        )
                    seen.add(day)
                    peak = max(peak, closing)
                    drawdown = max(drawdown, 1 - closing / peak)
                if chunk["final"]:
                    break
                execution.advance(cancel_requested=lambda: False)
            restored = chunk["final_values"]["terminal_strategy_state"]
            for key in ("positions", "pending_target", "decision_state"):
                if without_contract_hashes(restored[key]) != without_contract_hashes(terminal[key]):
                    raise ValueError(f"Published {key} differs at {terminal['session']}")
            if seen != expected.keys():
                raise ValueError("Replay does not cover every published day")
            inception = public["initial_strategy_state"]["session"]
            if previous:
                benchmark = previous["benchmark_baseline"]
            else:
                levels = compiled.snapshot.benchmark_closes(inception, inception)
                level = levels.get(inception)
                benchmark = {
                    "id": "csi300-price-index-close",
                    "as_of": inception + "T15:00:00+08:00",
                    "level": float(level) if level is not None else None,
                    "reason": None if level is not None else "benchmark_close_unavailable",
                }
            state = {
                "continuation": chunk["continuation"],
                "closing_nav": restored["net_nav"],
                "closing_performance": {"peak": str(peak), "drawdown": str(drawdown)},
                "benchmark_baseline": benchmark,
                "return_baseline": previous["return_baseline"]
                if previous
                else {
                    "as_of": terminal["session"] + "T15:00:00+08:00",
                    "net_asset_value": format(Decimal(terminal["net_nav"]), ".2f"),
                },
            }
            execution.acknowledge(cancel_requested=lambda: False)
            return state
        finally:
            execution.close()
