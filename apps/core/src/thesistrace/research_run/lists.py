"""Rank experiments by their published metrics and freeze paginated projections."""

from __future__ import annotations

import json
from uuid import NAMESPACE_URL, uuid5

from psycopg import OperationalError
from psycopg.errors import SerializationFailure
from psycopg.types.json import Jsonb
from psycopg_pool import PoolTimeout
from pydantic import BaseModel, ConfigDict, model_validator

from thesistrace._paging import InvalidPageCursor, PageCapacityError
from thesistrace.research_access import ResearchScope
from thesistrace.research_contract import canonical_json_numbers, validate_tool_input
from thesistrace.research_errors import ResearchOperationError
from thesistrace.research_run.queries import text_search


def expire_one_list_snapshot(connection) -> bool:
    return connection.execute(
        "DELETE FROM research_runs.list_snapshots WHERE id=(SELECT id FROM "
        "research_runs.list_snapshots WHERE expires_at<=now() ORDER BY expires_at "
        "LIMIT 1 FOR UPDATE SKIP LOCKED) RETURNING id"
    ).fetchone() is not None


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
        for attempt in range(3):
            try:
                with self.database.transaction() as tx:
                    tx.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
                    return self._page(
                        tx, identity, query, limit, cursor, statement, params, page_type
                    )
            except SerializationFailure as error:
                if attempt == 2:
                    raise ResearchOperationError(
                        "TEMPORARILY_UNAVAILABLE", "List changed concurrently"
                    ) from error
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

    def _page(self, tx, identity, query, limit, cursor, statement, params, page_type):
        def render(version, read):
            return self.pagination.immutable_page(
                identity=identity,
                query=query,
                version=version,
                limit=limit,
                cursor=cursor,
                read=read,
                build=lambda items, next_cursor: page_type(items=items, next_cursor=next_cursor),
            )

        if cursor:
            version = self.pagination.version(cursor, identity=identity, query=query)
            snapshot, deadline = version.split("/", 1)
            if not tx.execute(
                "SELECT 1 FROM research_runs.list_snapshots WHERE id=%s AND expires_at=%s "
                "AND expires_at>now()",
                (snapshot, deadline),
            ).fetchone():
                raise ResearchOperationError("CURSOR_EXPIRED", "Run the list query again")

            def resume(after, count):
                rows = tx.execute(
                    "SELECT ordinal,value FROM research_runs.list_snapshot_rows "
                    "WHERE snapshot_id=%s "
                    "AND ordinal>%s ORDER BY ordinal LIMIT %s",
                    (snapshot, after[0], count),
                ).fetchall()
                return [([r["ordinal"]], r["value"]) for r in rows]

            return render(version, resume)
        rows = tx.execute(statement + " LIMIT %s", [*params, limit + 1]).fetchall()
        first = [([r["ordinal"]], r["value"]) for r in rows]

        def initial(after, count):
            return first

        page = render("00000000-0000-0000-0000-000000000000", initial)
        if not page.next_cursor:
            return page
        # Identical ordered projections share their storage. Include the exact expiry in the
        # signed cursor so refreshing a later identical query never revives an expired cursor.
        state = tx.execute(
            "SELECT encode(sha256(string_agg(sha256(convert_to(value::text, 'UTF8')), "
            "''::bytea ORDER BY ordinal)), 'hex') AS digest FROM (" + statement + ") f",
            params,
        ).fetchone()
        snapshot = str(uuid5(NAMESPACE_URL, json.dumps([identity, query, state], sort_keys=True)))
        insert = tx.execute(
            "INSERT INTO research_runs.list_snapshots(id) VALUES(%s) "
            "ON CONFLICT DO NOTHING RETURNING expires_at",
            (snapshot,),
        ).fetchone()
        if insert:
            deadline = insert["expires_at"]
            tx.execute(
                "INSERT INTO research_runs.list_snapshot_rows(snapshot_id,ordinal,value) "
                "SELECT %s,ordinal,value FROM (" + statement + ") f",
                [snapshot, *params],
            )
        else:
            active = tx.execute(
                "SELECT expires_at FROM research_runs.list_snapshots "
                "WHERE id=%s AND expires_at>now()",
                (snapshot,),
            ).fetchone()
            if active is None:
                active = tx.execute(
                    "UPDATE research_runs.list_snapshots SET expires_at=DEFAULT "
                    "WHERE id=%s RETURNING expires_at",
                    (snapshot,),
                ).fetchone()
            deadline = active["expires_at"]
        return render(f"{snapshot}/{deadline.isoformat()}", initial)


def list_experiments(actor, request, pages):
    actor.require(ResearchScope.RESEARCH_READ)
    metric = canonical_json_numbers(request.metric)
    filters = dict(request.filters or {})
    for window, path in (
        (filters.get("decision_period"), "/filters/decision_period"),
        ((metric or {}).get("key", {}).get("period"), "/metric/key/period"),
    ):
        if window and window["from"] > window["to"]:
            raise ResearchOperationError("INVALID_INPUT", "Date range is reversed", path=path)
    if "\x00" in filters.get("q", ""):
        raise ResearchOperationError("INVALID_INPUT", "Invalid search text", path="/filters/q")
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
        "hypothesis": "hypothesis",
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
