"""Resolve and compile precisely the research facts shared by preview and admission."""

from __future__ import annotations

from bisect import bisect_left, bisect_right
from collections.abc import Callable
from copy import deepcopy
from dataclasses import dataclass
from datetime import date, datetime, time
from decimal import Decimal, localcontext
from functools import cache
from hashlib import sha256
from typing import Literal
from zoneinfo import ZoneInfo

from jsonschema.exceptions import best_match
from psycopg import OperationalError
from psycopg_pool import PoolTimeout
from pydantic import BaseModel, ConfigDict, Field, RootModel, model_validator

from thesistrace.alpha_language import FormulaCompilationError, alpha_language
from thesistrace.alpha_language.requirements import expression_requirements
from thesistrace.data.admission import (
    DatasetAdmissionService,
    DatasetAdmissionSnapshot,
    DatasetWarmupUnavailable,
)
from thesistrace.data.dependencies import resolve_data_dependencies
from thesistrace.data.generation_store import GenerationStoreError, SettlementBasisUnavailable
from thesistrace.data.head_store import DatasetHeadError
from thesistrace.data.lifecycle import DataLifecycleError
from thesistrace.publication import PublicationNotFoundError, PublicationVerificationError
from thesistrace.publication.serialization import canonical_json_bytes
from thesistrace.research_access import ResearchActor
from thesistrace.research_authoring.catalog import (
    DATA_SOURCE,
    MARKET_RULES_REF,
    cost_models,
    definitions,
)
from thesistrace.research_authoring.programs import ProgramInputError, compile_program_policy
from thesistrace.research_contract import (
    canonical_json_numbers,
    partial_definition_validator,
    validate_tool_input,
)
from thesistrace.research_definition import RESEARCH_UNIVERSES
from thesistrace.research_errors import Issue, ResearchOperationError, Span, json_pointer
from thesistrace.research_kernel.numeric import (
    ACCOUNTING_CONTEXT,
    MAX_INITIAL_CASH_CNY,
    convert_price_basis,
)
from thesistrace.research_kernel.strategy_program_runtime import StrategyValidationUnavailable

_MARKET = ZoneInfo("Asia/Shanghai")
FindDefinition = Callable[..., dict | None]


class PlanRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    plan: dict
    context: dict

    @model_validator(mode="before")
    @classmethod
    def check_structure(cls, values):
        validate_tool_input("validate_plan", values)
        return canonical_json_numbers(values)


class InvalidPlan(BaseModel):
    valid: Literal[False] = False
    issues: list[Issue] = Field(min_length=1, max_length=100)


class DraftValidation(BaseModel):
    valid: Literal[True] = True
    scope: Literal["draft"] = "draft"
    issues: list[Issue] = Field(default_factory=list, max_length=0)


class PhaseDependencies(BaseModel):
    stage: Literal["signal", "label", "decision", "execution", "valuation"]
    fields: list[str]
    rule_refs: list[str]


class Estimate(BaseModel):
    sessions: int | None
    max_assets: int | None
    evidence_rows: int | None
    evidence_bytes: int | None = None


class CompleteValidation(BaseModel):
    valid: Literal[True] = True
    scope: Literal["complete"] = "complete"
    issues: list[Issue] = Field(default_factory=list, max_length=0)
    compile_hash: str
    dependencies: list[PhaseDependencies]
    warmup_sessions: int
    last_label_matures_at: datetime | None
    estimate: Estimate


class PlanValidation(RootModel[InvalidPlan | DraftValidation | CompleteValidation]):
    pass


@dataclass(frozen=True)
class CompiledResearch:
    preview: PlanValidation
    # Successful full compilation supplies precisely the normalized inputs
    # admission persists in the same transaction as its receipt.
    plan: dict | None = None
    context: dict | None = None
    resolved_signals: dict | None = None
    snapshot: DatasetAdmissionSnapshot | None = None
    observation: dict | None = None
    program_input: dict | None = None
    starting_portfolio: dict | None = None
    field_lookbacks: dict | None = None
    resolved_rules: dict | None = None


class PlanProblem(ValueError):
    def __init__(self, code: str, path: str, message: str, span: Span | None = None):
        self.issue = Issue(code=code, path=path, message=message, span=span)
        super().__init__(message)


