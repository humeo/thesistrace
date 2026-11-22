"""Admit a manual refresh at a pinned snapshot and an unbroken prefix of sessions."""

from bisect import bisect_left, bisect_right
from datetime import time
from typing import ClassVar
from uuid import uuid4
from zoneinfo import ZoneInfo

from psycopg.types.json import Jsonb
from pydantic import BaseModel, ConfigDict, model_validator

from thesistrace.daily_track.quota import TrackingSelectionError, admit_tracking_action
from thesistrace.data.fields import alpha_field_catalog
from thesistrace.research_access import ResearchScope
from thesistrace.research_authoring.plans import exchange_sessions
from thesistrace.research_contract import validate_tool_input
from thesistrace.research_errors import (
    BusinessError,
    ErrorResponse,
    ResearchOperationError,
    ResourceId,
)
from thesistrace.research_management import recorded_write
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


class RefreshForward(ForwardInput):
    tool = "refresh_forward_test"
    id: ResourceId
    request_id: ResourceId
    selected_ids: list[ResourceId] | None = None


class RefreshReceipt(BaseModel):
    forward_test_id: ResourceId
    request_id: ResourceId
    replayed: bool
    state: str
    decision_through: str | None
    target: dict | None
    outcome: str
    reason: dict | None


def _ready_sessions(track, snapshot, now):
    calendar = exchange_sessions()
    begin = (
        bisect_right(calendar, track["decision_through"])
        if track["decision_through"]
        else bisect_left(calendar, track["first_session"])
    )
    local = now.astimezone(MARKET)
    market_end = bisect_right(calendar, snapshot.data_through_session)
    clock_end = (bisect_left if local.time() < time(15) else bisect_right)(calendar, local.date())
    phases = track["origin"]["dependencies"]
    fields = {
        entry.alpha.identifier: (entry.field_id, entry.family_id) for entry in alpha_field_catalog()
    }
    fields["industry_membership"] = (None, "equity.industry_membership")
    actual = set(snapshot.research_sessions)
    warmup = track["origin"]["warmup_sessions"]
    first = max(0, begin - warmup)
    end = min(market_end, clock_end)
    if end <= begin:
        return [], None
    sessions = {d.isoformat() for d in calendar[first:end]}
    universes = {
        ref: snapshot.available_universe_sessions(ref, sessions)
        for ref in {
            ref
            for phase in phases
            if phase["stage"] in {"signal", "decision"}
            for ref in phase["rule_refs"]
        }
    }
    observations = sorted({f for phase in phases for f in phase["fields"]})
    field_lookbacks = track["origin"]["field_lookbacks"]
    ready = []

    def missing(day, field):
        return ready, {
            "code": "INPUT_NOT_READY",
            "message": f"{field} has no published input for {day}",
            "retryable": True,
            "missing_input": {"session": day.isoformat(), "catalog_id": field},
        }

    for index in range(first, end):
        day = calendar[index]
        if day not in actual:
            return missing(day, "close")
        for field in observations:
            if index < begin - field_lookbacks.get(field, 0):
                continue
            field_id, family = fields[field]
            coverage = snapshot.family_coverage.get(family)
            gap = snapshot.family_gap_ranges.get(family)
            published = snapshot.family_published_through.get(family, snapshot.data_through_session)
            if (
                (field_id and field_id not in snapshot.available_field_ids)
                or coverage is None
                or not coverage.start <= day <= coverage.end
                or published is None
                or published < day
                or (gap and gap[0] <= day <= gap[1])
            ):
                return missing(day, field)
        for universe, available in universes.items():
            if day.isoformat() not in available:
                return missing(day, universe)
        if index >= begin:
            if index < warmup:
                return missing(day, "close")
            ready.append(day)
    return ready, None


