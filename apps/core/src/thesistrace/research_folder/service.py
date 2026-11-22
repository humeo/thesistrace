from typing import Literal
from uuid import UUID, uuid4

from psycopg import OperationalError
from psycopg.errors import ForeignKeyViolation
from psycopg_pool import PoolTimeout

from thesistrace._postgres import PostgresDatabase, PostgresTransaction
from thesistrace.research_access import ResearchScope
from thesistrace.research_errors import ResearchOperationError
from thesistrace.research_folder.models import (
    ResearchFolderList,
    ResearchFolderSummary,
)
from thesistrace.research_management import FolderPage, owner_write

DEFAULT_FOLDER_ID = "folder_default"
BATCH_RESEARCH_FOLDER_ID = "folder_batch_research"


class ResearchFolderConflict(RuntimeError):
    def __init__(self, code: Literal[
        "SYSTEM_FOLDER_RENAME_FORBIDDEN", "SYSTEM_FOLDER_DELETE_FORBIDDEN", "FOLDER_NOT_EMPTY",
        "FOLDER_NAME_EXISTS",
    ]) -> None:
        self.code = code
        super().__init__(code)


class ResearchFolderTemporarilyUnavailable(RuntimeError):
    pass


class ResearchFolderService:
    def __init__(self, database: PostgresDatabase, pages) -> None:
        self._database = database
        self.pages = pages

    def context_folders(self, researcher_id: UUID) -> ResearchFolderList:
        try:
            with self._database.transaction() as transaction:
                rows = transaction.execute(
                    """
                    SELECT id, name, is_default, created_at
                    FROM research_folders.folders
                    WHERE researcher_id = %s
                    ORDER BY is_default DESC, created_at, id
                    """,
                    (researcher_id,),
                ).fetchall()
        except (OperationalError, PoolTimeout) as error:
            raise ResearchFolderTemporarilyUnavailable(
                "Research Folders are unavailable",
            ) from error
        return ResearchFolderList(
            items=[ResearchFolderSummary.model_validate(row) for row in rows]
        )

    def list(self, actor, query):
        actor.require(ResearchScope.RESEARCH_READ)
        order = "is_default DESC, created_at, id"
        stmt = (
            f"SELECT row_number() OVER (ORDER BY {order}) AS ordinal, jsonb_build_object("
            "'folder_id',id,'name',CASE WHEN is_default THEN '默认' ELSE name END,"
            "'kind',CASE WHEN is_default THEN 'default' WHEN id=%s THEN "
            "'batch_system' ELSE 'regular' END) AS value "
            "FROM research_folders.folders WHERE researcher_id=%s AND "
            "(id<>%s OR EXISTS(SELECT 1 FROM research_batches.batches WHERE researcher_id=%s) "
            "OR EXISTS(SELECT 1 FROM research_runs.runs WHERE researcher_id=%s AND folder_id=%s)) "
            f"ORDER BY {order}"
        )
        return self.pages.read(
            identity=f"{actor.researcher_id}/folders",
            query={},
            limit=query.limit,
            cursor=query.cursor,
            statement=stmt,
            params=[
                BATCH_RESEARCH_FOLDER_ID,
                actor.researcher_id,
                BATCH_RESEARCH_FOLDER_ID,
                actor.researcher_id,
                actor.researcher_id,
                BATCH_RESEARCH_FOLDER_ID,
            ],
            page_type=FolderPage,
        )

    def create(self, actor, command):
        def create_in(tx):
            folder_id = f"folder_{uuid4().hex[:20]}"
            _require_available_name(tx, actor.researcher_id, folder_id, command.name)
            tx.execute(
                "INSERT INTO research_folders.folders(researcher_id,id,name,is_default) "
                "VALUES(%s,%s,%s,false)",
                (actor.researcher_id, folder_id, command.name),
            )
            return {"folder_id": folder_id, "name": command.name, "kind": "regular"}

        return owner_write(self._database, actor, "folder_create", None, command, create_in)

    def rename(self, actor, folder_id, command):
        def rename_in(tx):
            _require_regular(tx, actor.researcher_id, folder_id)
            _require_available_name(tx, actor.researcher_id, folder_id, command.name)
            tx.execute(
                "UPDATE research_folders.folders SET name=%s,updated_at=now() "
                "WHERE researcher_id=%s AND id=%s",
                (command.name, actor.researcher_id, folder_id),
            )
            return {"folder_id": folder_id, "name": command.name, "kind": "regular"}

        return owner_write(self._database, actor, "folder_rename", folder_id, command, rename_in)

    def delete(self, actor, folder_id, command):
        def delete_in(tx):
            _require_regular(tx, actor.researcher_id, folder_id)
            try:
                tx.execute(
                    "DELETE FROM research_folders.folders WHERE researcher_id=%s AND id=%s",
                    (actor.researcher_id, folder_id),
                )
            except ForeignKeyViolation as error:
                raise ResearchOperationError("STATE_CONFLICT", "Folder is not empty") from error
            return {}

        owner_write(self._database, actor, "folder_delete", folder_id, command, delete_in)


def _require_regular(tx, owner, folder_id):
    row = tx.execute(
        "SELECT is_default FROM research_folders.folders WHERE researcher_id=%s AND id=%s "
        "FOR UPDATE",
        (owner, folder_id),
    ).fetchone()
    if row is None:
        raise ResearchOperationError("NOT_FOUND", "Research folder was not found")
    if row["is_default"] or folder_id == BATCH_RESEARCH_FOLDER_ID:
        raise ResearchOperationError("STATE_CONFLICT", "This is a system folder")


def _require_available_name(
    transaction: PostgresTransaction,
    researcher_id: UUID,
    folder_id: str,
    name: str,
) -> None:
    # Serialize name checks and writes across API processes for this Researcher.
    transaction.execute(
        "SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))",
        (f"research-folder-names:{researcher_id}",),
    )
    duplicate = transaction.execute(
        """
        SELECT 1 FROM research_folders.folders
        WHERE researcher_id = %s AND id <> %s AND lower(name) = lower(%s)
        LIMIT 1
        """,
        (researcher_id, folder_id, name),
    ).fetchone()
    if duplicate is not None or name == "默认":
        raise ResearchOperationError("STATE_CONFLICT", "Folder name is already in use")