def definition_ref(kind: str, value: dict) -> str:
    return f"{kind}_" + sha256(canonical_json_bytes(value)).hexdigest()


def _expression(source: object, path: str):
    if not isinstance(source, str):
        raise PlanProblem("TYPE_MISMATCH", path, "A signal expression must be a string")
    try:
        return alpha_language.compile(source)
    except FormulaCompilationError as error:
        diagnostic = error.diagnostics[0]
        start, end = diagnostic.range.start.offset, diagnostic.range.end.offset
        code = diagnostic.code
        if code == "UNKNOWN_IDENTIFIER":
            code = "UNKNOWN_OPERATOR" if source[end:].lstrip().startswith("(") else "UNKNOWN_FIELD"
        raise PlanProblem(code, path, diagnostic.message, Span(start=start, end=end)) from error


def _draft_signal(signal: object, path: str):
    if not isinstance(signal, dict):
        raise PlanProblem("TYPE_MISMATCH", path, "Expected a signal definition")
    for name in signal:
        if name not in {
            "expression",
            "universe_ref",
            "decision_at",
            "direction",
            "neutralization",
            "missing",
            "signal_ref",
        }:
            raise PlanProblem("UNKNOWN_FIELD", path + json_pointer([name]), "Unknown signal field")
    if "universe_ref" in signal and signal["universe_ref"] not in tuple(RESEARCH_UNIVERSES):
        raise PlanProblem("UNKNOWN_UNIVERSE", f"{path}/universe_ref", "Unknown universe")
    for key, allowed in (
        ("direction", ("higher_is_better",)),
        ("decision_at", ("after_close",)),
        ("missing", ("exclude_and_count",)),
        ("neutralization", ("industry", "none")),
    ):
        if key in signal and signal[key] not in allowed:
            raise PlanProblem("INVALID_VALUE", f"{path}/{key}", "Unsupported signal setting")
    if "expression" in signal:
        return _expression(signal["expression"], f"{path}/expression")


def _check_formula(signal, path, snapshot, period=None):
    expression = _draft_signal(signal, path)
    if expression is None:
        return None
    requirements = expression_requirements(expression)
    if snapshot is None:
        return requirements
    field_ids = frozenset(requirements.field_bindings)
    dependencies = resolve_data_dependencies(
        field_ids=field_ids,
        neutralization=signal.get("neutralization"),
        require_industry=requirements.require_industry,
    )
    if not field_ids <= snapshot.available_field_ids:
        raise PlanProblem(
            "FIELD_UNAVAILABLE",
            path + "/expression",
            "A required field is absent from the selected snapshot",
        )
    if not dependencies.required_families <= snapshot.family_coverage.keys():
        raise PlanProblem("FIELD_UNAVAILABLE", path, "A required data family is unavailable")
    if period:
        start, end = (date.fromisoformat(period[key]) for key in ("decision_from", "decision_to"))
        sessions = snapshot.research_sessions
        if start in sessions and end in sessions and start <= end:
            first = sessions.index(start)
            if first >= requirements.effective_lookback and dependencies.unavailable_families(
                snapshot.family_coverage,
                start=start,
                end=end,
                calculation_start=sessions[first - requirements.effective_lookback],
            ):
                raise PlanProblem(
                    "FIELD_UNAVAILABLE", path, "Field coverage excludes required sessions"
                )
    return requirements


def _check_metrics(metrics, entries):
    known = {entry.id for entry in entries if entry.kind == "metric"}
    for index, metric in enumerate(metrics):
        if metric not in known:
            raise PlanProblem("UNKNOWN_METRIC", f"/plan/task/metrics/{index}", "Unknown metric")


