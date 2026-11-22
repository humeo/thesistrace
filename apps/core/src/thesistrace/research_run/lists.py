"""Rank experiments by their published metrics and freeze paginated projections."""

from __future__ import annotations

from uuid import uuid4

from psycopg import OperationalError
from psycopg.types.json import Jsonb
from psycopg_pool import PoolTimeout
from pydantic import BaseModel, ConfigDict, model_validator

from thesistrace._paging import InvalidPageCursor, PageCapacityError
from thesistrace.research_access import ResearchScope
from thesistrace.research_contract import validate_tool_input
from thesistrace.research_errors import ResearchOperationError
from thesistrace.research_run.queries import text_search


class ExperimentListQuery(BaseModel):
    model_config = ConfigDict(extra="forbid")
    filters: dict | None = None
    metric: dict | None = None
    order_by: dict | None = None
    select: list[str] | None = None
    cursor: str | None = None
    limit: int = 20

    @model_validator(mode="before")
    @classmethod
    def contract(cls, value):
        validate_tool_input("list_experiments", value)
        return value


class ExperimentPage(BaseModel):
    items: list[dict]
    next_cursor: str | None


class ListSnapshots:
    """Freeze only the projected rows of queries that actually need another page."""

    def __init__(self, database, pagination):
        self.database, self.pagination = database, pagination

    def read(self, *, identity, query, limit, cursor, statement, params, page_type):
        try:
            with self.database.transaction() as tx:
                tx.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
                if cursor:
                    version = self.pagination.version(cursor, identity=identity, query=query)
                    live = tx.execute(
                        "SELECT 1 FROM research_runs.list_snapshots WHERE id=%s "
                        "AND expires_at>now()",
                        (version,),
                    ).fetchone()
                    if not live:
                        raise ResearchOperationError("CURSOR_EXPIRED", "Run the list query again")
                else:
                    version = str(uuid4())

                def rows(after, count):
                    if cursor:
                        records = tx.execute(
                            "SELECT ordinal,value FROM research_runs.list_snapshot_rows "
                            "WHERE snapshot_id=%s AND ordinal>%s ORDER BY ordinal LIMIT %s",
                            (version, after[0] if after else 0, count),
                        ).fetchall()
                    else:
                        records = tx.execute(statement + " LIMIT %s", [*params, count]).fetchall()
                    return [([r["ordinal"]], r["value"]) for r in records]

                page = self.pagination.immutable_page(
                    identity=identity,
                    query=query,
                    version=version,
                    limit=limit,
                    cursor=cursor,
                    read=rows,
                    build=lambda items, next_cursor: page_type(
                        items=items, next_cursor=next_cursor
                    ),
                )
                if cursor is None and page.next_cursor:
                    tx.execute("DELETE FROM research_runs.list_snapshots WHERE expires_at<=now()")
                    tx.execute(
                        "INSERT INTO research_runs.list_snapshots(id) VALUES(%s)", (version,)
                    )
                    tx.execute(
                        "INSERT INTO research_runs.list_snapshot_rows(snapshot_id,ordinal,value) "
                        "SELECT %s,ordinal,value FROM (" + statement + ") AS frozen",
                        [version, *params],
                    )
                return page
        except InvalidPageCursor as error:
            raise ResearchOperationError(
                "INVALID_INPUT", "Cursor does not match the query", path="/cursor"
            ) from error
        except PageCapacityError as error:
            raise ResearchOperationError(
                "ROW_TOO_LARGE", "A list row exceeds the page budget"
            ) from error
        except (OperationalError, PoolTimeout) as error:
            raise ResearchOperationError(
                "TEMPORARILY_UNAVAILABLE", "List storage is unavailable"
            ) from error


def list_experiments(actor, request, pages):
    actor.require(ResearchScope.RESEARCH_READ)
    metric = request.metric
    filters = dict(request.filters or {})
    select = request.select or [
        "kind",
        "name",
        "created_at",
        "result_ref",
        *(["metrics"] if metric else []),
    ]
    order = request.order_by or {"field": "metric" if metric else "created_at", "direction": "desc"}
    criteria = ["researcher_id=%s", "immutable_input ? 'research_plan'"]
    params = [actor.researcher_id]
    plan = "immutable_input->'research_plan'"
    run = f"({plan})->'run'"
    for field, expression in (
        ("ids", "id"),
        ("states", "status"),
        ("kinds", "immutable_input->>'research_kind'"),
    ):
        if field in filters:
            filters[field] = sorted(filters[field])
            criteria.append(f"{expression}=ANY(%s)")
            params.append(filters[field])
    for field, expression in (
        ("data_ref", f"({run})->>'data_ref'"),
        ("folder_id", "folder_id"),
        ("universe_ref", "immutable_input->>'universe'"),
    ):
        if field in filters:
            criteria.append(f"{expression}=%s")
            params.append(filters[field])
    if "decision_period" in filters:
        criteria.extend(
            [f"({run})#>>'{{period,decision_from}}'<=%s", f"({run})#>>'{{period,decision_to}}'>=%s"]
        )
        params.extend([filters["decision_period"]["to"], filters["decision_period"]["from"]])
    if "q" in filters:
        clause, values = text_search(filters["q"])
        criteria.append(clause)
        params.extend(values)
    join = ""
    if metric:
        key = metric["key"]
        # An omitted period spans independently reported periods, never a slice of a report.
        join = " CROSS JOIN LATERAL jsonb_array_elements(report_metrics) m(observed)"
        criteria.extend(
            [
                "status='succeeded'",
                "(observed->'key') @> %s",
                "jsonb_typeof(observed->'value')='number'",
                "(observed->'key' ? 'horizon_sessions')=%s",
            ]
        )
        params.extend([Jsonb(key), "horizon_sessions" in key])
        for bound, op in (("min", ">="), ("max", "<=")):
            if bound in metric:
                criteria.append(f"(observed->>'value')::double precision {op} %s")
                params.append(metric[bound])
    metric_column = (
        "jsonb_build_array(observed)"
        if metric
        else "(SELECT COALESCE(jsonb_agg(v ORDER BY n),'[]') FROM "
        "jsonb_array_elements(report_metrics) WITH ORDINALITY AS m(v,n) WHERE n<=64)"
    )
    fields = {
        "kind": "immutable_input->>'research_kind'",
        "name": "name",
        "created_at": "created_at",
        "result_ref": "result_manifest_sha256",
        "plan_ref": f"({plan})->>'plan_ref'",
        "hypothesis": "immutable_input->>'hypothesis'",
        "folder_id": "folder_id",
        "derived_from": f"({plan})->'derived_from'",
        "data_ref": f"({run})->>'data_ref'",
        "period": f"({run})->'period'",
        "metrics": metric_column,
    }
    projection = ", ".join(f"'{key}',{fields[key]}" for key in select)
    sort_field = (
        "(observed->>'value')::double precision" if order["field"] == "metric" else "created_at"
    )
    ordering = f"{sort_field} {order['direction']}, id ASC"
    statement = (
        f"SELECT row_number() OVER(ORDER BY {ordering}) AS ordinal, "
        f"jsonb_build_object('experiment_id',id,'state',status,{projection}) AS value "
        f"FROM research_runs.runs {join} WHERE " + " AND ".join(criteria) + f" ORDER BY {ordering}"
    )
    return pages.read(
        identity=f"{actor.researcher_id}/experiments",
        query={"metric": metric, "filters": filters, "order_by": order, "select": sorted(select)},
        limit=request.limit,
        cursor=request.cursor,
        statement=statement,
        params=params,
        page_type=ExperimentPage,
    )
