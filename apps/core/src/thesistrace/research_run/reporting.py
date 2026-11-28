"""Describe and query the immutable factor summaries published by the worker."""

from __future__ import annotations

import json
from copy import deepcopy
from decimal import Decimal
from functools import cache
from importlib.resources import files

from thesistrace.publication import JsonPayload
from thesistrace.research_kernel.strategy import strategy_event_id
from thesistrace.research_run.models import FrozenResearchPlan


@cache
def report_tables() -> dict[str, dict]:
    return json.loads(files(__package__).joinpath("report-tables.json").read_bytes())


def published_metric_values(report):
    """The query index and the report use the same published scalar observations."""
    values = []
    for row in report["summary"]:
        if row["reason"] == "grouped_result":
            continue
        key = {
            "id": row["metric_id"], "version": row["metric_version"],
            "period": {"from": row["period_from"], "to": row["period_to"]},
        }
        if "horizon_sessions" in row:
            key["horizon_sessions"] = row["horizon_sessions"]
        values.append(
            {"key": key, "unit": row["unit"], "value": row["value"], "reason": row["reason"]}
        )
    return values


def continue_portfolio_report(report, previous, first_session, last_session, terminal):
    """Keep the closing return and benchmark bases across manual tracking advances."""
    report["previous_close_nav"] = previous["closing_nav"]
    baseline = previous["benchmark_baseline"]
    report["benchmark_baseline"] = baseline
    report["return_baseline"] = previous["return_baseline"]
    basis = baseline["level"] if baseline else None
    level = report["benchmark_levels"].get(last_session)
    for metric in report["summary"]:
        metric["period_from"] = first_session
        if metric["metric_id"] == "total_return":
            amount = Decimal(report["return_baseline"]["net_asset_value"])
            metric["value"] = float(Decimal(terminal["net_nav"]) / amount - 1)
        if metric["metric_id"] == "benchmark_return":
            metric["value"] = (
                float(Decimal(level) / Decimal(str(basis)) - 1) if level and basis else None
            )
            metric["reason"] = "benchmark_close_unavailable" if metric["value"] is None else None
    report["coverage"]["window"]["from"] = first_session
    for table in report["tables"]:
        if table["name"] in {"portfolio_summary", "portfolio_daily_account", "input_versions"}:
            table["window"]["from"] = first_session


