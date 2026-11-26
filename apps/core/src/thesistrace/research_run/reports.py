"""Read a published result through its verified owner and immutable table definitions."""

from __future__ import annotations

import json
import re
from bisect import bisect_left
from datetime import date, datetime
from decimal import Decimal
from heapq import merge, nsmallest
from itertools import chain, groupby

from psycopg import OperationalError
from psycopg_pool import PoolTimeout
from pydantic import BaseModel, ConfigDict, RootModel, model_validator
from rfc3339_validator import validate_rfc3339

from thesistrace._paging import CollectionPagination, InvalidPageCursor, PageCapacityError
from thesistrace.publication import (
    Publication,
    PublicationNotFoundError,
    PublicationVerificationError,
)
from thesistrace.publication.payload_retention import PayloadRetention
from thesistrace.research_access import ResearchActor, ResearchScope
from thesistrace.research_contract import validate_tool_input
from thesistrace.research_errors import MissingInput, ResearchOperationError, ResourceId
from thesistrace.research_run.factor_result import read_factor_daily_page
from thesistrace.research_run.factor_samples import read_partition
from thesistrace.research_run.models import FrozenResearchPlan
from thesistrace.research_run.result import portfolio_observations, read_semantic_result_section
from thesistrace.research_run.versions import ResearchReferences
from thesistrace.strategy_evidence import event_partition_descriptors, read_strategy_event_partition


class ResultQuery(BaseModel):
    model_config = ConfigDict(extra="forbid")
    result_ref: ResourceId
    table: str | None = None
    select: list[str] | None = None
    where: dict | None = None
    limit: int = 20
    cursor: str | None = None

    @model_validator(mode="before")
    @classmethod
    def valid_request(cls, arguments):
        validate_tool_input("read_result", arguments)
        return arguments


class EvidenceQuery(BaseModel):
    model_config = ConfigDict(extra="forbid")
    evidence_ref: ResourceId
    select: list[str] | None = None
    where: dict | None = None
    limit: int = 20
    cursor: str | None = None

    @model_validator(mode="before")
    @classmethod
    def valid_request(cls, arguments):
        validate_tool_input("read_evidence", arguments)
        return arguments


class ResultRead(RootModel[dict]):
    pass


class DataRow(BaseModel):
    values: dict
    evidence_ref: str | None = None


def _timestamp_key(value: str) -> tuple[datetime, str]:
    # RFC 3339 permits arbitrary fractional precision. Trimming trailing zeroes
    # makes the digit strings comparable at any precision within a second.
    fraction = re.search(r"\.(\d+)", value)
    return datetime.fromisoformat(value).replace(microsecond=0), (
        fraction[1].rstrip("0") if fraction else ""
    )


def _validate_filter(column, predicate):
    path = "/where/" + column["name"]
    operator = "eq"
    if isinstance(predicate, dict):
        operator = "in" if "in" in predicate else "range"
    if operator not in column["filter_ops"]:
        raise ResearchOperationError("INVALID_INPUT", "Unsupported column predicate", path=path)

    def typed(value):
        if value is None:
            valid = column["nullable"] and operator != "range"
        elif column["type"] in {"integer", "number"}:
            valid = type(value) in ((int,) if column["type"] == "integer" else (int, float))
        else:
            valid = isinstance(value, str)
            if valid and column["type"] == "timestamp":
                if validate_rfc3339(value.replace("t", "T", 1)):
                    return _timestamp_key(value)
                valid = False
            if valid and column["type"] == "date":
                try:
                    valid = date.fromisoformat(value).isoformat() == value
                except ValueError:
                    valid = False
        if not valid:
            raise ResearchOperationError(
                "INVALID_INPUT", "Filter value has the wrong type", path=path
            )
        return value

    if operator == "eq":
        return typed(predicate)
    if operator == "in":
        return {"in": [typed(value) for value in predicate["in"]]}
    bounds = {name: typed(value) for name, value in predicate.items()}
    if "gte" in bounds and "lte" in bounds and bounds["gte"] > bounds["lte"]:
        raise ResearchOperationError("INVALID_INPUT", "Range boundaries are reversed", path=path)
    return bounds


