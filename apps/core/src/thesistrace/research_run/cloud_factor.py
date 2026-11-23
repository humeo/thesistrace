"""Run a Gateway-frozen factor on the pinned generation using the research kernel."""

from collections.abc import Callable
from datetime import datetime, timedelta

from thesistrace.alpha_language import alpha_language
from thesistrace.alpha_language.requirements import expression_requirements
from thesistrace.data.generation_store import MountedGenerationStore
from thesistrace.research_kernel.factor import prepare_columnar_forward_labels
from thesistrace.research_kernel.factor_periods import FactorPeriodAccumulator
from thesistrace.research_kernel.kernel_run import RunInput
from thesistrace.research_kernel.numeric import NUMERIC_CONTRACT_ID
from thesistrace.research_kernel.research_chunks import (
    AlphaFactorExecutionBinding,
    empty_alpha_factor_continuation,
    execute_alpha_factor_chunk,
)
from thesistrace.research_run.models import FrozenResearchPlan
from thesistrace.research_run.reporting import factor_report
from thesistrace.research_run.reports import factor_day_rows
from thesistrace.research_run.service import SEMANTIC_VERSIONS


def calculate_factor(
    store: MountedGenerationStore, dataset: dict, frozen: dict, check: Callable
) -> tuple:
    if (
        frozen["run"]["data_ref"] != dataset["data_ref"]
        or frozen["plan"]["catalog_ref"] != dataset["catalog_ref"]
    ):
        raise ValueError("Task does not match the immutable dataset")
    definition = FrozenResearchPlan(
        plan_ref=frozen["plan_ref"],
        definition=frozen["plan"],
        run=frozen["run"],
        resolved_signals=frozen["resolved_signals"],
        compile_hash=frozen["compile_hash"],
        derived_from=frozen.get("derived_from"),
        evidence_policy=frozen["evidence_policy"],
    )
    subject = definition.resolved_signals["subject"]["definition"]
    compiled = alpha_language.compile(subject["expression"])
    requirements = expression_requirements(compiled)
    calendar = dataset["research_sessions"]
    period = definition.run["period"]
    first, last = (calendar.index(period[key]) for key in ("decision_from", "decision_to"))
    if last < first or first < requirements.effective_lookback:
        raise ValueError("Task exceeds the available calculation period")
    generation = dataset["generation_sha256"]
    samples = [] if definition.run["evidence_level"] == "detailed" else None
    labels = definition.factor_labels
    check()
    data = store.read_columnar_slice(
        generation,
        sessions=calendar[first - requirements.effective_lookback : last + 1],
        universe_name=subject["universe_ref"],
        neutralization=subject["neutralization"],
        field_bindings=requirements.field_bindings,
        require_industry=requirements.require_industry,
        fact_instrument_ids=frozenset(),
    )
    run = RunInput(
        research_data=data,
        alpha_expression=compiled.expression,
        field_bindings=requirements.field_bindings,
        effective_lookback=requirements.effective_lookback,
        universe=subject["universe_ref"],
        neutralization=subject["neutralization"],
        research_kind="factor_evaluation",
        strategy=None,
        research_start_session=period["decision_from"],
        research_end_session=period["decision_to"],
        factor_labels=labels,
    )
    outcome = execute_alpha_factor_chunk(
        run_input=run,
        binding=AlphaFactorExecutionBinding.from_run_input(
            run,
            data_generation_id=generation,
            numeric_execution_contract=NUMERIC_CONTRACT_ID,
            semantic_versions=SEMANTIC_VERSIONS,
        ),
        research_data=data,
        research_sessions=tuple(calendar[first : last + 1]),
        forward_labels=prepare_columnar_forward_labels(
            data, rules=labels, cancellation_check=check
        ),
        continuation=empty_alpha_factor_continuation(horizons=labels.holding_sessions),
        final_chunk=True,
        collect_samples=samples.extend if samples is not None else None,
        cancellation_check=check,
    )
    days = outcome.factor_daily_observations_snapshot()
    periods = FactorPeriodAccumulator()
    periods.add(days)
    return factor_report(definition, periods.finish()).value, days, samples


def stage_factor(claim: dict, result: tuple, published_at: datetime, write: Callable) -> str:
    report, days, samples = result
    frozen = claim["frozen"]
    ref = "result_" + claim["lease_id"]
    prefix = claim["publish_prefix"]
    descriptors = report["tables"]
    files = {}
    keys = {}
    for table in descriptors:
        name = table["name"]
        if table["kind"] == "evidence":
            table["evidence_ref"] = name + "." + ref
            if samples is None:
                table["availability"] = "not_recorded"
                continue
            table["expires_at"] = (published_at + timedelta(days=7)).isoformat()
            values = samples
        elif name == "factor_summary":
            values = report["summary"]
        else:
            values = factor_day_rows(days, name)
        columns = [c["name"] for c in table["columns"]]
        rows = [{"values": {col: row[col] for col in columns}} for row in values]
        if name == "factor_daily_stats":
            for item in rows:
                item["evidence_ref"] = "factor_samples." + ref
        page = {
            "view": "rows",
            "result_ref": ref,
            "table": name,
            "columns": table["columns"],
            "coverage": report["coverage"],
            "rows": rows,
            "next_cursor": None,
        }
        keys[name] = prefix + name + ".json"
        files[name] = write(keys[name], page)
    manifest = {
        "view": "manifest",
        "result_ref": ref,
        "plan_ref": frozen["plan_ref"],
        "data_ref": frozen["run"]["data_ref"],
        "kind": "factor_evaluation",
        "owner": {"kind": "experiment", "experiment_id": claim["experiment_id"]},
        "published_at": published_at.isoformat(),
        "tables": descriptors,
        "metrics": report["metrics"],
        "coverage": report["coverage"],
        "account_snapshot": None,
    }
    write(prefix + "manifest.json", {"manifest": manifest, "table_files": keys, "files": files})
    return ref