def refresh_forward(service, actor, command):
    actor.require(ResearchScope.TRACKING_EXECUTE)
    if command.selected_ids is not None:
        command = command.model_copy(update={"selected_ids": sorted(command.selected_ids)})

    def admit(tx):
        owner = actor.researcher_id
        # All cross-track quota changes take this lock before an individual row lock.
        try:
            limit = service.quota_policy(owner).active_daily_track_limit
            admit_tracking_action(tx, owner, command.id, limit, command.selected_ids)
        except QuotaPolicyUnavailable as error:
            raise ResearchOperationError(
                "TEMPORARILY_UNAVAILABLE", "Tracking quota is unavailable"
            ) from error
        except TrackingSelectionError as error:
            if error.code == "TRACK_SELECTION_REQUIRED" and limit:
                refused = ResearchOperationError(
                    "STATE_CONFLICT", "Choose active tracked strategies"
                )
                refused.response = ErrorResponse(
                    error=BusinessError(
                        code="SELECTION_REQUIRED",
                        message="Choose active tracked strategies",
                        retryable=False,
                        selection={"max_active": limit, "eligible_ids": error.selected},
                    )
                )
                raise refused from error
            raise ResearchOperationError(
                "STATE_CONFLICT", "Tracking slot selection is unavailable"
            ) from error
        track = service.track(tx, actor, command.id, lock=True)
        if track["status"] in {"stopped", "stopping"}:
            raise ResearchOperationError("STATE_CONFLICT", "Tracking has stopped")
        now = service.clock()
        last = track["last_advance"]
        previous = track["decision_through"]
        common = {
            "forward_test_id": command.id,
            "decision_through": previous.isoformat() if previous else None,
        }

        def receipt(outcome, state="active", target=None, reason=None):
            return {
                **common,
                "outcome": outcome,
                "state": state,
                "target": target,
                "reason": reason,
            }

        if track["missing_input"] and not track["missing_input"]["retryable"]:
            return receipt("waiting_for_data", "blocked", reason=track["missing_input"])
        if last and last["state"] in {"queued", "running"}:
            return receipt("already_queued", target=last["target"])
        if last and last["state"] == "blocked":
            target = last["target"]
            job = track["blocked_progression_id"]
            latest = service.snapshots.current_in_transaction(tx)
            if latest:
                tx.execute(
                    "UPDATE daily_tracks.tracks SET data_through=%s WHERE id=%s",
                    (latest.data_through_session, command.id),
                )
            progress = tx.execute(
                "SELECT provenance FROM daily_tracks.session_progressions WHERE id=%s", (job,)
            ).fetchone()
            if progress["provenance"].get("capacity_ready") is False:
                return receipt("execution_blocked", "blocked", target, track["missing_input"])
            tx.execute(
                "UPDATE daily_tracks.session_progressions SET status='queued',"
                "queue_position=nextval('daily_tracks.work_queue_sequence') WHERE id=%s",
                (job,),
            )
        else:
            snapshot = service.snapshots.current_in_transaction(tx)
            if snapshot is None:
                raise ResearchOperationError(
                    "DATA_REF_UNAVAILABLE", "There is no published tracking dataset"
                )
            days, gap = _ready_sessions(track, snapshot, now)
            if not days:
                state = "blocked" if gap else "active"
                tx.execute(
                    "UPDATE daily_tracks.tracks SET status=%s, blocked_reason=%s, missing_input=%s,"
                    "data_through=%s WHERE id=%s",
                    (
                        state,
                        "INPUT_NOT_READY" if gap else None,
                        Jsonb(gap) if gap else None,
                        snapshot.data_through_session,
                        command.id,
                    ),
                )
                return receipt("waiting_for_data" if gap else "up_to_date", state, reason=gap)
            job = "advance_" + uuid4().hex
            target = {
                "data_ref": snapshot.publication_ref,
                "from_session": days[0].isoformat(),
                "through_session": days[-1].isoformat(),
            }
            tx.execute(
                "INSERT INTO daily_tracks.session_progressions(id,track_id,"
                "predecessor_checkpoint_manifest_sha256,target_sessions,target_start_session,target_end_session,"
                "planning_data_generation_id,queue_position,status,provenance) VALUES(%s,%s,%s,"
                "%s,%s,%s,%s,"
                "nextval('daily_tracks.work_queue_sequence'),'queued',%s)",
                (
                    job,
                    command.id,
                    track["result_ref"],
                    days,
                    days[0],
                    days[-1],
                    snapshot.generation_manifest_sha256,
                    Jsonb({"target": target, "after_target_gap": gap}),
                ),
            )
            tx.execute(
                "UPDATE daily_tracks.tracks SET data_through=%s WHERE id=%s",
                (snapshot.data_through_session, command.id),
            )
        advance = {"state": "queued", "updated_at": now.isoformat(), "target": target}
        tx.execute(
            "UPDATE daily_tracks.tracks SET status='active',blocked_reason=NULL,"
            "blocked_progression_id=NULL,missing_input=NULL,last_advance=%s WHERE id=%s",
            (Jsonb(advance), command.id),
        )
        return receipt("queued", target=target)

    return RefreshReceipt.model_validate(
        recorded_write(service.database, actor, "forward_refresh", command.id, command, admit)
    )