def _draft(plan, snapshot, entries, resolve_signal, rules) -> CompiledResearch:
    task = plan.get("task", {})
    kind = task.get("kind", "strategy_backtest" if "strategy" in task else "factor_evaluation")
    if kind not in ("factor_evaluation", "strategy_backtest"):
        raise PlanProblem("UNKNOWN_TASK", "/plan/task/kind", "Unknown task kind")
    definition = "FactorTask" if kind == "factor_evaluation" else "StrategyTask"
    for key in task:
        allowed = (
            {"kind", "signal", "label", "metrics"}
            if definition == "FactorTask"
            else {"kind", "strategy"}
        )
        if key not in allowed:
            raise PlanProblem(
                "UNKNOWN_FIELD", json_pointer(["plan", "task", key]), "Unknown task field"
            )
    if "signal" in task and isinstance(task["signal"], dict):
        _check_formula(resolve_signal(task["signal"]), "/plan/task/signal", snapshot)
    error = best_match(partial_definition_validator(definition).iter_errors(task))
    if error is not None:
        path = json_pointer(["plan", "task", *error.absolute_path])
        raise PlanProblem("TYPE_MISMATCH", path, "The supplied task field or value is invalid")
    _check_metrics(task.get("metrics", []), entries)
    policy = task.get("strategy", {}).get("policy", {})
    if "score" in policy:
        _check_formula(
            resolve_signal(policy["score"]), "/plan/task/strategy/policy/score", snapshot
        )
    resolved = {}
    for key, spec in policy.get("signals", {}).items():
        resolved[key] = {"definition": resolve_signal(spec)}
        _check_formula(
            resolved[key]["definition"],
            json_pointer(["plan", "task", "strategy", "policy", "signals", key]),
            snapshot,
        )
    compile_program_policy(policy, resolved, draft=True, frozen_rules=rules)
    return CompiledResearch(PlanValidation(DraftValidation()))


def signal_locations(task: dict):
    if task["kind"] == "factor_evaluation":
        yield "subject", task, "signal", "/plan/task/signal"
        return
    policy = task["strategy"]["policy"]
    path = "/plan/task/strategy/policy"
    if policy["kind"] == "top_k_equal_weight":
        yield "selection", policy, "score", path + "/score"
    elif policy["kind"] == "framework":
        for name in policy["signals"]:
            yield name, policy["signals"], name, path + "/signals/" + name


def frozen_rule_refs(plan):
    strategy = plan.get("task", {}).get("strategy", {})
    cost = strategy.get("execution", {}).get("cost_model_ref", "")
    if cost.startswith("cost_"):
        yield "cost", cost
    for module in strategy.get("policy", {}).get("modules", {}).values():
        ref = module.get("module_ref", "")
        if ref.startswith("module_"):
            yield "module", ref


def uses_definition_reference(plan):
    return (
        "plan_ref" in plan
        or any(frozen_rule_refs(plan))
        or any("signal_ref" in parent[key] for _, parent, key, _ in signal_locations(plan["task"]))
    )


