"""Shared Research definitions, independent of Run and DailyTrack lifecycles."""

from __future__ import annotations

from collections.abc import Mapping
from copy import deepcopy
from datetime import date
from decimal import Decimal, InvalidOperation
from typing import Annotated, Literal

from pydantic import (
    AfterValidator,
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Discriminator,
    Field,
    Tag,
    ValidationError,
    ValidationInfo,
    model_validator,
)

from thesistrace.alpha_language.language import MAX_FORMULA_LENGTH
from thesistrace.research_kernel.builtin_framework import BUILTIN_FRAMEWORK_MODULES
from thesistrace.research_kernel.direct_strategy import PythonProgram
from thesistrace.research_kernel.framework_strategy import FrameworkModules
from thesistrace.research_kernel.kernel_run import (
    DirectStrategyRunInput,
    PolicyStrategyRunInput,
    StrategyRunInput,
)
from thesistrace.research_kernel.numeric import MAX_INITIAL_CASH_CNY
from thesistrace.research_kernel.portfolio_weighting import PortfolioWeighting, VolatilityWindow
from thesistrace.research_kernel.serialization import canonical_json_bytes

ResearchHypothesis = Annotated[str, Field(strict=True, max_length=1024)]
Formula = Annotated[str, Field(strict=True, max_length=MAX_FORMULA_LENGTH)]
MIN_HOLDINGS_COUNT = 1
MAX_HOLDINGS_COUNT = 100
MIN_SELECTION_INTERVAL = 1
MAX_SELECTION_INTERVAL = 20


def _normalize_equity(value: str) -> str:
    amount = Decimal(value)
    if amount <= 0:
        raise ValueError("Starting equity must be positive")
    whole, separator, fraction = format(amount, "f").partition(".")
    fraction = fraction.rstrip("0")
    return whole + ("." + fraction if separator and fraction else "")


def _check_funding_limit(value: str, info: ValidationInfo) -> str:
    if not (info.context or {}).get("settled_assets") and Decimal(value) > MAX_INITIAL_CASH_CNY:
        raise ValueError("Initial Cash must be positive and at most 1000000000 CNY")
    return value


StartingEquity = Annotated[
    str, Field(strict=True, pattern=r"^[0-9]+(?:\.[0-9]{1,2})?$"),
    AfterValidator(_normalize_equity),
]
InitialCash = Annotated[
    StartingEquity, AfterValidator(_check_funding_limit),
    Field(description="Cash contribution in CNY, greater than 0 and at most 1000000000."),
]


def _nonnegative_cost(value: str) -> str:
    try:
        amount = Decimal(value)
    except InvalidOperation as error:
        raise ValueError("Simulation cost must be a decimal string") from error
    if not amount.is_finite() or amount < 0:
        raise ValueError("Simulation cost must be finite and non-negative")
    return str(amount)


CostAmount = Annotated[str, Field(strict=True, max_length=128), AfterValidator(_nonnegative_cost)]


