"""Derive public definitions from the versioned, immutable pre-cutover run input."""

from decimal import Decimal
from hashlib import sha256

from thesistrace.publication.serialization import canonical_json_bytes
from thesistrace.research_authoring.catalog import MARKET_RULES_REF, cost_models, definitions
from thesistrace.research_authoring.experiments import evidence_policy
from thesistrace.research_authoring.plans import definition_ref
from thesistrace.research_authoring.programs import MODULES, RUNTIME_REF
from thesistrace.research_run.models import FrozenResearchPlan


def historical_plan(value, data_ref):
    if value.get("research_plan"):
        return FrozenResearchPlan.model_validate(value["research_plan"])
    catalog = definitions()[0]
    resolved = {}
    rules = {}
    signal = None
    if value.get("formula_source") is not None:
        signal = {
            "expression": value["formula_source"],
            "neutralization": value["neutralization"] or "none",
            "universe_ref": value["universe"],
            "decision_at": "after_close",
            "direction": "higher_is_better",
            "missing": "exclude_and_count",
        }

    def record_signal(name):
        if signal is None:
            raise ValueError("Original formula source is unavailable")
        ref = definition_ref("signal", {"catalog_ref": catalog, "definition": signal})
        resolved[name] = {"signal_ref": ref, "definition": signal, "catalog_ref": catalog}
        return {"signal_ref": ref}

    facts = value["data_admission"]
    run = {
        "data_ref": data_ref,
        "period": {
            "decision_from": facts["first_research_session"],
            "decision_to": facts["last_research_session"],
            "observe_through": facts["last_research_session"] + "T15:00:00+08:00",
        },
    }
    if value["research_kind"] == "factor_evaluation":
        run["evidence_level"] = "standard"
        task = {
            "kind": "factor_evaluation",
            "signal": record_signal("subject"),
            "label": {
                "price": "adjusted_open",
                "entry_offset_sessions": 1,
                "holding_sessions": [1, 5, 20],
            },
            "metrics": ["mean_daily_rank_ic", "quintile_returns"],
        }
    else:
        strategy = value["strategy"]
        amount = Decimal(strategy["initial_cash_cny"])
        run["initial_state"] = {"kind": "cash", "currency": "CNY", "amount": format(amount, ".2f")}
        costs = {k: Decimal(v) for k, v in value["costs"].items()}
        cost = next(
            (
                ref
                for ref, model in cost_models().items()
                if {k: Decimal(v) for k, v in model.model_dump().items()} == costs
            ),
            None,
        )
        if cost is None:
            terms = value["costs"]
            cost = definition_ref("cost", terms)
            rules[cost] = terms
        schedule = {"at": "after_close", "rule": "every_session"}
        if strategy["kind"] == "direct":
            policy = {
                "kind": "direct_python",
                "universe_ref": value["universe"],
                "program": {"runtime_ref": RUNTIME_REF, "source": strategy["program"]["source"]},
            }
        elif strategy["kind"] == "framework":
            modules = {}
            names = {implementation: ref for ref, (_, implementation, _, _) in MODULES.items()}
            for slot, module in strategy["modules"].items():
                if isinstance(module, dict) and module.get("kind") == "python":
                    modules[slot] = {
                        "kind": "python",
                        "program": {
                            "runtime_ref": RUNTIME_REF,
                            "source": module["program"]["source"],
                        },
                    }
                    continue
                if slot in {"portfolio_construction", "risk_management"} and (
                    isinstance(module, dict)
                    or slot == "portfolio_construction"
                    and (
                        strategy["selection_every_sessions"] != 1
                        or strategy["weighting"] != "equal_weight"
                        or strategy["exposure_source"].strip() not in {"1", "1.0"}
                    )
                ):
                    terms = {"slot": slot, "implementation": module, "settings": {}}
                    if slot == "portfolio_construction":
                        terms["settings"] = {
                            "holdings_count": strategy["holdings_count"],
                            "selection_every_sessions": strategy["selection_every_sessions"],
                            "exposure_expression": strategy["exposure_source"],
                            "weighting": strategy["weighting"],
                            "volatility_window": strategy["volatility_window"],
                        }
                    identity = definition_ref("module", terms)
                    rules[identity] = terms
                    modules[slot] = {"kind": "registered", "module_ref": identity, "params": {}}
                    continue
                if not isinstance(module, str) or module not in names:
                    raise ValueError(f"Unknown original {slot} module")
                params = {}
                if slot == "alpha":
                    params = {"signal": "alpha"}
                if slot == "portfolio_construction":
                    params = {"k": strategy["holdings_count"]}
                modules[slot] = {
                    "kind": "registered",
                    "module_ref": names[module],
                    "params": params,
                }
            policy = {
                "kind": "framework",
                "universe_ref": value["universe"],
                "modules": modules,
                "signals": {"alpha": record_signal("alpha")} if signal else {},
            }
        else:
            raise ValueError("Unsupported original strategy type")
        if strategy["execution"] != "next_open_full_fill":
            raise ValueError("Original execution clock has no matching market convention")
        task = {
            "kind": "strategy_backtest",
            "strategy": {
                "schedule": schedule,
                "policy": policy,
                "execution": {
                    "at": "next_open",
                    "market_rules_ref": MARKET_RULES_REF,
                    "cost_model_ref": cost,
                    "unfilled": "cancel_remainder",
                },
            },
        }
    plan = {"language_version": 1, "catalog_ref": catalog, "task": task}
    origin = value.get("rerun_origin")
    source = (
        {"kind": "forward_result", "result_ref": origin["source_checkpoint_manifest_sha256"]}
        if origin and origin.get("source_checkpoint_manifest_sha256")
        else {"kind": "experiment", "experiment_id": origin["source_run_id"]}
        if origin
        else None
    )
    context = {"mode": "historical", "run": run}
    digest = sha256(
        canonical_json_bytes({"plan": plan, "context": context, "resolved_signals": resolved})
    ).hexdigest()
    # Archived manifests reference the original daily-account and factor evidence formats.
    policy = evidence_policy(task, tracking=True)
    if task["kind"] == "factor_evaluation":
        names = ["factor_summary", "factor_daily_stats", "factor_missing_counts"]
        if "quintile_returns" in task["metrics"]:
            names.append("factor_quantile_returns")
        level = run["evidence_level"]
        if level == "detailed":
            names.append("factor_samples")
        policy = {
            "level": level,
            "tables": [
                {"table": name, "retention_days": 7 if name == "factor_samples" else None,
                 "renewable": False}
                for name in names
            ],
        }
    return FrozenResearchPlan(
        plan_ref=definition_ref("plan", plan),
        definition=plan,
        run=run,
        resolved_signals=resolved,
        resolved_rules=rules,
        compile_hash=digest,
        derived_from=source,
        evidence_policy=policy,
    )


