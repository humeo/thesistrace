"""Register strategy definitions and read the state of a manually advanced account."""

from bisect import bisect_left
from datetime import UTC, date, datetime, time
from typing import ClassVar, Literal
from uuid import uuid4
from zoneinfo import ZoneInfo

from psycopg.types.json import Jsonb
from pydantic import BaseModel, ConfigDict, Field, model_validator

from thesistrace.research_access import ResearchScope
from thesistrace.research_authoring.experiments import evidence_policy
from thesistrace.research_authoring.plans import (
    CompleteValidation,
    PlanRequest,
    definition_ref,
    exchange_sessions,
)
from thesistrace.research_contract import validate_tool_input
from thesistrace.research_errors import ResearchOperationError, ResourceId
from thesistrace.research_management import owner_write, recorded_write
from thesistrace.research_run.versions import release_result
from thesistrace.researcher.quota import QuotaPolicyUnavailable

MARKET = ZoneInfo("Asia/Shanghai")


class ForwardInput(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    tool: ClassVar[str]

    @model_validator(mode="before")
    @classmethod
    def check_wire(cls, arguments):
        validate_tool_input(cls.tool, arguments)
        return arguments


class StartForward(ForwardInput):
    tool = "start_forward_test"
    request_id: ResourceId
    plan: dict
    data_source_ref: ResourceId
    initial_state: dict


class StopForward(ForwardInput):
    tool = "stop_forward_test"
    id: ResourceId
    request_id: ResourceId


class StopReceipt(BaseModel):
    forward_test_id: ResourceId
    request_id: ResourceId
    replayed: bool
    state: Literal["stopped", "stopping"]
    stop_cutoff: datetime
    result_ref: ResourceId | None


class ForwardList(ForwardInput):
    tool = "list_forward_tests"
    filters: dict | None = None
    select: list[str] | None = None
    limit: int = 20
    cursor: str | None = None


class GetForward(ForwardInput):
    tool = "get_forward_test"
    id: ResourceId
    view: Literal["detail", "publications"] = "detail"
    include_plan: bool = False
    limit: int = 20
    cursor: str | None = None


class ForwardReceipt(BaseModel):
    request_id: ResourceId
    replayed: bool
    forward_test_id: ResourceId
    state: Literal["active"]
    plan_ref: ResourceId
    signals: dict
    registered_at: datetime
    first_session: date
    evidence_policy: dict


class ForwardPage(BaseModel):
    items: list[dict]
    next_cursor: str | None


class PublicationPage(ForwardPage):
    view: Literal["publications"] = "publications"
    forward_test_id: ResourceId


class ForwardDetail(BaseModel):
    view: Literal["detail"] = "detail"
    forward_test_id: ResourceId
    state: str
    kind: Literal["strategy_backtest"] = "strategy_backtest"
    registered_at: datetime
    first_session: date
    plan_ref: ResourceId
    data_source_ref: ResourceId
    signals: dict
    initial_state: dict
    evidence_policy: dict
    decision_through: date | None
    data_through: date | None
    result_ref: ResourceId | None
    last_advance: dict | None
    blocked_reason: dict | None
    stop_cutoff: datetime | None
    plan: dict | None = Field(default=None, exclude_if=lambda x: x is None)
    resolved_signals: dict | None = Field(default=None, exclude_if=lambda x: x is None)


def first_open_session(registered_at, calendar):
    local = registered_at.astimezone(MARKET)
    today = local.date()
    index = bisect_left(calendar, today)
    if index < len(calendar) and calendar[index] == today and local.time() >= time(15):
        index += 1
    if not calendar or today < calendar[0] or index >= len(calendar):
        raise ResearchOperationError(
            "DATA_REF_UNAVAILABLE", "Exchange calendar does not cover registration"
        )
    return calendar[index]


def _now():
    return datetime.now(UTC)


class ForwardTests:
    def __init__(self, database, plans, pages, quota_policy, snapshots, publication, *, clock=_now):
        self.database, self.plans, self.pages = database, plans, pages
        self.publication = publication
        self.quota_policy, self.clock, self.snapshots = quota_policy, clock, snapshots

    def refresh(self, actor, command):
        from thesistrace.daily_track.forward_refresh import refresh_forward

        return refresh_forward(self, actor, command)

    def start(self, actor, command):
        actor = actor.recording_sources()
        actor.require(ResearchScope.TRACKING_EXECUTE)

        def register(tx):
            owner = actor.researcher_id
            tx.execute(
                "SELECT pg_advisory_xact_lock(hashtextextended(%s,0))",
                (f"daily_tracks.activation.capacity:{owner}",),
            )
            compilation = self.plans.compile(
                actor,
                PlanRequest(
                    plan=command.plan,
                    context={
                        "mode": "forward",
                        "data_source_ref": command.data_source_ref,
                        "initial_state": command.initial_state,
                    },
                ),
                tx=tx,
            )
            preview = compilation.preview.root
            if not isinstance(preview, CompleteValidation):
                raise ResearchOperationError(
                    "INVALID_PLAN",
                    "Strategy cannot be registered",
                    path=preview.issues[0].path,
                    issues=preview.issues,
                )
            try:
                limit = self.quota_policy(owner).active_daily_track_limit
            except QuotaPolicyUnavailable as error:
                raise ResearchOperationError(
                    "TEMPORARILY_UNAVAILABLE", "Tracking quota is unavailable"
                ) from error
            count = tx.execute(
                "SELECT count(*) n FROM daily_tracks.tracks WHERE researcher_id=%s "
                "AND status <> 'stopped' AND quota_selected",
                (owner,),
            ).fetchone()["n"]
            if limit is not None and count >= limit:
                raise ResearchOperationError("QUOTA_EXCEEDED", "Active strategy limit reached")
            now = self.clock()
            first = first_open_session(now, exchange_sessions())
            track_id = f"track_{uuid4().hex[:20]}"
            plan = compilation.plan
            origin = {
                "plan": plan,
                "plan_ref": definition_ref("plan", plan),
                "resolved_signals": compilation.resolved_signals,
                "resolved_rules": compilation.resolved_rules or {},
                "signals": {
                    key: value["signal_ref"] for key, value in compilation.resolved_signals.items()
                },
                "initial_state": command.initial_state,
                "calculation_initial_state": command.initial_state,
                "data_source_ref": command.data_source_ref,
                "evidence_policy": evidence_policy(plan["task"], {}),
                "dependencies": [v.model_dump(mode="json") for v in preview.dependencies],
                "warmup_sessions": preview.warmup_sessions,
                "field_lookbacks": compilation.field_lookbacks,
            }
            origin["evidence_policy"]["tables"].append(
                {"table": "input_versions", "retention_days": None, "renewable": False}
            )
            tx.execute(
                "INSERT INTO "
                "daily_tracks.tracks(researcher_id,id,status,origin,first_session,created_at,"
                "data_through) "
                "VALUES(%s,%s,'active',%s,%s,%s,%s)",
                (
                    owner,
                    track_id,
                    Jsonb(origin),
                    first,
                    now,
                    compilation.snapshot.data_through_session,
                ),
            )
            return {
                "forward_test_id": track_id,
                "state": "active",
                "registered_at": now.isoformat(),
                "first_session": first.isoformat(),
                **{k: origin[k] for k in ("plan_ref", "signals", "evidence_policy")},
            }

        return ForwardReceipt.model_validate(
            recorded_write(
                self.database,
                actor,
                "start_forward",
                None,
                command,
                register,
                unresolved_sources=lambda tx: self.plans.authorize_replay_definitions(
                    actor, command.plan, tx=tx
                ),
            )
        )

    def stop(self, actor, command):
        actor.require(ResearchScope.TRACKING_STOP)

        def change(tx):
            track = self.track(tx, actor, command.id, lock=True)
            cutoff = track["stop_cutoff"] or self.clock()
            state = track["status"]
            if state not in {"stopping", "stopped"}:
                job = tx.execute(
                    "SELECT id,status FROM daily_tracks.session_progressions WHERE track_id=%s "
                    "AND status IN ('running','blocked','queued') FOR UPDATE",
                    (command.id,),
                ).fetchone()
                state = "stopping" if job and job["status"] == "running" else "stopped"
                advance = track["last_advance"]
                if job:
                    job_state = "stopping" if state == "stopping" else "cancelled"
                    advance = {**advance, "state": job_state, "updated_at": cutoff.isoformat()}
                    tx.execute(
                        "UPDATE daily_tracks.session_progressions SET status=%s, finished_at="
                        "CASE WHEN %s='cancelled' THEN now() ELSE NULL END WHERE id=%s",
                        (job_state, job_state, job["id"]),
                    )
                tx.execute(
                    "UPDATE daily_tracks.tracks SET status=%s,stop_cutoff=%s,last_advance=%s,"
                    "blocked_reason=NULL,blocked_progression_id=NULL,missing_input=NULL WHERE "
                    "id=%s",
                    (state, cutoff, Jsonb(advance) if advance else None, command.id),
                )
            return {
                "forward_test_id": command.id,
                "state": state,
                "stop_cutoff": cutoff.isoformat(),
                "result_ref": track["result_ref"],
            }

        return StopReceipt.model_validate(
            recorded_write(self.database, actor, "stop_forward", command.id, command, change)
        )

    def delete(self, actor, track_id, command):
        def change(tx):
            track = self.track(tx, actor, track_id, lock=True)
            if track["status"] != "stopped":
                raise ResearchOperationError(
                    "STATE_CONFLICT", "Stop the strategy before deleting it"
                )
            refs = tx.execute(
                "SELECT manifest_sha256 FROM daily_tracks.session_checkpoints WHERE track_id=%s",
                (track_id,),
            ).fetchall()
            tx.execute("DELETE FROM daily_tracks.tracks WHERE id=%s", (track_id,))
            for ref in refs:
                # Each manifest contains the owning track and advance in its hashed provenance.
                release_result(self.publication, tx, ref["manifest_sha256"], still_referenced=False)
            return {}

        owner_write(self.database, actor, "delete_forward", track_id, command, change)

    def get(self, actor, query):
        actor.require(ResearchScope.TRACKING_READ)
        with self.database.transaction() as tx:
            track = self.track(tx, actor, query.id)
        if query.view == "publications":
            page = self.pages.read(
                identity=f"{actor.researcher_id}/forward/{query.id}/publications",
                query={},
                limit=query.limit,
                cursor=query.cursor,
                statement="SELECT row_number() OVER (ORDER BY c.created_at "
                "DESC,c.manifest_sha256) ordinal, "
                "jsonb_build_object('result_ref',c.manifest_sha256,'published_at',c.created_at,"
                "'decision_through',c.boundary_session) value FROM "
                "daily_tracks.session_checkpoints c "
                "JOIN daily_tracks.tracks t ON t.id=c.track_id WHERE t.id=%s "
                "AND t.researcher_id=%s "
                "AND EXISTS(SELECT FROM research_runs.result_versions v WHERE "
                "v.public_ref=c.manifest_sha256) ORDER BY c.created_at DESC,c.manifest_sha256",
                params=[query.id, actor.researcher_id],
                page_type=ForwardPage,
            )
            return PublicationPage(forward_test_id=query.id, **page.model_dump())
        origin = track["origin"]
        return ForwardDetail(
            forward_test_id=track["id"],
            state=track["status"],
            registered_at=track["created_at"],
            **{
                k: track[k]
                for k in (
                    "first_session",
                    "decision_through",
                    "data_through",
                    "result_ref",
                    "last_advance",
                    "stop_cutoff",
                )
            },
            blocked_reason=track["missing_input"],
            **{
                k: origin[k]
                for k in (
                    "initial_state",
                    "signals",
                    "plan_ref",
                    "evidence_policy",
                    "data_source_ref",
                )
            },
            **({k: origin[k] for k in ("plan", "resolved_signals")} if query.include_plan else {}),
        )

    @staticmethod
    def track(tx, actor, track_id, *, lock=False):
        row = tx.execute(
            "SELECT * FROM daily_tracks.tracks WHERE researcher_id=%s AND id=%s "
            "AND first_session IS NOT NULL" + (" FOR UPDATE" if lock else ""),
            (actor.researcher_id, track_id),
        ).fetchone()
        if not row:
            raise ResearchOperationError("NOT_FOUND", "Tracked strategy was not found")
        return row

    def list(self, actor, query):
        actor.require(ResearchScope.TRACKING_READ)
        columns = {
            "kind": "'strategy_backtest'::text",
            "registered_at": "created_at",
            "first_session": "first_session",
            "decision_through": "decision_through",
            "result_ref": "result_ref",
            "data_through": "data_through",
            "plan_ref": "origin->>'plan_ref'",
            "data_source_ref": "origin->>'data_source_ref'",
        }
        selection = query.select or [
            "kind",
            "registered_at",
            "first_session",
            "decision_through",
            "result_ref",
        ]
        pairs = ",".join(f"'{col}',{columns[col]}" for col in selection)
        criteria = ["researcher_id=%s", "first_session IS NOT NULL"]
        params = [actor.researcher_id]
        filters = dict(query.filters or {})
        for key, column in [("ids", "id"), ("states", "status")]:
            if key in filters:
                filters[key] = sorted(filters[key])
                criteria.append(column + "=ANY(%s)")
                params.append(filters[key])
        if "data_source_ref" in filters:
            criteria.append("origin->>'data_source_ref'=%s")
            params.append(filters["data_source_ref"])
        return self.pages.read(
            identity=f"{actor.researcher_id}/forward",
            query={"filters": filters, "select": sorted(selection)},
            limit=query.limit,
            cursor=query.cursor,
            statement="SELECT row_number() OVER (ORDER BY created_at DESC,id) ordinal, "
            "jsonb_build_object('forward_test_id',id,'state',status,"
            + pairs
            + ") AS value FROM daily_tracks.tracks WHERE "
            + " AND ".join(criteria)
            + " ORDER BY created_at DESC,id",
            params=params,
            page_type=ForwardPage,
        )