def _overlaps(low, high, predicate):
    if not isinstance(predicate, dict):
        return predicate is not None and low <= predicate <= high
    if "in" in predicate:
        return any(v is not None and low <= v <= high for v in predicate["in"])
    return not (predicate.get("lte", high) < low or predicate.get("gte", low) > high)


def _matches(row, filters, timestamp_fields):
    for key, predicate in filters.items():
        value = row[key]
        if value is not None and key in timestamp_fields:
            value = _timestamp_key(value)
        if not isinstance(predicate, dict):
            if value != predicate:
                return False
        elif "in" in predicate:
            if value not in predicate["in"]:
                return False
        elif (
            value is None
            or ("lte" in predicate and value > predicate["lte"])
            or ("gte" in predicate and value < predicate["gte"])
        ):
            return False
    return True


def factor_day_rows(observations, table):
    for session, members in groupby(observations, key=lambda row: row["session"]):
        result = []
        days = list(members)
        if table == "factor_missing_counts":
            result.extend(
                {
                    "session": session,
                    "stage": "score",
                    "horizon_sessions": None,
                    "reason": reason,
                    "count": count,
                }
                for reason, count in days[0]["alpha_exclusions"].items()
            )
        for day in days:
            horizon = day["horizon"]
            coords = {"session": session, "horizon_sessions": horizon}
            missing = dict(day["label_exclusions"])
            for reason, count in day["unscored_label_exclusions"].items():
                missing[reason] = missing.get(reason, 0) + count
            if table == "factor_daily_stats":
                result.append(
                    {
                        **coords,
                        "eligible": day["alpha_candidate_count"],
                        "scored": day["alpha_sample_count"],
                        "labeled": day["alpha_candidate_count"] - sum(missing.values()),
                        "paired": day["sample_count"],
                        "rank_ic": day["rank_ic"],
                        "reason": day["correlation_reason"],
                    }
                )
            elif table == "factor_missing_counts":
                result.extend(
                    {
                        **coords,
                        "stage": "label",
                        "reason": "unmatured"
                        if reason == "right_censored_by_research_period_end"
                        else reason,
                        "count": n,
                    }
                    for reason, n in missing.items()
                )
            elif table == "factor_quantile_returns":
                for quantile in range(1, 6):
                    key = f"q{quantile}"
                    mean = day["quantile_returns"][key]
                    result.append(
                        {
                            **coords,
                            "quantile": quantile,
                            "paired": day["quantile_counts"][key],
                            "mean_return": mean,
                            "reason": day["quantile_reason"]
                            or ("empty_group" if mean is None else None),
                        }
                    )
        if table == "factor_missing_counts":
            result.sort(key=lambda row: (row["stage"], row["horizon_sessions"] or 0, row["reason"]))
        yield from result