class SimulationCosts(BaseModel):
    """Complete frozen assumptions shared by every Strategy execution mode."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    commission_rate_all_in: CostAmount
    commission_min_cny: CostAmount
    stamp_duty_sell_rate: CostAmount
    transfer_fee_rate: CostAmount
    slippage_bps: CostAmount

    @model_validator(mode="after")
    def positive_sell_price(self):
        if Decimal(self.slippage_bps) >= 10000:
            raise ValueError("Price slippage must be less than 10000 basis points")
        return self


def default_simulation_costs() -> SimulationCosts:
    return SimulationCosts(
        commission_rate_all_in="0.0003", commission_min_cny="5",
        stamp_duty_sell_rate="0.0005", transfer_fee_rate="0.00001", slippage_bps="0",
    )


HoldingsCount = Annotated[
    int,
    Field(strict=True, ge=MIN_HOLDINGS_COUNT, le=MAX_HOLDINGS_COUNT),
]
SelectionInterval = Annotated[
    int,
    Field(strict=True, ge=MIN_SELECTION_INTERVAL, le=MAX_SELECTION_INTERVAL),
]
type ResearchKind = Literal["factor_evaluation", "strategy_backtest"]
type ResearchUniverse = Literal["top300", "top1000", "top2000", "top3000"]
type ResearchNeutralization = Literal["none", "industry"]

RESEARCH_KINDS: tuple[ResearchKind, ...] = (
    "factor_evaluation",
    "strategy_backtest",
)
RESEARCH_UNIVERSES: tuple[ResearchUniverse, ...] = (
    "top300",
    "top1000",
    "top2000",
    "top3000",
)
RESEARCH_NEUTRALIZATIONS: tuple[ResearchNeutralization, ...] = (
    "none",
    "industry",
)


def _natural_date(value: object) -> date:
    if type(value) is date:
        return value
    if not isinstance(value, str):
        raise ValueError("natural date must be an ISO YYYY-MM-DD string")
    try:
        parsed = date.fromisoformat(value)
    except ValueError as error:
        raise ValueError("natural date must be an ISO YYYY-MM-DD string") from error
    if parsed.isoformat() != value:
        raise ValueError("natural date must be an ISO YYYY-MM-DD string")
    return parsed


NaturalDate = Annotated[date, BeforeValidator(_natural_date)]


class _ResearchSpecBase(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    hypothesis: ResearchHypothesis | None = None
    start_date: NaturalDate
    end_date: NaturalDate
    universe: ResearchUniverse

    @model_validator(mode="after")
    def validate_research_period(self) -> _ResearchSpecBase:
        if self.start_date > self.end_date:
            raise ValueError("Research end date must not precede start date")
        return self


class FactorEvaluationSpec(_ResearchSpecBase):
    research_kind: Literal["factor_evaluation"]
    formula: Formula
    neutralization: ResearchNeutralization

    @property
    def has_alpha(self) -> bool:
        return True


def python_module_selection_schema(stage: str) -> dict[str, object]:
    """JSON Schema predicate shared by single and batch Framework authoring."""
    return {
        "required": ["modules"],
        "properties": {"modules": {
            "required": [stage],
            "properties": {stage: {
                "type": "object", "required": ["kind"],
                "properties": {"kind": {"const": "python"}},
            }},
        }},
    }


def _module_settings_schema(
    stage: str, *, required: tuple[str, ...], settings: tuple[str, ...],
) -> dict[str, object]:
    # Omitted modules select the builtins. Python modules must not receive
    # builtin settings; required builtin settings cannot be null.
    return {
        "if": python_module_selection_schema(stage),
        "then": {"properties": {name: {"type": "null"} for name in settings}},
        "else": {
            "required": list(required),
            "properties": {name: {"not": {"type": "null"}} for name in required},
        },
    }


_PORTFOLIO_SETTINGS_SCHEMA = _module_settings_schema(
    "portfolio_construction",
    required=("holdings_count", "selection_every_sessions"),
    settings=("holdings_count", "selection_every_sessions", "exposure_expression",
              "weighting", "volatility_window"),
)
_ALPHA_SETTINGS_SCHEMA = _module_settings_schema(
    "alpha", required=("formula", "neutralization"), settings=("formula", "neutralization"),
)


class FrameworkConfiguration(BaseModel):
    """Active Framework modules and only the settings owned by builtin Portfolio."""

    model_config = ConfigDict(
        extra="forbid", frozen=True, strict=True,
        json_schema_extra={"allOf": [_PORTFOLIO_SETTINGS_SCHEMA]},
    )

    strategy_mode: Literal["framework"] = "framework"
    modules: FrameworkModules = Field(default_factory=lambda: FrameworkModules.model_validate(
        dict(BUILTIN_FRAMEWORK_MODULES),
    ))
    initial_cash_cny: InitialCash
    costs: SimulationCosts = Field(default_factory=default_simulation_costs)
    holdings_count: HoldingsCount | None = Field(default=None, description=(
        "Required for the builtin Portfolio (including default modules); omit for Python Portfolio."
    ))
    selection_every_sessions: SelectionInterval | None = Field(default=None, description=(
        "Required for the builtin Portfolio (including default modules); omit for Python Portfolio."
    ))
    exposure_expression: Formula | None = None
    weighting: PortfolioWeighting | None = None
    volatility_window: VolatilityWindow | None = None

    @model_validator(mode="after")
    def only_active_portfolio_settings(self):
        values = (self.holdings_count, self.selection_every_sessions, self.exposure_expression,
                  self.weighting, self.volatility_window)
        if not self.has_builtin_portfolio:
            if any(value is not None for value in values):
                raise ValueError("Python Portfolio cannot contain builtin Portfolio settings")
        else:
            missing = [name for name in ("holdings_count", "selection_every_sessions")
                       if getattr(self, name) is None]
            if missing:
                raise ValidationError.from_exception_data(type(self).__name__, [
                    {"type": "missing", "loc": (name,), "input": None} for name in missing
                ])
            for name, default in (
                ("exposure_expression", "1"), ("weighting", "equal_weight"),
                ("volatility_window", 20),
            ):
                if getattr(self, name) is None:
                    object.__setattr__(self, name, default)
        return self

    @property
    def has_alpha(self) -> bool:
        return self.modules.alpha == "alpha_formula/v1"

    @property
    def has_builtin_portfolio(self) -> bool:
        return self.modules.has_builtin_portfolio


class FrameworkStrategyConfiguration(FrameworkConfiguration):
    """One complete Framework definition, independent of its submission scope."""

    model_config = ConfigDict(json_schema_extra={
        "allOf": [_PORTFOLIO_SETTINGS_SCHEMA, _ALPHA_SETTINGS_SCHEMA],
    })

    formula: Formula | None = Field(default=None, description=(
        "Required for builtin Alpha (including default modules); omit for Python Signal."
    ))
    neutralization: ResearchNeutralization | None = Field(default=None, description=(
        "Required for builtin Alpha (including default modules); omit for Python Signal."
    ))

    @model_validator(mode="after")
    def only_active_alpha_settings(self):
        if self.has_alpha:
            missing = [name for name in ("formula", "neutralization")
                       if getattr(self, name) is None]
            if missing:
                raise ValidationError.from_exception_data(type(self).__name__, [
                    {"type": "missing", "loc": (name,), "input": None} for name in missing
                ])
        elif self.formula is not None or self.neutralization is not None:
            raise ValueError("Python Signal cannot contain builtin Alpha settings")
        return self


class StrategyBacktestSpec(_ResearchSpecBase, FrameworkStrategyConfiguration):
    research_kind: Literal["strategy_backtest"]


class DirectStrategyBacktestSpec(_ResearchSpecBase):
    research_kind: Literal["strategy_backtest"]
    strategy_mode: Literal["direct"]
    initial_cash_cny: InitialCash
    costs: SimulationCosts = Field(default_factory=default_simulation_costs)
    program: PythonProgram

    @property
    def has_alpha(self) -> bool:
        return False


class PolicyStrategySpec(_ResearchSpecBase):
    research_kind: Literal["strategy_backtest"]
    strategy_mode: Literal["policy"]
    config: dict
    initial_cash_cny: InitialCash
    costs: SimulationCosts
    formula: Formula | None = None
    neutralization: ResearchNeutralization | None = None

    @property
    def has_alpha(self) -> bool:
        return self.formula is not None


def spec_discriminator(value: object) -> str | None:
    read = value.get if isinstance(value, dict) else lambda name, default=None: getattr(
        value, name, default,
    )
    kind = read("research_kind")
    return (f"{kind}:{read('strategy_mode', 'framework')}"
            if kind == "strategy_backtest" else kind)


type ResearchSpec = Annotated[
    Annotated[FactorEvaluationSpec, Tag("factor_evaluation")]
    | Annotated[StrategyBacktestSpec, Tag("strategy_backtest:framework")]
    | Annotated[DirectStrategyBacktestSpec, Tag("strategy_backtest:direct")],
    Discriminator(spec_discriminator),
]


def kernel_strategy_from_frozen(
    strategy: Mapping[str, object] | None, costs: Mapping[str, str] | None,
) -> StrategyRunInput | DirectStrategyRunInput | PolicyStrategyRunInput | None:
    """Translate the accepted definition into the one shared execution contract."""
    if strategy is None:
        return None
    if costs is None:
        raise ValueError("Frozen Strategy requires costs")
    common = {"initial_cash_cny": strategy["initial_cash_cny"], **costs}
    if strategy["kind"] == "policy":
        return PolicyStrategyRunInput(
            canonical_json_bytes({"mode": "policy", **strategy["config"], **common})
        )
    if strategy["kind"] == "direct":
        return DirectStrategyRunInput(
            program_json=canonical_json_bytes(strategy["program"]),
            environment_json=canonical_json_bytes(strategy["environment"]), **common,
        )
    if strategy["kind"] != "framework":
        raise ValueError("Frozen Strategy mode is invalid")
    return StrategyRunInput(
        holdings_count=strategy.get("holdings_count"),
        selection_interval=strategy.get("selection_every_sessions"),
        weighting=strategy.get("weighting"), volatility_window=strategy.get("volatility_window"),
        exposure_expression_json=(canonical_json_bytes(strategy["exposure_expression"])
                                  if "exposure_expression" in strategy else None),
        modules_json=canonical_json_bytes(strategy["modules"]),
        environment_json=(canonical_json_bytes(strategy["environment"])
                          if "environment" in strategy else None), **common,
    )


def authorable_research_input(immutable: Mapping[str, object]) -> dict[str, object]:
    """Project the same frozen configuration for Run reuse and Track provenance."""
    value = {
        "hypothesis": immutable["hypothesis"], "start_date": immutable["requested_start_date"],
        "end_date": immutable["requested_end_date"], "universe": immutable["universe"],
        "research_kind": immutable["research_kind"],
    }
    strategy = immutable.get("strategy")
    if strategy is not None:
        value["costs"] = deepcopy(immutable["costs"])
    if strategy is not None and strategy["kind"] == "policy":
        if immutable["alpha_expression"] is not None:
            value.update(
                formula=immutable["formula_source"], neutralization=immutable["neutralization"]
            )
        return {**value, "strategy_mode": "policy", "config": strategy["config"],
                "initial_cash_cny": strategy["initial_cash_cny"]}
    if strategy is not None and strategy["kind"] == "direct":
        return {
            **value, "strategy_mode": "direct", "program": deepcopy(strategy["program"]),
            "initial_cash_cny": strategy["initial_cash_cny"],
        }
    if immutable["alpha_expression"] is not None:
        value.update(
            formula=immutable["formula_source"], neutralization=immutable["neutralization"],
        )
    if strategy is not None:
        value.update({
            "strategy_mode": "framework", "initial_cash_cny": strategy["initial_cash_cny"],
            "modules": deepcopy(strategy["modules"]),
        })
        if FrameworkModules.model_validate(strategy["modules"]).has_builtin_portfolio:
            value.update({
                "holdings_count": strategy["holdings_count"],
                "selection_every_sessions": strategy["selection_every_sessions"],
                "weighting": strategy["weighting"],
                "volatility_window": strategy["volatility_window"],
                "exposure_expression": strategy["exposure_source"],
            })
    return value
