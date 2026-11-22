"""Describe and query the immutable factor summaries published by the worker."""

from __future__ import annotations

import json
from copy import deepcopy
from functools import cache
from importlib.resources import files

from thesistrace.publication import JsonPayload
from thesistrace.research_run.models import FrozenResearchPlan


@cache
def report_tables() -> dict[str, dict]:
    return json.loads(files(__package__).joinpath("report-tables.json").read_bytes())


def factor_report(frozen: FrozenResearchPlan, periods: list[dict]) -> JsonPayload:
    task = frozen.definition["task"]
    horizons = task["label"]["holding_sessions"]
    selection = task["metrics"]
    window = {
        "from": frozen.run["period"]["decision_from"],
        "to": frozen.run["period"]["decision_to"],
    }
    full = {p["horizon"]: p for p in periods if p["granularity"] == "all"}
    coverage = full[horizons[0]]["coverage"]
    algorithms = {
        "mean_daily_rank_ic": (
            "Daily Spearman rank correlation, averaged across valid sessions.",
            "factor_summary",
        ),
        "quintile_returns": (
            "Daily equal-weight forward returns by average rank in five groups.",
            "factor_quantile_returns",
        ),
    }
    metrics = [
        {
            "key": {"id": name, "version": "1"},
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
                    "metric_version": "1",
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
    for name in (
        "factor_summary",
        "factor_daily_stats",
        "factor_missing_counts",
        "factor_quantile_returns",
        "factor_samples",
    ):
        if name == "factor_quantile_returns" and "quintile_returns" not in selection:
            continue
        descriptor = deepcopy(report_tables()[name])
        if name == "factor_daily_stats" and "mean_daily_rank_ic" not in selection:
            descriptor["columns"] = [
                column
                for column in descriptor["columns"]
                if column["name"] not in ("rank_ic", "reason")
            ]
            descriptor["default_select"] = [column["name"] for column in descriptor["columns"]]
        tables.append(
            {
                **descriptor,
                "window": window,
                "availability": "available",
                "evidence_ref": None,
                "expires_at": None,
            }
        )
    return JsonPayload(
        {
            "metrics": metrics,
            "tables": tables,
            "summary": rows,
            "coverage": {
                "window": window,
                "eligible": coverage["alpha_candidate_count"],
                "paired": coverage["sample_count"] if len(horizons) == 1 else None,
                "valid_sessions": rows[0]["valid_sessions"] if len(rows) == 1 else None,
            },
        }
    )