class ResearchResults:
    def __init__(
        self,
        references: ResearchReferences,
        publication: Publication,
        pages: CollectionPagination,
        retention: PayloadRetention,
    ):
        self.references = references
        self._publication = publication
        self._pages = pages
        self._retention = retention

    def read(
        self, actor: ResearchActor, query: ResultQuery | EvidenceQuery, *, renew_detail: bool = True
    ) -> ResultRead:
        try:
            return self._read(actor, query, renew_detail=renew_detail)
        except PublicationNotFoundError as error:
            ref = (
                query.result_ref
                if isinstance(query, ResultQuery)
                else query.evidence_ref.partition(".")[2]
            )
            self._unavailable_or_deleted(ref, error)
        except (OperationalError, PoolTimeout, PublicationVerificationError) as error:
            raise ResearchOperationError(
                "TEMPORARILY_UNAVAILABLE", "Result storage is unavailable"
            ) from error
        except InvalidPageCursor as error:
            raise ResearchOperationError(
                "INVALID_INPUT", "Result cursor is invalid", path="/cursor"
            ) from error
        except PageCapacityError as error:
            raise ResearchOperationError(
                "ROW_TOO_LARGE", "A result row exceeds the page budget"
            ) from error

    def _unavailable_or_deleted(self, ref, error):
        # Collection may remove a manifest after the owner and version were observed.
        try:
            self.references.result_documents(ref)
        except (PublicationVerificationError, OperationalError, PoolTimeout) as cause:
            raise ResearchOperationError(
                "TEMPORARILY_UNAVAILABLE", "Result storage is unavailable"
            ) from cause
        raise ResearchOperationError(
            "TEMPORARILY_UNAVAILABLE", "Result storage is unavailable"
        ) from error

    def _published(self, actor, result_ref, *, evidence_table=None):
        record = self.references.published_experiment(actor.researcher_id, result_ref)
        if record:
            if evidence_table is not None and evidence_table != (
                "factor_samples"
                if record["immutable_input"]["research_kind"] == "factor_evaluation"
                else "execution_events"
            ):
                raise ResearchOperationError("NOT_FOUND", "Evidence reference was not published")
            actor.require_source(ResearchScope.RESEARCH_READ)
            frozen = FrozenResearchPlan.model_validate(record["immutable_input"]["research_plan"])
            record["owner"] = {"kind": "experiment", "experiment_id": record["id"]}
            plan_ref = frozen.plan_ref
            plan = frozen.definition
        else:
            record = self.references.published_forward(actor.researcher_id, result_ref)
            if record is None:
                raise ResearchOperationError("NOT_FOUND", "Published result was not found")
            if evidence_table is not None and evidence_table != "execution_events":
                raise ResearchOperationError("NOT_FOUND", "Evidence reference was not published")
            actor.require_source(ResearchScope.TRACKING_READ)
            record["owner"] = {"kind": "forward_test", "forward_test_id": record["id"]}
            plan_ref, plan = record["origin"]["plan_ref"], record["origin"]["plan"]
        documents = self.references.result_documents(result_ref)
        if documents.source.provenance != record["result_provenance"]:
            raise PublicationVerificationError("Published result does not match the owning record")
        record.update(plan_ref=plan_ref, data_ref=documents.data_ref, source=documents.source)
        bundle = self._publication.read_selected(documents.header, frozenset({"research_report"}))
        report = json.loads(bundle.payloads["research_report"].content)
        return record, plan, documents.rows, report

    def account(self, actor, account_ref):
        prefix, _, result_ref = account_ref.partition(".")
        if prefix != "account" or not result_ref:
            if self.references.visible_reference(actor, account_ref):
                raise ResearchOperationError("REF_KIND_MISMATCH", "Expected an account reference")
            raise ResearchOperationError("NOT_FOUND", "Published account was not found")
        try:
            record, _, ref, report = self._published(actor, result_ref)
            if "account_snapshot" not in report:
                raise ResearchOperationError("REF_KIND_MISMATCH", "Expected a strategy account")
            return (
                report["account_snapshot"],
                list(_terminal_positions(self._publication, ref)),
                record["data_ref"],
            )
        except PublicationNotFoundError as error:
            self._unavailable_or_deleted(result_ref, error)

    def _read(self, actor: ResearchActor, query: ResultQuery | EvidenceQuery, *, renew_detail):
        evidence = isinstance(query, EvidenceQuery)
        if evidence:
            prefix, _, result_ref = query.evidence_ref.partition(".")
            if prefix not in {"factor_samples", "execution_events"} or not result_ref:
                raise ResearchOperationError("NOT_FOUND", "Published evidence was not found")
            name = prefix
        else:
            result_ref = query.result_ref
            name = query.table
        record, plan, ref, report = self._published(
            actor, result_ref, evidence_table=name if evidence else None
        )
        sample_ref = None
        for descriptor in report["tables"]:
            if descriptor["kind"] == "evidence":
                sample_ref = f"{descriptor['name']}.{result_ref}"
                retention = self._retention.describe(record["source"])
                descriptor.update(
                    evidence_ref=sample_ref,
                    availability=retention["status"] if retention else "not_recorded",
                    expires_at=retention["expires_at"].isoformat() if retention else None,
                )
        if name is None:
            return ResultRead(
                {
                    "view": "manifest",
                    "result_ref": result_ref,
                    "plan_ref": record["plan_ref"],
                    "data_ref": record["data_ref"],
                    "owner": record["owner"],
                    "kind": plan["task"]["kind"],
                    "published_at": record["published_at"].isoformat(),
                    "tables": report["tables"],
                    "metrics": report["metrics"],
                    "coverage": report["coverage"],
                    "account_snapshot": (
                        {**report["account_snapshot"], "account_ref": "account." + result_ref}
                        if "account_snapshot" in report
                        else None
                    ),
                    **{
                        key: report[key]
                        for key in (
                            "last_valued_at",
                            "closing_valuation",
                            "return_baseline",
                            "benchmark_baseline",
                            "valuation_basis",
                        )
                        if key in report
                    },
                }
            )
        table = next((item for item in report["tables"] if item["name"] == name), None)
        if evidence and (table is None or table["kind"] != "evidence"):
            raise ResearchOperationError("NOT_FOUND", "Evidence reference was not published")
        if table is None or table["kind"] != ("evidence" if evidence else "result"):
            raise ResearchOperationError(
                "INVALID_INPUT", "Result table was not published", path="/table"
            )
        columns = {column["name"]: column for column in table["columns"]}
        selection = query.select or table["default_select"]
        for index, column in enumerate(selection):
            if column not in columns:
                raise ResearchOperationError(
                    "INVALID_INPUT", "Unknown result column", path=f"/select/{index}"
                )
        filters = {}
        for field, predicate in (query.where or {}).items():
            if field not in columns:
                raise ResearchOperationError(
                    "INVALID_INPUT", "Unknown filter column", path="/where"
                )
            filters[field] = _validate_filter(columns[field], predicate)
        timestamp_fields = {k for k in filters if columns[k]["type"] == "timestamp"}
        primary_key = table["primary_key"]

        def forward_daily(after):
            end = record["boundary_session"].isoformat()
            start = after[0] if after else report["coverage"]["window"]["from"]
            for segment in self.references.forward_report_segments(
                actor.researcher_id, record["id"], end, start
            ):
                local_report = report
                segment_ref = ref
                if segment != result_ref:
                    documents = self.references.result_documents(segment)
                    segment_ref = documents.rows
                    bundle = self._publication.read_selected(
                        documents.header, frozenset({"research_report"})
                    )
                    local_report = json.loads(bundle.payloads["research_report"].content)
                for row in _portfolio_rows(
                    self._publication, segment_ref, local_report, name, after, filters
                ):
                    yield {**row, "source_evidence": f"execution_events.{segment}"}

        def rows_for(after):
            if name == "input_versions":
                return self.references.forward_input_versions(
                    actor.researcher_id,
                    record["id"],
                    record["boundary_session"].isoformat(),
                    after[0] if after else report["coverage"]["window"]["from"],
                )
            if name == "portfolio_daily_account" and record["owner"]["kind"] == "forward_test":
                return forward_daily(after)
            if name in {"portfolio_daily_account", "portfolio_return_curve", "terminal_holdings"}:
                return _portfolio_rows(self._publication, ref, report, name, after, filters)
            if name in {"factor_summary", "portfolio_summary"}:
                return sorted(report["summary"], key=lambda item: [item[k] for k in primary_key])
            if name in {"factor_coverage", "factor_quantile_summary"}:
                return report["period_rows"][name]
            else:

                def days(horizon):
                    cursor = None
                    while True:
                        values, cursor = read_factor_daily_page(
                            self._publication,
                            ref,
                            horizon=horizon,
                            start_session=after[0] if after else None,
                            after=cursor,
                            limit=50,
                        )
                        yield from values
                        if cursor is None:
                            return

                observations = merge(
                    *(days(h) for h in plan["task"]["label"]["holding_sessions"]),
                    key=lambda row: (row["session"], row["horizon"]),
                )
                return factor_day_rows(observations, name)

        def page(row_source, metadata):
            def read(after, limit):
                return select_rows(row_source(after), after, limit)

            return self._pages.immutable_page(
                identity=str(actor.researcher_id),
                query={"table": name, "select": selection, "where": query.where or {}},
                version=result_ref,
                cursor=query.cursor,
                limit=query.limit,
                read=read,
                build=lambda rows, cursor: ResultRead(
                    {
                        **metadata,
                        "columns": [columns[k] for k in selection],
                        "coverage": report["coverage"],
                        "rows": [row.model_dump(exclude_unset=True) for row in rows],
                        "next_cursor": cursor,
                    }
                ),
            )

        def select_rows(rows, after, limit):
            chosen = []
            for row in rows:
                key = [row[name] for name in primary_key]
                if (after is None or key > after) and _matches(row, filters, timestamp_fields):
                    projected = DataRow(values={k: row[k] for k in selection})
                    if (
                        (name == "portfolio_daily_account" or (
                            name == "factor_daily_stats" and "paired" in columns
                        ))
                        and sample_ref is not None
                    ):
                        projected.evidence_ref = row.get("source_evidence", sample_ref)
                    chosen.append((key, projected))
                    if len(chosen) == limit:
                        break
            return chosen

        identity = {"result_ref": result_ref, "table": name}
        if not evidence:
            result = page(rows_for, {"view": "rows", **identity})
            if name == "terminal_holdings" and "sellable_shares" in selection:
                if any(r["values"]["sellable_shares"] is None for r in result.root["rows"]):
                    raise ResearchOperationError(
                        "INPUT_NOT_READY",
                        "Archived settlement quantity cannot be verified",
                        path="/select",
                        missing_input=MissingInput(
                            session=date.fromisoformat(report["account_snapshot"]["as_of"][:10]),
                            catalog_id="execution_events",
                        ),
                    )
            return result
        metadata = {
            **identity,
            "evidence_ref": query.evidence_ref,
            "columns": [columns[k] for k in selection],
            "coverage": report["coverage"],
        }

        def empty(state):
            return page(lambda after: (), {**metadata, "availability": state})

        if table["availability"] != "available":
            return empty(table["availability"])

        ref = record["source"]

        def read_detail(tx):
            def payload(part):
                bundle = self._publication.read_selected_in_transaction(tx, ref, frozenset({part}))
                return bundle.payloads[part].content

            if name == "execution_events":

                def events(after):
                    sections = {
                        "strategy_orders",
                        "strategy_fills",
                        "strategy_execution_constraints",
                        "strategy_targets",
                    }
                    desc = self._publication.read_selected_in_transaction(
                        tx, ref, frozenset(sections)
                    )
                    parts = sorted(
                        (part["first"], part["last"], section, part["name"])
                        for section in sections
                        for part in event_partition_descriptors(desc, section)
                    )
                    order_parts = event_partition_descriptors(desc, "strategy_orders")
                    order_ends = [part["last"] for part in order_parts]
                    cached_orders = {}
                    cached_part = None

                    def parent_quantity(key):
                        nonlocal cached_part, cached_orders
                        i = bisect_left(order_ends, list(key))
                        if i >= len(order_parts):
                            raise ValueError("Fill has no published parent order")
                        part = order_parts[i]["name"]
                        if part != cached_part:
                            cached_orders = {
                                row["order_id"]: row["legal_quantity"]
                                for row in read_strategy_event_partition(
                                    "strategy_orders", payload(part)
                                )
                            }
                            cached_part = part
                        return cached_orders[key[1]]

                    selected = []
                    size = query.limit + 1
                    for low, high, section, part in parts:
                        if len(selected) == size and ".".join(low) > selected[-1]["event_id"]:
                            break
                        if after and ".".join(high) + "\uffff" < after[0]:
                            continue
                        if "session" in filters and not _overlaps(
                            low[0], high[0], filters["session"]
                        ):
                            continue

                        if "event_id" in filters and not _overlaps(
                            ".".join(low), ".".join(high) + "\uffff", filters["event_id"]
                        ):
                            continue

                        def candidates(section, part):
                            for raw in read_strategy_event_partition(section, payload(part)):
                                for row in execution_event_rows(
                                    section, raw, report, parent_quantity
                                ):
                                    if (not after or [row["event_id"]] > after) and _matches(
                                        row, filters, timestamp_fields
                                    ):
                                        yield row

                        selected = nsmallest(
                            size,
                            chain(selected, candidates(section, part)),
                            key=lambda row: row["event_id"],
                        )
                    return selected

                return page(events, {**metadata, "availability": "available"})

            index = json.loads(payload("factor_samples"))

            def samples(after):
                # Keep one bounded Parquet partition and one response page, independent of horizons.
                size = query.limit + 1
                selected = []

                def sample_key(row):
                    return [row[k] for k in primary_key]

                for part in sorted(index, key=lambda p: p["first"]):
                    first, last = part["first"], part["last"]
                    if len(selected) == size and first > sample_key(selected[-1]):
                        break
                    if after is not None and last <= after:
                        continue
                    bounds = {
                        "session": (first[0], last[0]),
                        "horizon_sessions": (first[2], first[2]),
                    }
                    if first[0] == last[0]:
                        bounds["asset"] = (first[1], last[1])
                    if any(
                        not _overlaps(low, high, filters[col])
                        for col, (low, high) in bounds.items()
                        if col in filters
                    ):
                        continue
                    rows = read_partition(payload(part["part"]))
                    matches = (
                        row
                        for row in rows
                        if (after is None or sample_key(row) > after)
                        and _matches(row, filters, timestamp_fields)
                    )
                    selected = nsmallest(size, chain(selected, matches), key=sample_key)
                return selected

            return page(samples, {**metadata, "availability": "available"})

        _, value = self._retention.read_detail(
            ref, read_detail, renew=(
                renew_detail
                and name == "execution_events"
                and record["owner"]["kind"] == "forward_test"
            )
        )
        return value if value is not None else empty("expired")


