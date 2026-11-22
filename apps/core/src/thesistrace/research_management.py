"""Owner-only organization commands and their durable operation-scoped receipts."""

from hashlib import sha256
from typing import Annotated, Literal

from psycopg import OperationalError
from psycopg.types.json import Jsonb
from psycopg_pool import PoolTimeout
from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    model_validator,
)

from thesistrace.publication.serialization import canonical_json_bytes
from thesistrace.research_contract import canonical_json_numbers
from thesistrace.research_errors import ResearchOperationError, ResourceId

Name = Annotated[
    str,
    StringConstraints(strict=True, min_length=1, max_length=200, pattern=r"\S"),
    AfterValidator(str.strip),
]
Note = Annotated[str, StringConstraints(strict=True, max_length=1024)]


class OwnerCommand(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    request_id: ResourceId


class FolderCommand(OwnerCommand):
    name: Name


class OrganizeCommand(OwnerCommand):
    name: Name | None = None
    folder_id: ResourceId | None = None
    hypothesis: Note | None = None

    @model_validator(mode="after")
    def check_patch(self):
        keys = self.model_fields_set - {"request_id"}
        if not keys or any(getattr(self, key) is None for key in keys - {"hypothesis"}):
            raise ValueError("Supply a name, folder, or note")
        return self


class FolderRow(BaseModel):
    folder_id: ResourceId
    name: Name
    kind: Literal["regular", "default", "batch_system"]


class FolderPage(BaseModel):
    items: list[FolderRow]
    next_cursor: str | None


class FolderReceipt(FolderRow):
    request_id: ResourceId
    replayed: bool


class OrganizationReceipt(BaseModel):
    request_id: ResourceId
    replayed: bool
    experiment_id: ResourceId
    folder_id: ResourceId
    name: Name
    hypothesis: Note | None


class PageQuery(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    limit: int = Field(default=20, ge=1, le=100, strict=True)
    cursor: str | None = Field(default=None, min_length=1, max_length=4096)


def owner_write(database, actor, operation, resource, command, change):
    if not actor.owner_session:
        raise ResearchOperationError("FORBIDDEN", "This action requires the researcher's session")
    return recorded_write(database, actor, operation, resource, command, change)


def recorded_write(
    database, actor, operation, resource, command, change, *, unresolved_sources=None
):
    fields = command.model_dump(mode="json", exclude={"request_id"}, exclude_unset=True)
    if any(isinstance(v, str) and "\x00" in v for v in fields.values()):
        raise ResearchOperationError("INVALID_INPUT", "Text contains a null character")
    owner, key = actor.researcher_id, command.request_id
    digest = sha256(canonical_json_bytes([resource, canonical_json_numbers(fields)])).hexdigest()
    try:
        with database.transaction() as tx:
            tx.execute(
                "SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))",
                (f"owner_write:{owner}:{operation}:{key}",),
            )
            receipt = tx.execute(
                "SELECT fingerprint,outcome FROM research_runs.owner_receipts "
                "WHERE researcher_id=%s AND operation=%s AND request_id=%s",
                (owner, operation, key),
            ).fetchone()
            if receipt:
                if receipt["fingerprint"] != digest:
                    raise ResearchOperationError(
                        "IDEMPOTENCY_CONFLICT", "This key identifies another request"
                    )
                previous = dict(receipt["outcome"])
                if (
                    unresolved_sources
                    and not actor.permits_recorded_sources(previous["source_grants"])
                    and unresolved_sources(tx)
                ):
                    actor.require_recorded_sources(previous["source_grants"])
                previous.pop("source_grants", None)
                return {**previous, "replayed": True}
            outcome = {"request_id": key, "replayed": False, **change(tx)}
            tx.execute(
                "INSERT INTO research_runs.owner_receipts(researcher_id,"
                "operation,request_id,fingerprint,outcome) "
                "VALUES(%s,%s,%s,%s,%s)",
                (
                    owner,
                    operation,
                    key,
                    digest,
                    Jsonb({**outcome, "source_grants": actor.source_grants}),
                ),
            )
            return outcome
    except (OperationalError, PoolTimeout) as error:
        raise ResearchOperationError(
            "TEMPORARILY_UNAVAILABLE", "Research storage is unavailable"
        ) from error