class ResearchPlans:
    def __init__(self, snapshots: DatasetAdmissionService, find_definition: FindDefinition,
                 read_account: Callable):
        self._snapshots = snapshots
        self._find_definition = find_definition
        self._read_account = read_account

    def authorize_replay_definitions(self, actor, plan, *, tx=None):
        """Check hashes that remain visible through an owned experiment or track."""
        refs = (
            [("plan", plan["plan_ref"])]
            if "plan_ref" in plan
            else [
                ("signal", parent[key]["signal_ref"])
                for _, parent, key, _ in signal_locations(plan["task"])
                if "signal_ref" in parent[key]
            ]
        )
        refs.extend(frozen_rule_refs(plan))
        missing = False
        for kind, ref in refs:
            if self._find_definition(actor, kind, ref, tx=tx) is None:
                missing = True
        return missing

    def _resolve(self, actor: ResearchActor, kind: str, value: dict, tx=None) -> dict:
        ref = value.get(f"{kind}_ref")
        if ref is None:
            return value
        frozen = self._find_definition(actor, kind, ref, tx=tx)
        if frozen is None:
            raise ResearchOperationError("NOT_FOUND", f"Requested {kind} was not found")
        return deepcopy(frozen)

    def compile(self, actor: ResearchActor, request: PlanRequest, *, tx=None) -> CompiledResearch:
        try:
            return self._compile(actor, request, tx=tx)
        except (
            OperationalError,
            PoolTimeout,
            DatasetHeadError,
            DataLifecycleError,
            PublicationNotFoundError,
            PublicationVerificationError,
            FileNotFoundError,
            GenerationStoreError,
        ) as error:
            raise ResearchOperationError(
                "TEMPORARILY_UNAVAILABLE", "Research inputs are temporarily unavailable"
            ) from error
        except ProgramInputError as error:
            return CompiledResearch(
                PlanValidation(
                    InvalidPlan(
                        issues=[Issue(code=error.code, path=error.path, message=str(error))]
                    )
                )
            )
        except StrategyValidationUnavailable as error:
            raise ResearchOperationError(
                "TEMPORARILY_UNAVAILABLE", "Python validator is busy"
            ) from error
        except PlanProblem as problem:
            return CompiledResearch(PlanValidation(InvalidPlan(issues=[problem.issue])))

    def _compile(self, actor: ResearchActor, request: PlanRequest, *, tx=None) -> CompiledResearch:
        context = deepcopy(request.context)
        plan = self._resolve(actor, "plan", deepcopy(request.plan), tx)
        catalog_ref, entries, _ = definitions()
        if plan.get("language_version", 1) != 1:
            raise PlanProblem("UNSUPPORTED_VERSION", "/plan/language_version", "Unknown language")
        if context.get("catalog_ref", catalog_ref) != catalog_ref:
            raise ResearchOperationError("NOT_FOUND", "Requested catalog was not found")
        if plan.get("catalog_ref", catalog_ref) != catalog_ref:
            raise PlanProblem("CATALOG_MISMATCH", "/plan/catalog_ref", "Unknown catalog version")
        rules = {}
        for kind, ref in frozen_rule_refs(plan):
            rule = self._find_definition(actor, kind, ref, tx=tx)
            if rule is None or definition_ref(kind, rule) != ref:
                raise PlanProblem("UNKNOWN_RULE", "/plan/task/strategy", "Unknown frozen rule")
            rules[ref] = rule
        mode = context["mode"]
        if mode == "draft":
            snapshot = (
                self._snapshots.resolve(context["data_ref"]) if "data_ref" in context else None
            )
            if "data_ref" in context and snapshot is None:
                raise ResearchOperationError(
                    "DATA_REF_UNAVAILABLE", "Requested dataset is unavailable"
                )
            return _draft(
                plan,
                snapshot,
                entries,
                lambda spec: self._resolve(actor, "signal", spec, tx),
                rules,
            )
        task = plan["task"]
        is_factor = task["kind"] == "factor_evaluation"
        run = context.get("run", {})
        if mode == "historical" and not is_factor and "initial_state" not in run:
            raise PlanProblem(
                "INITIAL_STATE_REQUIRED",
                "/context/run/initial_state",
                "Strategy backtests require a starting account",
            )
        initial = (context if mode == "forward" else run).get("initial_state", {})
        if initial.get("kind") == "cash" and Decimal(initial["amount"]) > MAX_INITIAL_CASH_CNY:
            raise PlanProblem(
                "INVALID_PLAN",
                (
                    "/context/initial_state/amount"
                    if mode == "forward"
                    else "/context/run/initial_state/amount"
                ),
                f"Initial cash exceeds the engine limit of {MAX_INITIAL_CASH_CNY} CNY",
            )
        if mode == "forward" and (is_factor or context["data_source_ref"] != DATA_SOURCE):
            raise PlanProblem("INVALID_PLAN", "/context", "Tracking requires a strategy and source")
        snapshot = (
            (
                self._snapshots.current_in_transaction(tx)
                if tx is not None
                else self._snapshots.current()
            )
            if mode == "forward"
            else self._snapshots.resolve(run["data_ref"])
        )
        if snapshot is None:
            raise ResearchOperationError("DATA_REF_UNAVAILABLE", "Requested dataset is unavailable")

        resolved = {}
        fields = set()
        universes = set()
        warmup = 0
        field_lookbacks = {}
        for name, parent, key, path in signal_locations(task):
            signal = self._resolve(actor, "signal", parent[key], tx)
            requirements = _check_formula(signal, path, snapshot, run.get("period"))
            warmup = max(warmup, requirements.effective_lookback)
            signal_fields = set(requirements.field_bindings.values())
            if requirements.require_industry:
                signal_fields.add("industry_membership")
            for field in signal_fields:
                field_lookbacks[field] = max(
                    field_lookbacks.get(field, 0), requirements.effective_lookback
                )
            fields.update(signal_fields)
            universe = signal["universe_ref"]
            universes.add(universe)
            if requirements.require_industry or signal["neutralization"] == "industry":
                fields.add("industry_membership")
            ref = definition_ref("signal", {"catalog_ref": catalog_ref, "definition": signal})
            resolved[name] = {"signal_ref": ref, "catalog_ref": catalog_ref, "definition": signal}
            parent[key] = {"signal_ref": ref}
        dependencies = []
        if resolved:
            dependencies.append(
                PhaseDependencies(
                    stage="signal", fields=sorted(fields), rule_refs=sorted(universes)
                )
            )
        program_input = None
        if is_factor:
            self._factor(task, run, entries, dependencies)
        else:
            self._strategy(task["strategy"], dependencies, universes, rules)
            program_input = compile_program_policy(
                task["strategy"]["policy"], resolved, frozen_rules=rules
            )
        maturity = None
        estimate = Estimate(sessions=None, max_assets=None, evidence_rows=None)
        observation = None
        starting_portfolio = None
        if mode == "historical":
            estimate, maturity = _historical_period(run, task, snapshot, warmup, universes)
            if not is_factor:
                if initial.get("kind") == "snapshot":
                    account, holdings, source_ref = self._read_account(
                        actor, initial["account_ref"]
                    )
                    with localcontext(ACCOUNTING_CONTEXT):
                        starting_portfolio = _handover(
                            account,
                            holdings,
                            snapshot,
                            run,
                            source_ref,
                            self._snapshots,
                        )
                observation = _strategy_observation(snapshot, task["strategy"], run["period"])
        fingerprint = sha256(
            canonical_json_bytes(
                {
                    "plan": plan,
                    "context": context,
                    "resolved_signals": resolved,
                }
            )
        ).hexdigest()
        preview = CompleteValidation(
            compile_hash=fingerprint,
            dependencies=dependencies,
            warmup_sessions=warmup,
            last_label_matures_at=maturity,
            estimate=estimate,
        )
        return CompiledResearch(
            PlanValidation(preview),
            plan,
            context,
            resolved,
            snapshot,
            observation,
            program_input,
            starting_portfolio,
            field_lookbacks,
            rules,
        )

    @staticmethod
    def _factor(task, run, entries, dependencies):
        _check_metrics(task["metrics"], entries)
        if "initial_state" in run:
            raise PlanProblem(
                "INVALID_PLAN", "/context/run/initial_state", "Factor evaluation has no account"
            )
        run.setdefault("evidence_level", "standard")
        task["label"]["holding_sessions"].sort()
        task["metrics"].sort()
        dependencies.append(
            PhaseDependencies(stage="label", fields=["adjusted_open"], rule_refs=[])
        )

    @staticmethod
    def _strategy(strategy, dependencies, universes, rules):
        policy, execution = strategy["policy"], strategy["execution"]
        if execution["market_rules_ref"] != MARKET_RULES_REF:
            raise PlanProblem(
                "UNKNOWN_RULE",
                "/plan/task/strategy/execution/market_rules_ref",
                "Unknown market rules",
            )
        if (
            execution["cost_model_ref"] not in cost_models()
            and execution["cost_model_ref"] not in rules
        ):
            raise PlanProblem(
                "UNKNOWN_RULE", "/plan/task/strategy/execution/cost_model_ref", "Unknown cost model"
            )
        if "universe_ref" in policy:
            if policy["universe_ref"] not in RESEARCH_UNIVERSES:
                raise PlanProblem(
                    "UNKNOWN_UNIVERSE",
                    "/plan/task/strategy/policy/universe_ref",
                    "Unknown strategy universe",
                )
            universes.add(policy["universe_ref"])
        execution.setdefault("unfilled", "cancel_remainder")
        dependencies.extend(
            [
                PhaseDependencies(stage="decision", fields=[], rule_refs=sorted(universes)),
                PhaseDependencies(
                    stage="execution",
                    fields=[execution["at"].removeprefix("next_")],
                    rule_refs=[execution["market_rules_ref"], execution["cost_model_ref"]],
                ),
                PhaseDependencies(stage="valuation", fields=["close"], rule_refs=[]),
            ]
        )