def _terminal_positions(publication, ref, cursor=None):
    while True:
        page = read_semantic_result_section(
            publication,
            ref,
            research_kind="strategy_backtest",
            section="terminal_positions",
            after=cursor,
            limit=100,
        )
        yield from page.value
        cursor = page.next_after
        if cursor is None:
            return


def _portfolio_rows(publication, ref, report, name, after, filters):
    if name == "terminal_holdings":
        cursor = "equity:" + after[0] if after else None
        yield from terminal_holdings_rows(_terminal_positions(publication, ref, cursor), report)
        return
    predicate = filters.get("session")
    low, high = report["coverage"]["window"]["from"], report["last_valued_at"][:10]
    if isinstance(predicate, str):
        low, high = max(low, predicate), min(high, predicate)
    elif isinstance(predicate, dict) and "in" in predicate:
        low, high = max(low, min(predicate["in"])), min(high, max(predicate["in"]))
    elif isinstance(predicate, dict):
        low, high = max(low, predicate.get("gte", low)), min(high, predicate.get("lte", high))
    if after:
        low = max(low, after[0])
    if low <= high:
        observations = portfolio_observations(publication, ref, low, high)
        if name == "portfolio_return_curve":
            yield from portfolio_return_rows(observations, report, low, high)
        else:
            yield from portfolio_daily_rows(observations, report, low, high)


