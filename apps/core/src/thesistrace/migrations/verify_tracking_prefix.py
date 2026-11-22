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
from thesistrace.research_kernel.numeric import holding_units_after_fill
from thesistrace.research_run.execution import ResearchExecutionRequest
from thesistrace.research_run.service import ResearchRunService
from thesistrace.research_run.versions import ResearchReferences

from .archived_lots import FillQuantities


def _comparable_boundary(key, value):
    copied = deepcopy(value)
    if key == "pending_target" and copied:
        copied.pop("contract_checksum", None)
    if key == "decision_state" and copied["mode"] == "framework":
        copied.pop("contract_checksum", None)
        if copied.get("retained_proposal"):
            copied["retained_proposal"].pop("contract_checksum", None)
        if "selection" in copied:
            copied["selection"].pop("contract_checksum", None)
        elif copied.get("selection_interval") is not None:
            state = copied["module_states"]["portfolio_construction"]
            state["selection"].pop("contract_checksum", None)
    return copied


def verify_terminal_state(replayed, published, source_lots, target_lots):
    # Accept a distinct signed quantity only when we can reproduce it from the original
    # parent-order arithmetic. The target engine's continuation is never rounded here.
    for key in ("positions", "pending_target", "decision_state"):
        actual = _comparable_boundary(key, replayed[key])
        signed = _comparable_boundary(key, published[key])
        if key == "positions" and len(actual) == len(signed):
            if len(actual) != len(target_lots.holdings) or len(signed) != len(source_lots.holdings):
                raise ValueError(f"Published positions differs at {published['session']}")
            for current, old in zip(actual, signed, strict=True):
                asset, shares = current["instrument_id"], current["execution_shares"]
                original = source_lots.position_units(asset, shares)
                new = target_lots.position_units(asset, shares)
                if original != old["adjusted_units"] or new != current["adjusted_units"]:
                    raise ValueError(f"Published positions differs at {published['session']}")
                current["adjusted_units"] = original
        if key == "decision_state" and source_lots.builtin_take_profit:
            current_cycles = (
                actual.get("module_states", {})
                .get("risk_management", {})
                .get("take_profit_cycles", {})
            )
            old_cycles = (
                signed.get("module_states", {})
                .get("risk_management", {})
                .get("take_profit_cycles", {})
            )
            if (
                current_cycles.keys() != target_lots.cycles.keys()
                or old_cycles.keys() != source_lots.cycles.keys()
            ):
                raise ValueError(f"Published {key} differs at {published['session']}")
            for asset in current_cycles.keys() & old_cycles.keys():
                for field, original in source_lots.cycles[asset].items():
                    if (
                        original != old_cycles[asset][field]
                        or target_lots.cycles[asset][field] != current_cycles[asset][field]
                    ):
                        raise ValueError(f"Published {key} differs at {published['session']}")
                    current_cycles[asset][field] = original
        if actual != signed:
            raise ValueError(f"Published {key} differs at {published['session']}")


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
        self, track_id, owner, public, target, terminal, expected, previous, previous_record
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
        risk = immutable.strategy.get("modules", {}).get("risk_management")
        builtin = (
            isinstance(risk, dict)
            and risk.get("kind") == "builtin_risk/v1"
            and bool(risk.get("take_profit_tiers"))
        )
        source_lots = FillQuantities(
            previous_record["terminal_strategy_state"] if previous_record else None,
            builtin_take_profit=builtin,
        )
        target_lots = FillQuantities(
            previous["continuation"]["strategy_state"] if previous else None,
            builtin_take_profit=builtin,
            units_after_fill=holding_units_after_fill,
        )
        execution = self.worker.executor.execute(
            ResearchExecutionRequest(
                track_id,
                job["id"],
                generation,
                immutable,
                forward_continuation={
                    "state": previous["continuation"],
                    "data_generation_id": previous_record["data_generation_id"],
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
            if (
                previous
                and target_lots.holdings
                and previous_record["data_generation_id"] != generation
            ):
                target_lots.convert_basis(
                    compiled.snapshot.position_scale_changes(
                        previous_record["data_generation_id"],
                        previous_record["boundary_session"].isoformat(),
                        set(target_lots.holdings),
                    )
                )
            while True:
                chunk = execution.chunk
                source_lots.observe(chunk["strategy_events"])
                target_lots.observe(chunk["strategy_events"])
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
            verify_terminal_state(restored, terminal, source_lots, target_lots)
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