@cache
def exchange_sessions() -> tuple[date, ...]:
    """The published Shanghai calendar can outlast the last observed market price."""
    from exchange_calendars import get_calendar
    from exchange_calendars.exchange_calendar_xshg import XSHGExchangeCalendar

    calendar = get_calendar(
        "XSHG", start=XSHGExchangeCalendar.bound_min(), end=XSHGExchangeCalendar.bound_max()
    )
    return tuple(calendar.sessions.date)


def _maturity(calendar, index):
    if index < len(calendar):
        return calendar[index]
    exchange = exchange_sessions()
    offset = bisect_right(exchange, calendar[-1]) + index - len(calendar)
    if calendar[-1] < exchange[0] or offset >= len(exchange):
        raise PlanProblem(
            "CALENDAR_COVERAGE_UNAVAILABLE",
            "/plan/task/label/holding_sessions",
            "The frozen exchange calendar does not cover the label maturity date",
        )
    return exchange[offset]


def _handover(account, holdings, snapshot, run, source_ref, snapshots):
    period = run["period"]
    path = "/context/run/initial_state/account_ref"
    first = date.fromisoformat(period["decision_from"])
    exchange = exchange_sessions()
    start = bisect_left(exchange, first)
    if not 0 < start < len(exchange) or exchange[start] != first:
        raise PlanProblem("INVALID_PLAN", path, f"Cannot verify the trading session before {first}")
    base = exchange[start - 1]
    sessions = snapshot.research_sessions
    if base not in sessions:
        raise PlanProblem("INVALID_PLAN", path, f"The snapshot lacks the previous session {base}")
    close = datetime.combine(base, time(15), _MARKET)
    settled = datetime.fromisoformat(account["as_of"]).astimezone(_MARKET)
    if account["currency"] != "CNY" or settled != close:
        raise PlanProblem(
            "INVALID_PLAN", path, f"Expected a CNY account settled at {close.isoformat()}"
        )

    through = datetime.fromisoformat(period["observe_through"]).date()
    stop = bisect_right(exchange, through)
    observed = sessions[bisect_left(sessions, first) : bisect_right(sessions, through)]
    if exchange[stop - 1] != through or tuple(observed) != exchange[start:stop]:
        raise PlanProblem(
            "INVALID_PLAN", "/context/run/period",
            "The account run needs all exchange sessions through its observation cutoff",
        )
    assets = {row["instrument_id"] for row in holdings}
    prices = snapshot.position_closes(base.isoformat(), assets)
    scale_changes = {}
    if assets and source_ref != run["data_ref"]:
        source = snapshots.resolve(source_ref)
        if source is None:
            raise PlanProblem("INVALID_PLAN", path, "The source account price basis is unavailable")
        try:
            scale_changes = snapshot.position_scale_changes(
                source.generation_manifest_sha256, settled.date().isoformat(), assets
            )
        except SettlementBasisUnavailable as error:
            raise PlanProblem("INVALID_PLAN", path, str(error)) from error
    equity = Decimal(account["cash"])
    positions = {}
    for row in holdings:
        asset = row["instrument_id"]
        if asset not in prices:
            raise PlanProblem("INVALID_PLAN", path, f"Missing baseline close for {asset}")
        units = Decimal(row["adjusted_units"])
        if asset in scale_changes:
            old, new = scale_changes[asset]
            units = convert_price_basis(units, old, new)
        price = prices[asset]
        value = units * price
        equity += value
        # Carry the settled units across adjustments. New cost and age belong to B.
        # Same-day buys in A unlock by the next trading day under the A-share rule.
        positions[asset] = {
            "shares": row["execution_shares"],
            "units": str(units),
            "close": str(price),
            "cost": str(value),
        }
    equity = equity.quantize(Decimal("0.01"))
    if equity <= 0:
        raise PlanProblem("INVALID_PLAN", path, "Account equity is outside the supported range")
    return {
        "as_of": close.isoformat(),
        "cash": account["cash"],
        "positions": positions,
        "net_asset_value": str(equity),
    }


