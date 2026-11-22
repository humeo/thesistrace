"""Name the immutable documents that make up a public research result."""

from dataclasses import dataclass

from thesistrace.publication import PublicationVerificationError, PublishedRef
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
    row = tx.execute(
        "SELECT header_ref,rows_ref,data_ref FROM research_runs.result_versions "
        "WHERE public_ref=%s FOR SHARE",
        (public_ref,),
    ).fetchone()
    if row is None:
        owner = tx.execute(
            "SELECT 1 FROM research_runs.runs WHERE result_manifest_sha256=%s "
            "UNION ALL SELECT 1 FROM daily_tracks.session_checkpoints WHERE manifest_sha256=%s "
            "LIMIT 1",
            (public_ref, public_ref),
        ).fetchone()
        if owner:
            raise PublicationVerificationError("Published research documents are missing")
        raise ResearchOperationError("NOT_FOUND", "Published result was not found")
    refs = {}
    for item in tx.execute(
        "SELECT sha256,kind,convert_from(manifest_bytes,'UTF8')::jsonb->'provenance' "
        "AS provenance FROM publication.manifests WHERE sha256=ANY(%s)",
        (list({public_ref, row["header_ref"], row["rows_ref"]}),),
    ):
        refs[item["sha256"]] = PublishedRef(item["sha256"], item["kind"], item["provenance"])
    if set(refs) != {public_ref, row["header_ref"], row["rows_ref"]}:
        raise PublicationVerificationError("The published research manifest is incomplete")
    for digest in {row["header_ref"], row["rows_ref"]} - {public_ref}:
        if refs[digest].provenance.get("source") != public_ref:
            raise PublicationVerificationError("Archived research projection has a different source")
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
