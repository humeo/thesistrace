"""Execute an admitted portfolio against its mounted generation and publish its account."""

import json
from bisect import bisect_right
from datetime import UTC, date, datetime
from decimal import localcontext
from hashlib import sha256
from tempfile import TemporaryFile

from thesistrace.alpha_language import alpha_language
from thesistrace.benchmark.snapshot import decode_snapshot
from thesistrace.data.admission import snapshot_from_generation
from thesistrace.data.exchange_calendar import exchange_sessions
from thesistrace.data.published_dataset import read_published_benchmark
from thesistrace.publication.serialization import canonical_json_bytes
from thesistrace.research_authoring.experiments import strategy_command
from thesistrace.research_authoring.plans import handover_portfolio, strategy_observation
from thesistrace.research_authoring.programs import compile_program_policy
from thesistrace.research_kernel.numeric import ACCOUNTING_CONTEXT
from thesistrace.research_kernel.research_chunks import validated_research_continuation
from thesistrace.research_run.cloud_table import stage_table
from thesistrace.research_run.evidence import ResultEvidence
from thesistrace.research_run.execution import calculate_generation_chunks
from thesistrace.research_run.models import FrozenResearchPlan
from thesistrace.research_run.reporting import continue_portfolio_report
from thesistrace.research_run.reports import (
    execution_event_rows,
    portfolio_daily_rows,
    portfolio_return_rows,
    terminal_holdings_rows,
)
from thesistrace.research_run.service import (
    DEFAULT_RESEARCH_EXECUTION_MEMORY_BYTES,
    _admitted_input,
)


def run_portfolio(claim, store, dataset, read, write, check):
    data = claim["frozen"]
    generation = dataset["generation_sha256"]
    if (
        data["run"]["data_ref"] != dataset["data_ref"]
        or data["plan"]["catalog_ref"] != dataset["catalog_ref"]
    ):
        raise ValueError("Portfolio and data manifest differ")
    frozen = FrozenResearchPlan(
        plan_ref=data["plan_ref"],
        definition=data["plan"],
        run=data["run"],
        resolved_signals=data["resolved_signals"],
        resolved_rules=data.get("resolved_rules", {}),
        compile_hash=data["compile_hash"],
        evidence_policy=data["evidence_policy"],
        derived_from=data.get("derived_from"),
    )
    levels = {}
    if digest := dataset.get("benchmark_sha256"):
        content = read_published_benchmark(store.root, digest)
        if sha256(content).hexdigest() != digest:
            raise ValueError("Benchmark does not match the frozen generation")
        levels = {
            item.session: item.close_level
            for item in decode_snapshot(content).levels
            if item.close_level is not None
        }

    def closes(start, end):
        return {day: level for day, level in levels.items() if start <= day <= end}

    snapshot = snapshot_from_generation(
        store, store.open_admission(generation), dataset["data_ref"], closes
    )
    run = frozen.run
    strategy = frozen.definition["task"]["strategy"]
    portfolio = None
    if source := data.get("source_account"):
        original = json.loads(read(source["key"], source["etag"]))
        if (
            original["account"]["as_of"] != source["as_of"]
            or original["account"]["account_ref"] != source["account_ref"]
            or original["data_ref"] != source["data_ref"]
        ):
            raise ValueError("Source settled account differs from its receipt")

        def price_basis(day, assets):
            return store.position_scale_changes_from_basis(
                original["position_basis"], generation, day, assets
            )

        with localcontext(ACCOUNTING_CONTEXT):
            portfolio = handover_portfolio(
                original["account"],
                original["positions"],
                snapshot,
                run,
                source["data_ref"],
                price_basis,
            )
    program = compile_program_policy(
        strategy["policy"], frozen.resolved_signals, frozen_rules=frozen.resolved_rules
    )
    observation = strategy_observation(snapshot, strategy, run["period"])
    common = {
        "request_id": claim.get("advance_id") or claim["experiment_id"],
        "folder_id": "folder_default",
        "name": None,
        "hypothesis": None,
        "start_date": run["period"]["decision_from"],
        "end_date": observation["end"],
    }
    command, frozen = strategy_command(frozen, common, observation, portfolio, closes, program)
    track = claim.get("forward_test_id")
    previous = None
    if track:
        if predecessor := claim.get("checkpoint"):
            previous = json.loads(read(predecessor["key"], predecessor["etag"]))
            if (
                previous["forward_test_id"] != track
                or previous["result_ref"] != predecessor["result_ref"]
            ):
                raise ValueError("Tracking checkpoint identity differs from its publication")
        if frozen.program_terms is None:
            command = command.model_copy(
                update={"config": {**command.config, "forward_plan_ref": frozen.plan_ref}}
            )
        else:
            frozen = frozen.model_copy(
                update={
                    "program_terms": {**frozen.program_terms, "forward_plan_ref": frozen.plan_ref}
                }
            )
    compiled = alpha_language.compile(command.formula) if command.has_alpha else None
    immutable = _admitted_input(
        command,
        compiled,
        snapshot,
        research_plan=frozen,
        execution_memory_bytes=DEFAULT_RESEARCH_EXECUTION_MEMORY_BYTES,
    )

    def cancelled():
        check()
        return False

    evidence = ResultEvidence(immutable)
    if previous:
        evidence.restore_closing_performance(previous["closing_performance"])
    daily = []
    final = None
    with TemporaryFile() as events:
        for message in calculate_generation_chunks(
            store,
            generation,
            immutable,
            cancel_requested=cancelled,
            forward_continuation=(
                {
                    "state": previous["continuation"],
                    "position_basis": previous["position_basis"],
                }
                if previous
                else None
            ),
        ):
            chunk = message["chunk"]
            evidence.observe_portfolio_chunk(chunk)
            daily.extend(chunk["strategy_daily_observations"])
            events.write(
                canonical_json_bytes(
                    {
                        section: chunk["strategy_events"].get(section, [])
                        for section in (
                            "strategy_fills",
                            "strategy_orders",
                            "strategy_targets",
                            "strategy_execution_constraints",
                        )
                    }
                )
                + b"\n"
            )
            final = chunk["final_values"]
        if not final:
            raise ValueError("Strategy did not produce a closing account")
        report = evidence.portfolio_report(final).value
        terminal = final["terminal_strategy_state"]
        position_basis = store.position_basis(
            generation, report["account_snapshot"]["as_of"][:10],
            {p["instrument_id"] for p in terminal["positions"]},
        )
        checkpoint = None
        if track:
            period = run["period"]
            if previous:
                continue_portfolio_report(
                    report, previous, data["first_session"], period["decision_to"], terminal
                )
            key = claim["publish_prefix"] + "checkpoint.json"
            state = {
                "forward_test_id": track,
                "result_ref": "result_" + claim["lease_id"],
                "through_session": period["decision_to"],
                "generation_sha256": generation,
                "position_basis": position_basis,
                "continuation": validated_research_continuation(
                    chunk["continuation"], research_kind="strategy_backtest"
                ),
                "closing_performance": evidence.closing_performance(),
                "closing_nav": terminal["last_daily_observation"]["net_nav"],
                "return_baseline": report["return_baseline"],
                "benchmark_baseline": report["benchmark_baseline"],
            }
            checkpoint = {
                "key": key,
                "sha256": sha256(canonical_json_bytes(state)).hexdigest(),
                **write(key, state),
            }
        events.seek(0)
        stage_portfolio(
            claim, dataset, frozen, final, daily, report, events, write, position_basis, checkpoint
        )


