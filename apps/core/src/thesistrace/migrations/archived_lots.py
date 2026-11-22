"""Verify 0017 signed quantities from fills, preserving its order of decimal operations."""

from collections import defaultdict
from decimal import ROUND_HALF_EVEN, Context, Decimal, localcontext

from thesistrace.research_kernel.numeric import (
    ACCOUNTING_CONTEXT,
    canonical_decimal,
    convert_price_basis,
)

# 0017 evaluated the addition/subtraction of two holding quantities before calling money().
_SOURCE_SUM_CONTEXT = Context(prec=28, rounding=ROUND_HALF_EVEN)
CYCLE_QUANTITIES = ("baseline_adjusted_units", "last_adjusted_units", "executed_reduction_units")


def archived_units_after_fill(side, units, shares, quantity, raw, adjusted):
    if side == "buy":
        with localcontext(ACCOUNTING_CONTEXT):
            added = Decimal(quantity) / (adjusted / raw)
        with localcontext(_SOURCE_SUM_CONTEXT):
            return units + added if shares else added
    with localcontext(ACCOUNTING_CONTEXT):
        removed = units * Decimal(quantity) / Decimal(shares)
    with localcontext(_SOURCE_SUM_CONTEXT):
        return units - removed


class FillQuantities:
    def __init__(
        self, previous, *, builtin_take_profit, units_after_fill=archived_units_after_fill
    ):
        self.units_after_fill = units_after_fill
        self.holdings = (
            {
                row["instrument_id"]: (row["execution_shares"], Decimal(row["adjusted_units"]))
                for row in previous["positions"]
            }
            if previous
            else {}
        )
        self.builtin_take_profit = builtin_take_profit
        self.cycles = {}
        if previous and builtin_take_profit:
            risk = previous["decision_state"].get("module_states", {}).get("risk_management", {})
            self.cycles = {
                asset: {key: cycle[key] for key in CYCLE_QUANTITIES}
                for asset, cycle in risk.get("take_profit_cycles", {}).items()
            }

    def convert_basis(self, changes):
        for asset, (old, new) in changes.items():
            shares, units = self.holdings[asset]
            self.holdings[asset] = shares, convert_price_basis(units, old, new)
            for field, amount in self.cycles.get(asset, {}).items():
                self.cycles[asset][field] = canonical_decimal(
                    convert_price_basis(Decimal(amount), old, new)
                )

    def position_units(self, asset, shares):
        holding = self.holdings.get(asset)
        if holding and holding[0] == shares:
            return canonical_decimal(holding[1])
        return None

    def observe(self, events):
        # The ledger mutates once per parent order, even when several child fills are published.
        orders = defaultdict(dict)
        for fill in events.get("strategy_fills", ()):
            day = orders[fill["session"]]
            key = (
                fill["side"],
                fill["instrument_id"],
                fill["order_id"],
                fill["raw_open"],
                fill["adjusted_open"],
            )
            day[key] = day.get(key, 0) + fill["quantity"]
        writeoffs = defaultdict(list)
        for row in events.get("strategy_adjustments", ()):
            if row["type"] == "terminal_delisting_writeoff":
                writeoffs[row["session"]].append(row["instrument_id"])
        decisions = defaultdict(list)
        if self.builtin_take_profit:
            for decision in events.get("strategy_framework", ()):
                risk = decision["risk_adjustment"] or {}
                decisions[decision["decision_session"]].extend(
                    obs for obs in risk.get("observations", ()) if obs["reason"] == "take_profit"
                )
        for day in sorted(orders.keys() | writeoffs.keys() | decisions.keys()):
            sold = set()
            for (side, asset, _, raw, adjusted), quantity in orders[day].items():
                if side == "sell":
                    sold.add(asset)
                self._apply(side, asset, quantity, Decimal(raw), Decimal(adjusted))
            for asset in writeoffs[day]:
                self.holdings.pop(asset, None)
                self.cycles.pop(asset, None)
            for decision in decisions[day]:
                asset = decision["instrument_id"]
                if decision["cycle_ended"]:
                    self.cycles.pop(asset, None)
                else:
                    self._record_cycle(asset, asset in sold)

    def _apply(self, side, asset, quantity, raw, adjusted):
        shares, units = self.holdings.get(asset, (0, Decimal(0)))
        balance = shares + quantity if side == "buy" else shares - quantity
        if balance < 0:
            raise ValueError("Fill exceeds the available shares of " + asset)
        if balance == 0:
            del self.holdings[asset]
            self.cycles.pop(asset, None)
            return
        self.holdings[asset] = (
            balance,
            self.units_after_fill(side, units, shares, quantity, raw, adjusted),
        )

    def _record_cycle(self, asset, sold):
        if asset not in self.holdings:
            raise ValueError("Missing holding for archived take-profit cycle of " + asset)
        units = self.holdings[asset][1]
        value = canonical_decimal(units)
        cycle = self.cycles.setdefault(
            asset,
            {
                "baseline_adjusted_units": value,
                "last_adjusted_units": value,
                "executed_reduction_units": "0",
            },
        )
        if sold:
            with localcontext(ACCOUNTING_CONTEXT):
                reduction = max(Decimal(0), Decimal(cycle["last_adjusted_units"]) - units)
                cycle["executed_reduction_units"] = canonical_decimal(
                    Decimal(cycle["executed_reduction_units"]) + reduction
                )
        cycle["last_adjusted_units"] = value
