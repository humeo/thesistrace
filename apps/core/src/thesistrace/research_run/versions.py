"""Name the immutable documents that make up a public research result."""

from dataclasses import dataclass
from uuid import UUID

from thesistrace.publication import PublicationVerificationError, PublishedRef
from thesistrace.research_access import ResearchScope
from thesistrace.research_errors import ResearchOperationError


@dataclass(frozen=True)
class ResultDocuments:
    source: PublishedRef
    header: PublishedRef
    rows: PublishedRef
    data_ref: str


def bind_version(tx, public_ref, header_ref, rows_ref, data_ref):
    tx.execute(
        "INSERT INTO research_runs.result_versions(public_ref,header_ref,rows_ref,data_ref) "
        "VALUES(%s,%s,%s,%s)",
        (public_ref, header_ref, rows_ref, data_ref),
    )


def record_result(publication, tx, prepared, data_ref, *, expiring_payloads):
    if not data_ref:
        raise ValueError("Publishing a research result requires its frozen data reference")
    ref = publication.record(tx, prepared, expiring_payloads=expiring_payloads)
    bind_version(tx, ref.manifest_sha256, ref.manifest_sha256, ref.manifest_sha256, data_ref)
    return ref


def read_documents(tx, public_ref):
    documents = tx.execute(
        "SELECT v.header_ref,v.rows_ref,v.data_ref,m.sha256,m.kind,"
        "convert_from(m.manifest_bytes,'UTF8')::jsonb->'provenance' AS provenance "
        "FROM research_runs.result_versions v LEFT JOIN publication.manifests m "
        "ON m.sha256 IN (v.public_ref,v.header_ref,v.rows_ref) WHERE v.public_ref=%s",
        (public_ref,),
    ).fetchall()
    if not documents:
        owner = tx.execute(
            "SELECT 1 FROM research_runs.runs WHERE result_manifest_sha256=%s "
            "UNION ALL SELECT 1 FROM daily_tracks.session_checkpoints WHERE manifest_sha256=%s "
            "LIMIT 1",
            (public_ref, public_ref),
        ).fetchone()
        if owner:
            raise PublicationVerificationError("Published research documents are missing")
        raise ResearchOperationError("NOT_FOUND", "Published result was not found")
    row = documents[0]
    refs = {
        item["sha256"]: PublishedRef(item["sha256"], item["kind"], item["provenance"])
        for item in documents
        if item["sha256"] is not None
    }
    if set(refs) != {public_ref, row["header_ref"], row["rows_ref"]}:
        raise PublicationVerificationError("The published research manifest is incomplete")
    for digest in {row["header_ref"], row["rows_ref"]} - {public_ref}:
        if refs[digest].provenance.get("source") != public_ref:
            raise PublicationVerificationError(
                "Archived research projection has a different source"
            )
    return ResultDocuments(
        refs[public_ref], refs[row["header_ref"]], refs[row["rows_ref"]], row["data_ref"]
    )


def release_result(publication, tx, public_ref, *, still_referenced):
    if still_referenced:
        return
    row = tx.execute(
        "DELETE FROM research_runs.result_versions WHERE public_ref=%s RETURNING header_ref,"
        "rows_ref",
        (public_ref,),
    ).fetchone()
    refs = {public_ref, *row.values()} if row else {public_ref}
    for ref in sorted(refs):
        remaining = tx.execute(
            "SELECT 1 FROM research_runs.result_versions "
            "WHERE %s IN(public_ref,header_ref,rows_ref) LIMIT 1",
            (ref,),
        ).fetchone()
        publication.release_manifest_in_transaction(tx, ref, still_referenced=remaining is not None)