def factor_report(
    frozen: FrozenResearchPlan, periods: list[dict], *, report_counts: dict[int, dict] | None = None
) -> JsonPayload:
    task = frozen.definition["task"]
    horizons = task["label"]["holding_sessions"]
    selection = task["metrics"]
    window = {
        "from": frozen.run["period"]["decision_from"],
        "to": frozen.run["period"]["decision_to"],
    }
    full = {p["horizon"]: p for p in periods if p["granularity"] == "all"}
    coverage = full[horizons[0]]["coverage"]
    # Retained workspace migration also uses this builder to reconstruct archived manifests.
    period_summary = report_counts is not None
    group_table = "factor_quantile_summary" if period_summary else "factor_quantile_returns"
    group_method = (
        "Daily equal-weight group forward returns, averaged across each group's valid signal dates."
        if period_summary else "Daily equal-weight forward returns by average rank in five groups."
    )
    algorithms = {
        "mean_daily_rank_ic": (
            "Daily Spearman rank correlation, averaged across valid sessions.",
            "factor_summary",
        ),
        "quintile_returns": (group_method, group_table),
    }
    versions = {"mean_daily_rank_ic": "1", "quintile_returns": "2" if period_summary else "1"}
    metrics = [
        {
            "key": {"id": name, "version": versions[name]},
            "unit": "ratio",
            "minimum_pairs": 30,
            "method": algorithms[name][0],
            "result_table": algorithms[name][1],
        }
        for name in selection
    ]
    rows = []
    for name in selection:
        for horizon in horizons:
            observation = full[horizon]
            grouped = name == "quintile_returns"
            count_key = "quantile_valid_session_count" if grouped else "rank_ic_valid_session_count"
            value = None if grouped else observation["summary"]["rank_ic"]["mean"]
            rows.append(
                {
                    "metric_id": name,
                    "metric_version": versions[name],
                    "horizon_sessions": horizon,
                    "period_from": window["from"],
                    "period_to": window["to"],
                    "value": value,
                    "unit": "ratio",
                    "valid_sessions": observation["coverage"][count_key],
                    "reason": "grouped_result"
                    if grouped
                    else ("no_valid_sessions" if value is None else None),
                }
            )
    tables = []
    if period_summary:
        names = [item["table"] for item in frozen.evidence_policy["tables"]]
    else:
        names = [
            "factor_summary", "factor_daily_stats", "factor_missing_counts", group_table,
            "factor_samples",
        ]
    for name in names:
        if name == group_table and "quintile_returns" not in selection:
            continue
        descriptor = deepcopy(report_tables()[name])
        if name == "factor_daily_stats":
            if period_summary and "mean_daily_rank_ic" not in selection:
                continue
            if period_summary:
                selected_columns = ["session", "horizon_sessions", "rank_ic"]
            elif "mean_daily_rank_ic" not in selection:
                selected_columns = ["session", "horizon_sessions", "eligible", "scored",
                                    "labeled", "paired"]
            else:
                selected_columns = None
            if selected_columns is not None:
                descriptor["columns"] = [
                    column for column in descriptor["columns"] if column["name"] in selected_columns
                ]
                descriptor["default_select"] = selected_columns
        tables.append(
            {
                **descriptor,
                "window": window,
                "availability": "available",
                "evidence_ref": None,
                "expires_at": None,
            }
        )
    period_rows = {}
    if report_counts is not None:
        period_rows["factor_coverage"] = [
            {
                "horizon_sessions": horizon,
                "eligible": full[horizon]["coverage"]["alpha_candidate_count"],
                "scored": full[horizon]["coverage"]["alpha_sample_count"],
                "labeled": report_counts[horizon]["labeled"],
                "paired": full[horizon]["coverage"]["sample_count"],
            }
            for horizon in horizons
        ]
        if "quintile_returns" in selection:
            period_rows[group_table] = [
                {
                    "horizon_sessions": horizon,
                    "quantile": group,
                    "mean_return": full[horizon]["summary"]["quantile_returns"][f"q{group}"],
                    "valid_sessions": report_counts[horizon]["group_valid_sessions"][group],
                }
                for horizon in horizons for group in range(1, 6)
            ]
    return JsonPayload(
        {
            "metrics": metrics,
            "tables": tables,
            "summary": rows,
            **({"period_rows": period_rows} if period_rows else {}),
            "coverage": {
                "window": window,
                "eligible": coverage["alpha_candidate_count"],
                "paired": coverage["sample_count"] if len(horizons) == 1 else None,
                "valid_sessions": rows[0]["valid_sessions"] if len(rows) == 1 else None,
            },
        }
    )