def archived_portfolio(
    frozen, sessions, terminal, metrics, *, initial, baseline_at, cutoff, locked, pending_assets=()
):
    """Preserve the actual post-open observation, published metrics and settlement."""
    from thesistrace.research_run.reporting import report_tables

    first, last = sessions[0], sessions[-1]
    baseline = {"as_of": baseline_at, "net_asset_value": format(Decimal(initial), ".2f")}
    window = {"from": first, "to": last}
    published = [
        (
            "total_return",
            metrics["net_cumulative_return"],
            "ratio",
            "Published cumulative post-open return.",
        ),
        (
            "max_drawdown",
            metrics["maximum_drawdown"]["value"],
            "ratio",
            "Published maximum post-open equity drawdown.",
        ),
        (
            "total_fees",
            metrics["transaction_costs"]["cumulative_amount"],
            "CNY",
            "Published cumulative transaction costs.",
        ),
        (
            "turnover",
            metrics["turnover"]["average_rebalance"],
            "ratio",
            "Published average one-way turnover per rebalance.",
        ),
    ]
    return {
        "valuation_basis": "post_open",
        "last_valued_at": cutoff,
        "return_baseline": baseline,
        "benchmark_baseline": None,
        "benchmark_levels": {},
        "locked_shares": locked,
        "pending_assets": list(pending_assets),
        "pending_target_id": None,
        "account_snapshot": {
            "as_of": cutoff,
            "cash": format(Decimal(terminal["net_cash"]), ".2f"),
            "currency": "CNY",
        },
        "coverage": {"window": window, "eligible": None, "paired": None, "valid_sessions": None},
        "metrics": [
            {
                "key": {"id": name, "version": "1"},
                "unit": unit,
                "method": method,
                "minimum_pairs": None,
                "result_table": "portfolio_summary",
            }
            for name, _, unit, method in published
        ],
        "summary": [
            {
                "metric_id": name,
                "metric_version": "1",
                "period_from": first,
                "period_to": last,
                "value": v,
                "unit": unit,
                "reason": "no_rebalance" if v is None else None,
            }
            for name, v, unit, _ in published
        ],
        "tables": [
            {
                **report_tables()[item["table"]],
                "window": {"from": last, "to": last}
                if item["table"] == "terminal_holdings"
                else window,
                "availability": "available",
                "evidence_ref": None,
                "expires_at": None,
            }
            for item in frozen.evidence_policy["tables"]
        ],
    }