def event_rows(events, report):
    for line in events:
        sections = json.loads(line)
        orders = {
            (row["session"], row["order_id"]): row["legal_quantity"]
            for row in sections["strategy_orders"]
        }

        rows = (
            row
            for section, items in sections.items()
            for item in items
            for row in execution_event_rows(section, item, report, orders.__getitem__)
        )
        yield from sorted(rows, key=lambda row: row["event_id"])


def stage_portfolio(
    claim, dataset, frozen, final, daily, report, events, write, position_basis, checkpoint,
):
    ref = "result_" + claim["lease_id"]
    prefix = claim["publish_prefix"]
    account = {**report["account_snapshot"], "account_ref": "account." + ref}
    positions = final["terminal_strategy_state"]["positions"]
    account_key = prefix + "account.json"
    account_file = write(
        account_key,
        {
            "account": account,
            "positions": positions,
            "position_basis": position_basis,
            "generation_sha256": dataset["generation_sha256"],
            "data_ref": dataset["data_ref"],
        },
    )
    values = {
        "portfolio_summary": report["summary"],
        "terminal_holdings": terminal_holdings_rows(positions, report),
        "execution_events": event_rows(events, report),
    }
    daily_window = (daily[0]["session"], report["last_valued_at"][:10])
    if checkpoint:
        values["portfolio_daily_account"] = portfolio_daily_rows(daily, report, *daily_window)
    else:
        values["portfolio_return_curve"] = portfolio_return_rows(daily, report, *daily_window)
    published_at = datetime.now(UTC).isoformat()
    if checkpoint:
        values["input_versions"] = [
            {
                "session": row["session"],
                "stage": "valuation",
                "revision": 1,
                "data_ref": dataset["data_ref"],
                "observed_at": row["session"] + "T15:00:00+08:00",
                "recorded_at": published_at,
                "observation_kind": "published_snapshot",
            }
            for row in daily
        ]
    files, keys = {}, {}
    for table in report["tables"]:
        name = table["name"]
        if table["kind"] == "evidence":
            table["evidence_ref"] = name + "." + ref
        keys[name] = prefix + name + ".json"
        files[name] = stage_table(
            keys[name],
            ref,
            table,
            values[name],
            report["coverage"],
            write,
            ordered=name == "execution_events",
        )
    manifest = {
        "view": "manifest",
        "result_ref": ref,
        "plan_ref": frozen.plan_ref,
        "data_ref": dataset["data_ref"],
        "kind": "strategy_backtest",
        "owner": (
            {"kind": "forward_test", "forward_test_id": claim["forward_test_id"]}
            if checkpoint
            else {"kind": "experiment", "experiment_id": claim["experiment_id"]}
        ),
        "published_at": published_at,
        "account_snapshot": account,
        **({"closing_valuation": report["closing_valuation"]} if not checkpoint else {}),
        **{
            k: report[k]
            for k in (
                "tables",
                "metrics",
                "coverage",
                "last_valued_at",
                "return_baseline",
                "benchmark_baseline",
                "valuation_basis",
            )
        },
    }
    calendar = exchange_sessions()
    next_index = bisect_right(calendar, date.fromisoformat(account["as_of"][:10]))
    next_day = calendar[next_index].isoformat() if next_index < len(calendar) else None
    write(
        prefix + "manifest.json",
        {
            "manifest": manifest,
            **({"checkpoint": checkpoint} if checkpoint else {}),
            "files": files,
            "table_files": keys,
            "account_file": {"key": account_key, "next_session": next_day, **account_file},
        },
    )