def _historical_period(run, task, snapshot, warmup, universes):
    period, calendar = run["period"], snapshot.research_sessions
    start, end = (
        date.fromisoformat(period["decision_from"]),
        date.fromisoformat(period["decision_to"]),
    )
    path = "/context/run/period"
    if start not in calendar or end not in calendar or end < start:
        raise PlanProblem(
            "INVALID_PERIOD", path, "Expected ordered trading sessions in the snapshot"
        )
    close = datetime.combine(end, time(15), _MARKET)
    observed = (
        datetime.fromisoformat(period["observe_through"]).astimezone(_MARKET)
        if ("observe_through" in period)
        else close
    )
    factor = task["kind"] == "factor_evaluation"
    if observed < close or (factor and observed != close) or observed.date() not in calendar:
        raise PlanProblem("INVALID_PLAN", path + "/observe_through", "Invalid observation cutoff")
    period["observe_through"] = observed.isoformat()
    first, last = calendar.index(start), calendar.index(end)
    if first < warmup:
        raise PlanProblem(
            "WARMUP_UNAVAILABLE",
            path + "/decision_from",
            "The snapshot does not include enough prior trading sessions",
        )
    try:
        assets = max(
            (
                snapshot.calculation_shape(start=start, end=end, lookback=warmup, universe=u)[1]
                for u in universes
            ),
            default=1,
        )
    except DatasetWarmupUnavailable as error:
        raise PlanProblem("WARMUP_UNAVAILABLE", path, str(error)) from error
    maturity = None
    rows = None
    if factor:
        label = task["label"]
        horizons = label["holding_sessions"]
        maturity_index = last + label["entry_offset_sessions"] + max(horizons)
        maturity = datetime.combine(_maturity(calendar, maturity_index), time(9, 30), _MARKET)
        if run["evidence_level"] == "detailed":
            rows = (last - first + 1) * assets * len(horizons)
    return Estimate(
        sessions=calendar.index(observed.date()) - first + 1 + warmup,
        max_assets=assets,
        evidence_rows=rows,
    ), maturity