def portfolio_report(
    frozen, final_values, sessions, buys_on, config, closing_nav, drawdown, closing_cash
):
    benchmark_levels = config.get("benchmark_levels", {})
    partial = config.get("settled_at")
    terminal = final_values["terminal_strategy_state"]
    summary = final_values["strategy_summary"]
    metrics = summary["metrics"]
    end = sessions[-2] if partial else terminal["session"]
    last_valued = end + "T15:00:00+08:00"
    at = partial or last_valued
    account_day = terminal["last_daily_observation"]
    if config.get("dynamic_cutoff"):
        at = account_day.get("open_as_of") or last_valued
    start = sessions[0]
    window = {"from": start, "to": at[:10]}
    valuation_window = {"from": start, "to": end}
    table_windows = {
        "terminal_holdings": {"from": at[:10], "to": at[:10]},
        "portfolio_daily_account": valuation_window,
        "portfolio_return_curve": valuation_window,
    }
    initial = Decimal(summary["initial_cash_cny"])
    baseline_at = config.get("starting_portfolio", {}).get("as_of")
    benchmark_at = baseline_at or start + "T15:00:00+08:00"
    basis = benchmark_levels.get(benchmark_at[:10])
    last = benchmark_levels.get(end)
    benchmark_reason = "benchmark_close_unavailable" if basis is None or last is None else None
    values = {
        "total_return": (
            "1",
            "ratio",
            float(closing_nav / initial - 1),
            "Last closing net assets divided by initial equity, minus one.",
        ),
        "max_drawdown": (
            "1",
            "ratio",
            float(drawdown),
            "Maximum decline from a previous closing equity peak.",
        ),
        "turnover": (
            "1",
            "ratio",
            metrics["turnover"]["average_rebalance"],
            "Mean one-way turnover per rebalance.",
        ),
        "total_fees": (
            "1",
            "CNY",
            metrics["transaction_costs"]["cumulative_amount"],
            "Total settled transaction fees.",
        ),
        "benchmark_return": (
            "close-1",
            "ratio",
            float(Decimal(last) / Decimal(basis) - 1) if not benchmark_reason else None,
            "CSI 300 closing index return from the fixed benchmark baseline.",
        ),
    }
    if "forward_plan_ref" not in config:
        values["net_cagr"] = (
            "1",
            "ratio",
            metrics["net_cagr"],
            "Compound annual growth of net assets after costs, "
            "using 252 trading intervals per year.",
        )
    tables = frozen.evidence_policy["tables"]
    closing_valuation = (
        {
            "net_asset_value": f"{closing_nav:.2f}",
            "cash": f"{closing_cash:.2f}",
            "positions_value": f"{closing_nav - closing_cash:.2f}",
        }
        if any(item["table"] == "portfolio_return_curve" for item in tables)
        else None
    )
    return JsonPayload(
        {
            "tables": [
                {
                    **report_tables()[item["table"]],
                    "window": table_windows.get(item["table"], window),
                    "availability": "available",
                    "expires_at": None,
                    "evidence_ref": None,
                }
                for item in tables
            ],
            "metrics": [
                {
                    "key": {"id": key, "version": version},
                    "unit": unit,
                    "minimum_pairs": None,
                    "method": method,
                    "result_table": "portfolio_summary",
                }
                for key, (version, unit, _, method) in values.items()
            ],
            "summary": [
                {
                    "metric_id": key,
                    "metric_version": version,
                    "period_from": start,
                    "period_to": at[:10] if key in {"total_fees", "turnover"} else end,
                    "value": value,
                    "unit": unit,
                    "reason": benchmark_reason
                    if key == "benchmark_return"
                    else "annualization_unavailable"
                    if key == "net_cagr" and value is None
                    else "no_rebalance"
                    if value is None
                    else None,
                }
                for key, (version, unit, value, _) in sorted(values.items())
            ],
            "coverage": {
                "window": window,
                "eligible": None,
                "paired": None,
                "valid_sessions": None,
            },
            "account_snapshot": {
                "currency": "CNY",
                "as_of": at,
                "cash": format(Decimal(terminal["net_cash"]), ".2f"),
            },
            "last_valued_at": last_valued,
            **({"closing_valuation": closing_valuation} if closing_valuation is not None else {}),
            "valuation_basis": "session_close",
            "return_baseline": {"as_of": baseline_at, "net_asset_value": format(initial, ".2f")},
            "benchmark_baseline": {
                "id": "csi300-price-index-close",
                "as_of": benchmark_at,
                "level": float(basis) if basis is not None else None,
                "reason": None if basis is not None else "benchmark_close_unavailable",
            },
            "benchmark_levels": benchmark_levels,
            "locked_shares": buys_on(at[:10]),
            "pending_assets": pending_assets(terminal),
            "pending_target_id": (
                strategy_event_id(
                    "target",
                    terminal["contract_checksum"],
                    terminal["pending_target"]["decision_session"],
                )
                if terminal["pending_target"] is not None
                else None
            ),
        }
    )

def pending_assets(terminal):
    target = terminal["pending_target"]
    if target is None:
        return []
    observed = terminal["last_daily_observation"]
    if "pending_open_assets" in observed:
        return observed["pending_open_assets"]
    allocation = target["allocation"] or {}
    assets = set(allocation.get("instrument_ids", ())) | set(target["position_limits"])
    if allocation.get("mode") == "rebalance":
        retained = set(allocation.get("retained_instrument_ids", ()))
        assets.update(p["instrument_id"] for p in terminal["positions"]
                      if p["instrument_id"] not in retained)
    return sorted(assets)
