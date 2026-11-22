"""Read a published result through its verified owner and immutable table definitions."""

from __future__ import annotations

import json
from datetime import date
from heapq import merge
from itertools import groupby
from uuid import UUID

from psycopg import OperationalError
from psycopg_pool import PoolTimeout
from pydantic import BaseModel, ConfigDict, RootModel, model_validator

from thesistrace._paging import CollectionPagination, InvalidPageCursor, PageCapacityError
from thesistrace.publication import Publication, PublicationUnavailableError, PublishedRef
from thesistrace.research_contract import validate_tool_input
from thesistrace.research_errors import ResearchOperationError, ResourceId
from thesistrace.research_run.factor_result import read_factor_daily_page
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


class ResultRead(RootModel[dict]):
    pass


class DataRow(BaseModel):
    values: dict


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
                    {**coords, "stage": "label", "reason": reason, "count": n}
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
        self, runs: ResearchRunService, publication: Publication, pages: CollectionPagination
    ):
        self._runs = runs
        self._publication = publication
        self._pages = pages

    def read(self, owner: UUID, query: ResultQuery, *, history_read: bool) -> ResultRead:
        try:
            return self._read(owner, query, history_read)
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

    def _read(self, owner, query, history_read):
        record = self._runs.published_experiment(owner, query.result_ref)
        if record is None:
            raise ResearchOperationError("NOT_FOUND", "Published result was not found")
        if not history_read:
            raise ResearchOperationError("FORBIDDEN", "Historical result access is required")
        frozen = FrozenResearchPlan.model_validate(record["immutable_input"]["research_plan"])
        ref = PublishedRef(
            manifest_sha256=query.result_ref,
            kind="research.result",
            provenance=record["result_provenance"],
        )
        bundle = self._publication.read_selected(ref, frozenset({"research_report"}))
        report = json.loads(bundle.payloads["research_report"].content)
        if query.table is None:
            return ResultRead(
                {
                    "view": "manifest",
                    "result_ref": query.result_ref,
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
        table = next((item for item in report["tables"] if item["name"] == query.table), None)
        if table is None or table["kind"] != "result":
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

        def read(after, limit):
            if query.table == "factor_summary":
                rows = sorted(report["summary"], key=lambda item: [item[k] for k in primary_key])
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
                rows = _factor_day_rows(observations, query.table)
            chosen = []
            for row in rows:
                key = [row[name] for name in primary_key]
                if (after is None or key > after) and _matches(row, filters):
                    chosen.append((key, DataRow(values={name: row[name] for name in selection})))
                    if len(chosen) == limit:
                        break
            return chosen

        return self._pages.immutable_page(
            identity=str(owner),
            query={"table": query.table, "select": selection, "where": filters},
            version=query.result_ref,
            cursor=query.cursor,
            limit=query.limit,
            read=read,
            build=lambda rows, cursor: ResultRead(
                {
                    "view": "rows",
                    "result_ref": query.result_ref,
                    "table": query.table,
                    "columns": [columns[k] for k in selection],
                    "coverage": report["coverage"],
                    "rows": [row.model_dump() for row in rows],
                    "next_cursor": cursor,
                }
            ),
        )