def _is_month_start(session, calendar, index):
    if index:
        previous = calendar[index - 1]
    else:
        exchange = exchange_sessions()
        i = bisect_right(exchange, session) - 1
        previous = exchange[i - 1] if i > 0 else None
    return previous is None or (previous.year, previous.month) != (session.year, session.month)


def _strategy_observation(snapshot, strategy, period):
    cutoff = datetime.fromisoformat(period["observe_through"]).astimezone(_MARKET)
    calendar = snapshot.research_sessions
    start = date.fromisoformat(period["decision_from"])
    last = date.fromisoformat(period["decision_to"])
    begin, stop = calendar.index(start), calendar.index(last)
    schedule = strategy["schedule"]
    monthly = schedule.get("rule") == "first_session_of_month"
    month_starts = ([s.isoformat() for i, s in enumerate(calendar[begin:stop+1], begin)
                     if _is_month_start(s, calendar, i)] if monthly else [])
    observed = {"end": cutoff.date().isoformat(), "month_starts": month_starts,
                "settled_at": None}
    if cutoff.time() >= time(15):
        return observed
    ix = calendar.index(cutoff.date())
    previous = calendar[ix - 1]
    observed["end"] = previous.isoformat()
    due = previous <= last and (
        previous.isoformat() in month_starts if monthly else
        (ix - 1 - begin) % schedule.get("every_sessions", 1) == 0
    )
    if not due or strategy["execution"]["at"] == "next_close" or cutoff.time() < time(9, 30):
        return observed
    policy = strategy["policy"]
    if policy["kind"] != "buy_notional":
        observed.update(end=cutoff.date().isoformat(), dynamic_cutoff=cutoff.isoformat())
        return observed
    stamp = (
        snapshot.first_trade("equity:" + policy["asset"], cutoff.date().isoformat())
        if snapshot.first_trade
        else None
    )
    if stamp is None:
        raise PlanProblem("OPEN_TIME_UNVERIFIABLE", "/context/run/period/observe_through",
                          "The dataset does not establish when this asset first traded.")
    settled = datetime.fromisoformat(stamp).astimezone(_MARKET)
    if settled <= cutoff:
        observed.update(end=cutoff.date().isoformat(), settled_at=settled.isoformat())
    return observed