def terminal_holdings_rows(positions, report):
    snapshot_at = report["account_snapshot"]["as_of"]
    for row in positions:
        stock = row["instrument_id"]
        value = (
            Decimal(row["adjusted_units"]) * Decimal(row["last_close_adjusted_price"])
            if row["last_close_adjusted_price"] is not None
            else None
        )
        locked = report["locked_shares"].get(stock, 0)
        yield {
            "asset": stock.removeprefix("equity:"),
            "shares": row["execution_shares"],
            "sellable_shares": row["execution_shares"] - locked if locked is not None else None,
            "as_of": snapshot_at,
            "close_value": f"{value:.2f}"
            if value is not None
            and report["valuation_basis"] == "session_close"
            and snapshot_at == report["last_valued_at"]
            else None,
        }


def portfolio_return_rows(observations, report, low, high):
    initial = Decimal(report["return_baseline"]["net_asset_value"])
    basis = (report["benchmark_baseline"] or {}).get("level")
    for row in observations:
        session = row["session"]
        if session > high:
            break
        if session < low:
            continue
        level = report["benchmark_levels"].get(session)
        nav = Decimal(row["net_nav"]).quantize(Decimal("0.01"))
        yield {
            "session": session,
            "strategy_return": float(nav / initial - 1),
            "benchmark_return": float(Decimal(level) / Decimal(str(basis)) - 1)
            if level is not None and basis is not None else None,
        }


