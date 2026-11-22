"""Read a published result through its verified owner and immutable table definitions."""

from __future__ import annotations

import json
from datetime import date
from heapq import merge, nsmallest
from itertools import chain, groupby

from psycopg import OperationalError
from psycopg_pool import PoolTimeout
from pydantic import BaseModel, ConfigDict, RootModel, model_validator

from thesistrace._paging import CollectionPagination, InvalidPageCursor, PageCapacityError
from thesistrace.publication import Publication, PublicationUnavailableError, PublishedRef
from thesistrace.publication.payload_retention import PayloadRetention
from thesistrace.research_access import ResearchActor, ResearchScope
from thesistrace.research_contract import validate_tool_input
from thesistrace.research_errors import ResearchOperationError, ResourceId
from thesistrace.research_run.factor_result import read_factor_daily_page
from thesistrace.research_run.factor_samples import read_partition
from thesistrace.research_run.models import FrozenResearchPlan
from thesistrace.research_run.service import ResearchRunService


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


def _validate_filter(column, predicate):
    path = "/where/" + column["name"]
    operator = "eq"
    if isinstance(predicate, dict):
        operator = "in" if "in" in predicate else "range"
    if operator not in column["filter_ops"]:
        raise ResearchOperationError("INVALID_INPUT", "Unsupported column predicate", path=path)
    values = (
        [predicate]
        if operator == "eq"
        else list(predicate.values())
        if operator == "range"
        else predicate["in"]
    )
    for value in values:
        if value is None:
            valid = column["nullable"] and operator != "range"
        elif column["type"] in {"integer", "number"}:
            valid = type(value) in ((int,) if column["type"] == "integer" else (int, float))
        else:
            valid = isinstance(value, str)
            if valid and column["type"] == "date":
                try:
                    valid = date.fromisoformat(value).isoformat() == value
                except ValueError:
                    valid = False
        if not valid:
            raise ResearchOperationError(
                "INVALID_INPUT", "Filter value has the wrong type", path=path
            )
    if (
        operator == "range"
        and "gte" in predicate
        and "lte" in predicate
        and predicate["gte"] > predicate["lte"]
    ):
        raise ResearchOperationError("INVALID_INPUT", "Range boundaries are reversed", path=path)


def _overlaps(low, high, predicate):
    if not isinstance(predicate, dict):
        return predicate is not None and low <= predicate <= high
    if "in" in predicate:
        return any(v is not None and low <= v <= high for v in predicate["in"])
    return not (predicate.get("lte", high) < low or predicate.get("gte", low) > high)


def _matches(row, filters):
    for key, predicate in filters.items():
        value = row[key]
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


def _factor_day_rows(observations, table):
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
                    {**coords, "stage": "label",
                     "reason": "unmatured" if reason == "right_censored_by_research_period_end"
                     else reason, "count": n}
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
        runs: ResearchRunService,
        publication: Publication,
        pages: CollectionPagination,
        retention: PayloadRetention,
    ):
        self._runs = runs
        self._publication = publication
        self._pages = pages
        self._retention = retention

    def read(self, actor: ResearchActor, query: ResultQuery | EvidenceQuery) -> ResultRead:
        try:
            return self._read(actor, query)
        except (OperationalError, PoolTimeout, PublicationUnavailableError) as error:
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

    def _read(self, actor: ResearchActor, query: ResultQuery | EvidenceQuery):
        owner = actor.researcher_id
        evidence = isinstance(query, EvidenceQuery)
        if evidence:
            prefix, _, result_ref = query.evidence_ref.partition(".")
            if prefix != "factor_samples" or not result_ref:
                raise ResearchOperationError("NOT_FOUND", "Published evidence was not found")
            name = prefix
        else:
            result_ref = query.result_ref
            name = query.table
        record = self._runs.published_experiment(owner, result_ref)
        if record is None:
            raise ResearchOperationError("NOT_FOUND", "Published result was not found")
        actor.require(ResearchScope.RESEARCH_READ)
        frozen = FrozenResearchPlan.model_validate(record["immutable_input"]["research_plan"])
        ref = PublishedRef(
            manifest_sha256=result_ref,
            kind="research.result",
            provenance=record["result_provenance"],
        )
        bundle = self._publication.read_selected(ref, frozenset({"research_report"}))
        report = json.loads(bundle.payloads["research_report"].content)
        sample_ref = None
        for descriptor in report["tables"]:
            if descriptor["name"] == "factor_samples":
                sample_ref = f"factor_samples.{result_ref}"
                retention = self._retention.describe(ref)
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
                    "plan_ref": frozen.plan_ref,
                    "data_ref": frozen.run["data_ref"],
                    "owner": {"kind": "experiment", "experiment_id": record["id"]},
                    "kind": frozen.definition["task"]["kind"],
                    "published_at": record["published_at"].isoformat(),
                    "tables": report["tables"],
                    "metrics": report["metrics"],
                    "coverage": report["coverage"],
                    "account_snapshot": None,
                }
            )
        table = next((item for item in report["tables"] if item["name"] == name), None)
        if table is None or table["kind"] != ("evidence" if evidence else "result"):
            raise ResearchOperationError(
                "INVALID_INPUT", "Result table was not published", path="/table"
            )
        columns = {column["name"]: column for column in table["columns"]}
        selection = query.select or table["default_select"]
        if not all(name in columns for name in selection):
            raise ResearchOperationError("INVALID_INPUT", "Unknown result column", path="/select")
        filters = query.where or {}
        for field, predicate in filters.items():
            if field not in columns:
                raise ResearchOperationError(
                    "INVALID_INPUT", "Unknown filter column", path="/where"
                )
            _validate_filter(columns[field], predicate)
        primary_key = table["primary_key"]

        def rows_for(after):
            if name == "factor_summary":
                return sorted(report["summary"], key=lambda item: [item[k] for k in primary_key])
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
                    *(days(h) for h in frozen.definition["task"]["label"]["holding_sessions"]),
                    key=lambda row: (row["session"], row["horizon"]),
                )
                return _factor_day_rows(observations, name)

        def page(row_source, metadata):
            def read(after, limit):
                return select_rows(row_source(after), after, limit)

            return self._pages.immutable_page(
                identity=str(owner),
                query={"table": name, "select": selection, "where": filters},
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
                if (after is None or key > after) and _matches(row, filters):
                    projected = DataRow(values={k: row[k] for k in selection})
                    if name == "factor_daily_stats" and sample_ref is not None:
                        projected.evidence_ref = sample_ref
                    chosen.append((key, projected))
                    if len(chosen) == limit:
                        break
            return chosen

        identity = {"result_ref": result_ref, "table": name}
        if not evidence:
            return page(rows_for, {"view": "rows", **identity})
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

        def read_detail(tx):
            def payload(part):
                bundle = self._publication.read_selected_in_transaction(tx, ref, frozenset({part}))
                return bundle.payloads[part].content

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
                        if (after is None or sample_key(row) > after) and _matches(row, filters)
                    )
                    selected = nsmallest(size, chain(selected, matches), key=sample_key)
                return selected

            return page(samples, {**metadata, "availability": "available"})

        _, value = self._retention.read_detail(ref, read_detail, renew=False)
        return value if value is not None else empty("expired")