class ResearchReferences:
    """Resolve immutable references through the experiments and tracks that own them."""

    def __init__(self, database):
        self._database = database

    def find_definition(self, actor, kind: str, ref: str, *, tx=None) -> dict | None:
        if tx is None:
            with self._database.transaction() as transaction:
                return self.find_definition(actor, kind, ref, tx=transaction)
        owner = actor.researcher_id
        # A content-addressed definition can be owned through either source.
        # Check grants against every matching source before denying access.
        if kind not in {"plan", "signal", "cost", "module"}:
            raise ValueError("Unknown research definition kind")
        sources = [
            (
                ResearchScope.RESEARCH_READ,
                "research_runs.runs",
                "immutable_input->'research_plan'",
                "definition",
            ),
            (ResearchScope.TRACKING_READ, "daily_tracks.tracks", "origin", "plan"),
        ]
        grants = []
        definition = None
        for scope, table, document, plan_key in sources:
            if kind == "plan":
                statement = (
                    f"SELECT ({document})->'{plan_key}' AS definition FROM {table} "
                    f"WHERE researcher_id=%s AND ({document})->>'plan_ref'=%s LIMIT 1"
                )
            elif kind in {"cost", "module"}:
                statement = (
                    f"SELECT ({document})->'resolved_rules'->%s AS definition FROM {table} "
                    f"WHERE researcher_id=%s AND (({document})->'resolved_rules') ? %s LIMIT 1"
                )
            else:
                statement = (
                    f"SELECT item.value->'definition' AS definition FROM {table} "
                    f"CROSS JOIN LATERAL jsonb_each(({document})->'resolved_signals') item "
                    "WHERE researcher_id=%s AND item.value->>'signal_ref'=%s LIMIT 1"
                )
            args = (ref, owner, ref) if kind in {"cost", "module"} else (owner, ref)
            row = tx.execute(statement, args).fetchone()
            if row is not None:
                grants.append(scope)
                definition = row["definition"]
        if grants:
            actor.require_source(*grants)
            return definition
        if self.visible_reference(actor, ref, tx=tx):
            raise ResearchOperationError("REF_KIND_MISMATCH", f"Reference is not a {kind}")
        return None

    @staticmethod
    def _has_reference(tx, owner, ref):
        prefix, _, manifest = ref.partition(".")
        source_kind = {
            "account": "strategy_backtest",
            "execution_events": "strategy_backtest",
            "factor_samples": "factor_evaluation",
        }.get(prefix)
        if source_kind and manifest:
            return tx.execute(
                "SELECT 1 FROM research_runs.runs WHERE researcher_id=%s AND status='succeeded' "
                "AND immutable_input ? 'research_plan' AND immutable_input->>'research_kind'=%s "
                "AND result_manifest_sha256=%s LIMIT 1",
                (owner, source_kind, manifest),
            ).fetchone()
        return tx.execute(
            "SELECT 1 FROM research_runs.runs WHERE researcher_id=%s AND "
            "(id=%s OR result_manifest_sha256=%s OR immutable_input #>> "
            "'{research_plan,plan_ref}'=%s OR jsonb_path_exists(immutable_input, "
            "'$.research_plan.resolved_signals.* ? (@.signal_ref == $ref)',"
            " jsonb_build_object('ref',%s::text))) LIMIT 1",
            (owner, ref, ref, ref, ref),
        ).fetchone()

    def visible_reference(self, actor, ref, *, tx=None):
        if tx is None:
            with self._database.transaction() as transaction:
                return self.visible_reference(actor, ref, tx=transaction)
        owner = actor.researcher_id
        scopes = []
        if self._has_reference(tx, owner, ref):
            scopes.append(ResearchScope.RESEARCH_READ)
        prefix, _, digest = ref.partition(".")
        manifest = digest if prefix in {"execution_events", "account"} else ref
        tracked = tx.execute(
            "SELECT 1 FROM daily_tracks.tracks t WHERE t.researcher_id=%s AND "
            "(t.id=%s OR t.origin->>'plan_ref'=%s OR jsonb_path_exists(t.origin,"
            "'$.resolved_signals.* ? (@.signal_ref == $ref)', jsonb_build_object('ref',%s::text)) "
            "OR EXISTS (SELECT 1 FROM daily_tracks.session_checkpoints c "
            "WHERE c.track_id=t.id AND c.manifest_sha256=%s)) LIMIT 1",
            (owner, ref, ref, ref, manifest),
        ).fetchone()
        if tracked:
            scopes.append(ResearchScope.TRACKING_READ)
        if scopes:
            actor.require_source(*scopes)
        return bool(scopes)

    def result_documents(self, result_ref):
        with self._database.transaction() as tx:
            return read_documents(tx, result_ref)

    def published_experiment(self, owner: UUID, ref: str):
        with self._database.transaction() as tx:
            return tx.execute(
                "SELECT run.id, run.immutable_input, run.result_provenance, manifest.created_at "
                "AS published_at FROM research_runs.runs run JOIN publication.manifests manifest "
                "ON manifest.sha256=run.result_manifest_sha256 "
                "WHERE run.researcher_id=%s AND run.result_manifest_sha256=%s "
                "AND run.immutable_input ? 'research_plan' AND run.status='succeeded'",
                (owner, ref),
            ).fetchone()

    def published_forward(self, owner, result_ref):
        with self._database.transaction() as tx:
            return tx.execute(
                "SELECT t.id,t.origin,c.boundary_session,c.provenance AS result_provenance,"
                "c.created_at AS "
                "published_at "
                "FROM daily_tracks.session_checkpoints c JOIN daily_tracks.tracks t ON "
                "t.id=c.track_id "
                "WHERE t.researcher_id=%s AND c.manifest_sha256=%s AND t.first_session IS NOT NULL "
                "AND EXISTS(SELECT FROM research_runs.result_versions v WHERE "
                "v.public_ref=c.manifest_sha256)",
                (owner, result_ref),
            ).fetchone()

    def forward_report_segments(self, owner, tid, through, start):
        after_end = None
        while True:
            with self._database.transaction() as tx:
                rows = tx.execute(
                    "SELECT c.manifest_sha256,c.provenance,c.boundary_session FROM "
                    "daily_tracks.session_checkpoints c "
                    "JOIN daily_tracks.tracks t ON t.id=c.track_id WHERE t.researcher_id=%s "
                    "AND t.id=%s "
                    "AND EXISTS(SELECT FROM research_runs.result_versions v WHERE "
                    "v.public_ref=c.manifest_sha256) AND c.boundary_session<=%s AND "
                    "c.boundary_session>=%s "
                    "AND (%s::date IS NULL OR c.boundary_session>%s) ORDER BY "
                    "c.boundary_session LIMIT 32",
                    (owner, tid, through, start, after_end, after_end),
                ).fetchall()
            for row in rows:
                yield row["manifest_sha256"]
            if len(rows) < 32:
                break
            after_end = rows[-1]["boundary_session"]

    def forward_input_versions(self, owner, tid, through, start):
        with self._database.transaction() as tx:
            with tx.cursor(name="forward_input_versions") as rows:
                rows.execute(
                    "SELECT s.day::text AS session, v.data_ref AS "
                    "data_ref, "
                    "c.created_at AS recorded_at, c.provenance FROM daily_tracks.tracks t JOIN "
                    "daily_tracks.session_checkpoints c ON c.track_id=t.id "
                    "JOIN research_runs.result_versions v ON v.public_ref=c.manifest_sha256 "
                    "LEFT JOIN daily_tracks.session_progressions j ON c.progression_id=j.id "
                    "CROSS JOIN LATERAL unnest(COALESCE(j.target_sessions,"
                    "ARRAY[c.boundary_session])) AS s(day) "
                    "WHERE t.researcher_id=%s AND t.id=%s AND c.boundary_session<=%s AND "
                    "s.day>=%s ORDER BY s.day",
                    (owner, tid, through, start),
                )
                for row in rows:
                    yield {
                        "session": row["session"],
                        "stage": "valuation",
                        "revision": 1,
                        "data_ref": row["data_ref"],
                        "observed_at": row["session"]
                        + (
                            "T15:00:00+08:00"
                            if "advance_id" in row["provenance"]
                            else "T09:30:00+08:00"
                        ),
                        "recorded_at": row["recorded_at"].isoformat(),
                        "observation_kind": "published_snapshot",
                    }