def portfolio_daily_rows(observations, report, low, high):
    previous = Decimal(
        report.get("previous_close_nav", report["return_baseline"]["net_asset_value"])
    )
    basis = (report["benchmark_baseline"] or {}).get("level")
    cent = Decimal("0.01")
    if low > high:
        return
    for row in observations:
        session = row["session"]
        if session > high:
            break
        nav, cash = Decimal(row["net_nav"]).quantize(cent), Decimal(row["net_cash"]).quantize(cent)
        if session >= low:
            level = report["benchmark_levels"].get(session)
            valid = level is not None and basis is not None
            yield {
                "session": session,
                "currency": "CNY",
                "cash": f"{cash:.2f}",
                "positions_value": f"{nav - cash:.2f}",
                "net_asset_value": f"{nav:.2f}",
                "fees": f"{Decimal(row['transaction_cost_cny']):.2f}",
                "daily_return": float(nav / previous - 1) if previous else None,
                "benchmark_close": float(level) if level is not None else None,
                "benchmark_return": float(Decimal(level) / Decimal(str(basis)) - 1)
                if valid
                else None,
                "benchmark_reason": None if valid else "benchmark_close_unavailable",
            }
        previous = nav


def execution_event_rows(section, raw, report, parent_quantity):
    target = raw["target_id"]
    if section == "strategy_targets":
        if target != report["pending_target_id"]:
            return
        for asset in report["pending_assets"]:
            yield {
                "event_id": raw["decision_session"] + "." + target + "." + asset,
                "decision_id": target,
                "order_id": None,
                "session": raw["decision_session"],
                "asset": asset.removeprefix("equity:"),
                "event_kind": "pending_at_cutoff",
                "target_shares": None,
                "filled_shares": None,
                "reason": None,
            }
        return
    if section == "strategy_orders":
        if not raw["rejection_reason"]:
            return
        identifier, kind, cause = raw["order_id"], "rejected", raw["rejection_reason"]
        public_causes = {"upper_limit_buy": "buy_blocked", "lower_limit_sell": "sell_blocked"}
        cause = public_causes.get(cause, cause)
        requested, filled = raw["legal_quantity"], 0
    elif section == "strategy_execution_constraints":
        identifier, cause = raw["constraint_id"], raw["reason"]
        kind = "constrained" if raw["submitted_quantity"] else "rejected"
        requested, filled = raw["legal_quantity"], None if raw["submitted_quantity"] else 0
    else:
        identifier, kind, cause = raw["fill_id"], "filled", None
        requested, filled = parent_quantity((raw["session"], raw["order_id"])), raw["quantity"]
    yield {
        "event_id": raw["session"] + "." + identifier,
        "decision_id": target,
        "order_id": raw.get("order_id"),
        "session": raw["session"],
        "asset": raw["instrument_id"].removeprefix("equity:"),
        "event_kind": kind,
        "target_shares": requested,
        "filled_shares": filled,
        "reason": cause,
    }
