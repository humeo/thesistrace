from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, contextmanager, nullcontext
from dataclasses import dataclass
from datetime import datetime
from hashlib import sha256
from pathlib import Path
from uuid import uuid4

from psycopg.errors import UniqueViolation

from thesistrace._postgres import PostgresDatabase, PostgresTransaction
from thesistrace.data.generation_store import (
    MountedFamilyGenerationDescriptor,
    MountedGenerationAdmission,
)
from thesistrace.data.head_store import DatasetHeadPointer, MountedDatasetHeadStore

_LIFECYCLE_LOCK = "thesistrace-mounted-data-lifecycle"
MOUNTED_DATA_MUTATION_LOCK = "thesistrace-mounted-data-mutation"
_OWNER_KINDS = {
    "research_batch_attempt",
    "research_run_attempt",
    "tracking_advance_attempt",
}


def _data_ref(tx, generation, benchmark):
    first = tx.execute(
        "SELECT benchmark_snapshot_sha256 FROM data.published_generations WHERE manifest_sha256=%s",
        (generation,),
    ).fetchone()
    if first is None or first["benchmark_snapshot_sha256"] == benchmark:
        return generation
    # A benchmark-only publication creates a distinct research snapshot of the same market data.
    return sha256(f"{generation}.{benchmark or 'none'}".encode("ascii")).hexdigest()


def record_publication(tx, former_ref, published):
    generation = published.generation_manifest_sha256
    if former_ref and former_ref != generation:
        tx.execute("INSERT INTO data.published_generations(manifest_sha256) VALUES (%s) "
                   "ON CONFLICT DO NOTHING", (former_ref,))
    ref = _data_ref(tx, generation, published.benchmark_snapshot_sha256)
    tx.execute(
        "INSERT INTO data.published_generations(manifest_sha256,source_market_sha256,"
        "benchmark_snapshot_sha256) VALUES (%s,%s,%s) ON CONFLICT DO NOTHING",
        (ref, generation if ref != generation else None, published.benchmark_snapshot_sha256),
    )


class DataLifecycleError(RuntimeError):
    pass


class DataNotReady(DataLifecycleError):
    pass


@contextmanager
def mounted_data_mutation_lock(
    database: PostgresDatabase,
    *,
    exclusive_name: str | None = None,
) -> Iterator[None]:
    """Let operators coexist while excluding Reset and collection."""
    with database.session_advisory_lock_shared(
        MOUNTED_DATA_MUTATION_LOCK,
        exclusive_name=exclusive_name,
    ):
        yield


@contextmanager
def try_exclusive_mounted_data_mutation_lock(
    database: PostgresDatabase,
) -> Iterator[bool]:
    """Try to exclude active mounted writers without waiting behind their work."""
    with database.try_session_advisory_lock(MOUNTED_DATA_MUTATION_LOCK) as acquired:
        yield acquired


@dataclass(frozen=True)
class GenerationPin:
    id: str
    owner_kind: str
    owner_id: str
    generation_manifest_sha256: str
    status: str
    lease_expires_at: datetime
    heartbeat_at: datetime


@dataclass(frozen=True)
class PinnedGeneration:
    pin: GenerationPin
    descriptor: MountedFamilyGenerationDescriptor


@dataclass(frozen=True)
class ProtectedRefreshCandidate:
    operation_id: str
    generation_manifest_sha256: str
    resolved_candidate: object


class DatasetLifecycle:
    """The shared PostgreSQL fence for mounted Head and Generation retention state."""

    def __init__(self, database: PostgresDatabase, mount_root: Path | str) -> None:
        self._database = database
        self._heads = MountedDatasetHeadStore(mount_root)

    def current_pointer(self) -> DatasetHeadPointer | None:
        for _ in range(4):
            with self._database.transaction() as transaction:
                lock_data_lifecycle(transaction)
                pointer = self._heads.current_pointer()
            if pointer is None:
                return None
            try:
                self._heads.resolve_descriptor(pointer)
            except RuntimeError:
                with self._database.transaction() as transaction:
                    lock_data_lifecycle(transaction)
                    if self._heads.current_pointer() == pointer:
                        raise
                continue
            with self._database.transaction() as transaction:
                lock_data_lifecycle(transaction)
                if self._heads.current_pointer() == pointer:
                    return pointer
        raise DataLifecycleError("Dataset Head changed repeatedly during inspection")

    def snapshot_publication(self, ref=None):
        with self._database.transaction() as tx:
            return self.snapshot_publication_in_transaction(tx, ref)

    def snapshot_publication_in_transaction(self, tx, ref=None):
        lock_data_lifecycle(tx)
        if ref is not None:
            row = tx.execute(
                "SELECT COALESCE(source_market_sha256,manifest_sha256) AS market, "
                "benchmark_snapshot_sha256 AS benchmark FROM data.published_generations "
                "WHERE manifest_sha256=%s",
                (ref,),
            ).fetchone()
            if row is not None:
                return ref, row["market"], row["benchmark"]
        head = self._heads.current_pointer()
        if head is None:
            return None
        market, benchmark = head.generation_manifest_sha256, head.benchmark_snapshot_sha256
        current = _data_ref(tx, market, benchmark)
        return (current, market, benchmark) if ref in (None, current) else None

    def published_through(self, generation_ref: str, ids: list[str] | None) -> list[str]:
        with self._database.transaction() as tx:
            rows = tx.execute(
                "SELECT manifest_sha256 FROM data.published_generations WHERE ordinal <= "
                "(SELECT ordinal FROM data.published_generations WHERE manifest_sha256 = %s) "
                "AND (%s::text[] IS NULL OR manifest_sha256 = ANY(%s))", (generation_ref, ids, ids),
            ).fetchall()
        refs = {row["manifest_sha256"] for row in rows}
        if ids is None or generation_ref in ids:
            refs.add(generation_ref)
        return sorted(refs)

    def _is_current(self, generation_ref: str) -> bool:
        head = self._heads.current_pointer()
        return head is not None and head.generation_manifest_sha256 == generation_ref

    def current_admission_in_transaction(
        self,
        transaction: PostgresTransaction,
    ) -> MountedGenerationAdmission | None:
        """Keep the admission calendar stable through a caller's short read snapshot."""
        lock_data_lifecycle(transaction)
        pointer = self._heads.current_pointer()
        return None if pointer is None else self._heads.resolve_admission(pointer)

    def current_admission(self) -> MountedGenerationAdmission | None:
        for _ in range(4):
            with self._database.transaction() as transaction:
                lock_data_lifecycle(transaction)
                pointer = self._heads.current_pointer()
            if pointer is None:
                return None
            try:
                admission = self._heads.resolve_admission(pointer)
            except RuntimeError:
                with self._database.transaction() as transaction:
                    lock_data_lifecycle(transaction)
                    if self._heads.current_pointer() == pointer:
                        raise
                continue
            with self._database.transaction() as transaction:
                lock_data_lifecycle(transaction)
                if self._heads.current_pointer() == pointer:
                    return admission
        raise DataLifecycleError("Dataset Head changed repeatedly during inspection")

    def protect_candidate(
        self,
        *,
        operation_id: str,
        generation_manifest_sha256: str,
        lease_seconds: float,
    ) -> None:
        self._register_candidate(
            operation_id=operation_id,
            generation_manifest_sha256=generation_manifest_sha256,
            lease_seconds=lease_seconds,
        )
        try:
            self._heads.validate_generation(generation_manifest_sha256)
        except RuntimeError:
            self.release_candidate(operation_id=operation_id)
            raise

    def protect_prevalidated_candidate(
        self,
        *,
        operation_id: str,
        generation_manifest_sha256: str,
        lease_seconds: float,
    ) -> None:
        """Protect an immutable generation already validated by its producer."""
        self._register_candidate(
            operation_id=operation_id,
            generation_manifest_sha256=generation_manifest_sha256,
            lease_seconds=lease_seconds,
        )

    def _register_candidate(
        self,
        *,
        operation_id: str,
        generation_manifest_sha256: str,
        lease_seconds: float,
        admission_guard: Callable[[PostgresTransaction], None] | None = None,
    ) -> None:
        _require_identity(operation_id, "candidate operation")
        _require_lease(lease_seconds)
        with self._database.transaction() as transaction:
            lock_data_lifecycle(transaction)
            if admission_guard is not None:
                admission_guard(transaction)
            if collection_is_active(transaction):
                raise DataLifecycleError("Data collection is active")
            row = transaction.execute(
                """
                SELECT generation_manifest_sha256, status
                FROM data.generation_candidates
                WHERE operation_id = %s
                FOR UPDATE
                """,
                (operation_id,),
            ).fetchone()
            if row is None:
                transaction.execute(
                    """
                    INSERT INTO data.generation_candidates (
                        operation_id, generation_manifest_sha256, status, lease_expires_at
                    ) VALUES (
                        %s, %s, 'live',
                        clock_timestamp() + make_interval(secs => %s)
                    )
                    """,
                    (operation_id, generation_manifest_sha256, lease_seconds),
                )

            elif row != {
                "generation_manifest_sha256": generation_manifest_sha256,
                "status": "live",
            }:
                raise DataLifecycleError("candidate operation identity conflicts")
            else:
                transaction.execute(
                    """
                    UPDATE data.generation_candidates
                    SET lease_expires_at = clock_timestamp() + make_interval(secs => %s),
                        updated_at = clock_timestamp()
                    WHERE operation_id = %s AND status = 'live'
                    """,
                    (lease_seconds, operation_id),
                )

    def retain_generation_in_transaction(
        self,
        transaction: PostgresTransaction,
        *,
        retention_id: str,
        generation_manifest_sha256: str,
        lease_seconds: float,
    ) -> None:
        _require_identity(retention_id, "Generation retention")
        _require_lease(lease_seconds)
        lock_data_lifecycle(transaction)
        self._heads.inspect_generation(generation_manifest_sha256)
        transaction.execute(
            """
            INSERT INTO data.generation_candidates (
                operation_id, generation_manifest_sha256, status, lease_expires_at
            ) VALUES (
                %s, %s, 'live',
                clock_timestamp() + make_interval(secs => %s)
            )
            ON CONFLICT (operation_id) DO UPDATE
            SET generation_manifest_sha256 = EXCLUDED.generation_manifest_sha256,
                status = 'live',
                lease_expires_at = EXCLUDED.lease_expires_at,
                released_at = NULL,
                updated_at = now()
            """,
            (retention_id, generation_manifest_sha256, lease_seconds),
        )

    def release_retention_in_transaction(
        self,
        transaction: PostgresTransaction,
        *,
        retention_id: str,
    ) -> None:
        lock_data_lifecycle(transaction)
        transaction.execute(
            """
            UPDATE data.generation_candidates
            SET status = 'released', released_at = now(), updated_at = now()
            WHERE operation_id = %s AND status = 'live'
            """,
            (retention_id,),
        )

    @contextmanager
    def protected_refresh_candidate(
        self,
        *,
        operation_id: str,
        generation_manifest_sha256: str,
        lease_seconds: float,
        admission_guard: Callable[[PostgresTransaction], None] | None = None,
    ) -> Iterator[ProtectedRefreshCandidate]:
        self._register_candidate(
            operation_id=operation_id,
            generation_manifest_sha256=generation_manifest_sha256,
            lease_seconds=lease_seconds,
            admission_guard=admission_guard,
        )
        # Market refresh materialization validates the replacement window and preserves
        # unchanged content-addressed Families. Resolve only the resulting root here so
        # candidate protection does not revalidate immutable historical objects.
        with self._heads.resolved_descriptor_candidate(generation_manifest_sha256) as resolved:
            yield ProtectedRefreshCandidate(
                operation_id=operation_id,
                generation_manifest_sha256=generation_manifest_sha256,
                resolved_candidate=resolved,
            )

    def compare_and_swap_refresh_head(
        self,
        *,
        expected_generation_manifest_sha256: str | None,
        candidate: ProtectedRefreshCandidate,
        prepared_at: datetime | None = None,
        benchmark_snapshot_sha256: str | None = None,
        publication_guard: (
            Callable[[PostgresTransaction], AbstractContextManager[None]] | None
        ) = None,
    ) -> DatasetHeadPointer:
        with self._database.transaction() as transaction:
            lock_data_lifecycle(transaction)
            guard = nullcontext() if publication_guard is None else publication_guard(transaction)
            with guard:
                protected = transaction.execute(
                    """
                    SELECT generation_manifest_sha256, status
                    FROM data.generation_candidates
                    WHERE operation_id = %s
                      AND status = 'live'
                      AND lease_expires_at > clock_timestamp()
                    FOR UPDATE
                    """,
                    (candidate.operation_id,),
                ).fetchone()
                if protected != {
                    "generation_manifest_sha256": candidate.generation_manifest_sha256,
                    "status": "live",
                }:
                    raise DataLifecycleError("Head candidate is not protected by live work")
                head = self._heads.compare_and_swap_pointer_resolved(
                    expected_generation_manifest_sha256=(expected_generation_manifest_sha256),
                    candidate=candidate.resolved_candidate,  # type: ignore[arg-type]
                    prepared_at=prepared_at,
                    benchmark_snapshot_sha256=benchmark_snapshot_sha256,
                )
                record_publication(transaction, expected_generation_manifest_sha256, head)
                transaction.execute(
                    """
                    UPDATE data.generation_candidates
                    SET status = 'released', released_at = now(), updated_at = now()
                    WHERE operation_id = %s AND status = 'live'
                    """,
                    (candidate.operation_id,),
                )
                return head

    def compare_and_swap_head(
        self,
        *,
        expected_generation_manifest_sha256: str | None,
        candidate_generation_manifest_sha256: str,
        operation_id: str,
        prepared_at: datetime | None = None,
        benchmark_snapshot_sha256: str | None = None,
        financial_publication_key: str | None = None,
        daily_financial_publication_key: str | None = None,
        industry_publication_key: str | None = None,
        publication_guard: (
            Callable[[PostgresTransaction], AbstractContextManager[None]] | None
        ) = None,
    ) -> DatasetHeadPointer:
        # protect_candidate already decoded and validated every immutable object.
        # Re-resolve only the content-addressed descriptor at publication time.
        with self._heads.resolved_descriptor_candidate(
            candidate_generation_manifest_sha256
        ) as resolved:
            with self._database.transaction() as transaction:
                lock_data_lifecycle(transaction)
                guard = (
                    nullcontext() if publication_guard is None else publication_guard(transaction)
                )
                with guard:
                    candidate = transaction.execute(
                        """
                        SELECT generation_manifest_sha256, status
                        FROM data.generation_candidates
                        WHERE operation_id = %s
                          AND status = 'live'
                          AND lease_expires_at > clock_timestamp()
                        FOR UPDATE
                        """,
                        (operation_id,),
                    ).fetchone()
                    if candidate != {
                        "generation_manifest_sha256": candidate_generation_manifest_sha256,
                        "status": "live",
                    }:
                        raise DataLifecycleError("Head candidate is not protected by live work")
                    head = self._heads.compare_and_swap_pointer_resolved(
                        expected_generation_manifest_sha256=(expected_generation_manifest_sha256),
                        candidate=resolved,
                        prepared_at=prepared_at,
                        benchmark_snapshot_sha256=benchmark_snapshot_sha256,
                    )
                    record_publication(transaction, expected_generation_manifest_sha256, head)
                    if financial_publication_key is not None:
                        receipt = transaction.execute(
                            """
                            UPDATE data.financial_refresh_operations
                            SET publication_head_moved_at = %s, updated_at = now()
                            WHERE idempotency_key = %s AND status = 'succeeded'
                              AND composed_generation_manifest_sha256 = %s
                              AND publication_head_moved_at IS NULL
                            """,
                            (
                                prepared_at,
                                financial_publication_key,
                                candidate_generation_manifest_sha256,
                            ),
                        )
                        if receipt.rowcount != 1:
                            raise DataLifecycleError("Financial publication receipt conflicted")
                    if daily_financial_publication_key is not None:
                        receipt = transaction.execute(
                            """
                            UPDATE data.financial_daily_refresh_operations
                            SET publication_head_moved_at = %s, updated_at = now()
                            WHERE idempotency_key = %s AND status = 'running'
                              AND composed_generation_manifest_sha256 = %s
                              AND publication_head_moved_at IS NULL
                            """,
                            (
                                prepared_at,
                                daily_financial_publication_key,
                                candidate_generation_manifest_sha256,
                            ),
                        )
                        if receipt.rowcount != 1:
                            raise DataLifecycleError(
                                "Daily Financial publication receipt conflicted"
                            )
                    if industry_publication_key is not None:
                        receipt = transaction.execute(
                            """
                            UPDATE data.industry_refresh_operations
                            SET publication_head_moved_at = %s, updated_at = now()
                            WHERE idempotency_key = %s AND status = 'succeeded'
                              AND composed_generation_manifest_sha256 = %s
                              AND publication_head_moved_at IS NULL
                            """,
                            (
                                prepared_at,
                                industry_publication_key,
                                candidate_generation_manifest_sha256,
                            ),
                        )
                        if receipt.rowcount != 1:
                            raise DataLifecycleError("Industry publication receipt conflicted")
                    transaction.execute(
                        """
                        UPDATE data.generation_candidates
                        SET status = 'released', released_at = now(), updated_at = now()
                        WHERE operation_id = %s AND status = 'live'
                        """,
                        (operation_id,),
                    )
                    return head

    def release_candidate(self, *, operation_id: str) -> None:
        with self._database.transaction() as transaction:
            lock_data_lifecycle(transaction)
            transaction.execute(
                """
                UPDATE data.generation_candidates
                SET status = 'released', released_at = now(), updated_at = now()
                WHERE operation_id = %s AND status = 'live'
                """,
                (operation_id,),
            )

    def pin_current(
        self,
        *,
        owner_kind: str,
        owner_id: str,
        lease_seconds: float,
    ) -> PinnedGeneration:
        with self._database.transaction() as transaction:
            return self.pin_current_in_transaction(
                transaction,
                owner_kind=owner_kind,
                owner_id=owner_id,
                lease_seconds=lease_seconds,
            )

    def pin_current_in_transaction(
        self,
        transaction: PostgresTransaction,
        *,
        owner_kind: str,
        owner_id: str,
        lease_seconds: float,
    ) -> PinnedGeneration:
        if owner_kind not in _OWNER_KINDS:
            raise ValueError("Generation pin owner kind is invalid")
        _require_identity(owner_id, "Generation pin owner")
        _require_lease(lease_seconds)
        lock_data_lifecycle(transaction)
        pointer = self._heads.current_pointer()
        if pointer is None:
            raise DataNotReady("Dataset Head is not ready")
        generation = self._heads.resolve_descriptor(pointer)
        pin_id = f"generation_pin_{uuid4().hex[:20]}"
        try:
            row = transaction.execute(
                """
                INSERT INTO data.generation_pins (
                    id, owner_kind, owner_id, generation_manifest_sha256,
                    status, lease_expires_at
                ) VALUES (
                    %s, %s, %s, %s, 'active',
                    now() + make_interval(secs => %s)
                )
                RETURNING id, owner_kind, owner_id, generation_manifest_sha256,
                          status, lease_expires_at, heartbeat_at
                """,
                (
                    pin_id,
                    owner_kind,
                    owner_id,
                    pointer.generation_manifest_sha256,
                    lease_seconds,
                ),
            ).fetchone()
        except UniqueViolation as error:
            raise DataLifecycleError("Generation pin owner already has a pin") from error
        assert row is not None
        return PinnedGeneration(pin=_pin(row), descriptor=generation)

    def pin_generation_in_transaction(
        self,
        transaction: PostgresTransaction,
        *,
        generation_manifest_sha256: str,
        owner_kind: str,
        owner_id: str,
        lease_seconds: float,
    ) -> PinnedGeneration:
        if owner_kind not in _OWNER_KINDS:
            raise ValueError("Generation pin owner kind is invalid")
        _require_identity(owner_id, "Generation pin owner")
        _require_lease(lease_seconds)
        lock_data_lifecycle(transaction)
        generation = self._heads.inspect_generation(generation_manifest_sha256)
        pin_id = f"generation_pin_{uuid4().hex[:20]}"
        try:
            row = transaction.execute(
                """
                INSERT INTO data.generation_pins (
                    id, owner_kind, owner_id, generation_manifest_sha256,
                    status, lease_expires_at
                ) VALUES (
                    %s, %s, %s, %s, 'active',
                    clock_timestamp() + make_interval(secs => %s)
                )
                RETURNING id, owner_kind, owner_id, generation_manifest_sha256,
                          status, lease_expires_at, heartbeat_at
                """,
                (
                    pin_id,
                    owner_kind,
                    owner_id,
                    generation_manifest_sha256,
                    lease_seconds,
                ),
            ).fetchone()
        except UniqueViolation as error:
            raise DataLifecycleError("Generation pin owner already has a pin") from error
        assert row is not None
        return PinnedGeneration(pin=_pin(row), descriptor=generation)

    def heartbeat_pin(self, pin_id: str, *, owner_id: str, lease_seconds: float) -> GenerationPin:
        with self._database.transaction() as transaction:
            return self.heartbeat_pin_in_transaction(
                transaction,
                pin_id,
                owner_id=owner_id,
                lease_seconds=lease_seconds,
            )

    def heartbeat_pin_in_transaction(
        self,
        transaction: PostgresTransaction,
        pin_id: str,
        *,
        owner_id: str,
        lease_seconds: float,
    ) -> GenerationPin:
        _require_lease(lease_seconds)
        lock_data_lifecycle(transaction)
        row = transaction.execute(
            """
            UPDATE data.generation_pins
            SET heartbeat_at = clock_timestamp(),
                lease_expires_at = clock_timestamp() + make_interval(secs => %s)
            WHERE id = %s AND owner_id = %s AND status = 'active'
            RETURNING id, owner_kind, owner_id, generation_manifest_sha256,
                      status, lease_expires_at, heartbeat_at
            """,
            (lease_seconds, pin_id, owner_id),
        ).fetchone()
        if row is None:
            raise DataLifecycleError("active Generation pin was not found")
        return _pin(row)

    def release_pin(self, pin_id: str, *, owner_id: str) -> None:
        with self._database.transaction() as transaction:
            self.release_pin_in_transaction(
                transaction,
                pin_id,
                owner_id=owner_id,
            )

    def release_pin_in_transaction(
        self,
        transaction: PostgresTransaction,
        pin_id: str,
        *,
        owner_id: str,
    ) -> None:
        lock_data_lifecycle(transaction)
        result = transaction.execute(
            """
            UPDATE data.generation_pins
            SET status = 'released', released_at = now()
            WHERE id = %s AND owner_id = %s AND status = 'active'
            """,
            (pin_id, owner_id),
        )
        if result.rowcount != 1:
            raise DataLifecycleError("active Generation pin was not found")

    def release_pin_if_active_in_transaction(
        self,
        transaction: PostgresTransaction,
        pin_id: str,
        *,
        owner_id: str,
    ) -> bool:
        lock_data_lifecycle(transaction)
        result = transaction.execute(
            """
            UPDATE data.generation_pins
            SET status = 'released', released_at = now()
            WHERE id = %s AND owner_id = %s AND status = 'active'
            """,
            (pin_id, owner_id),
        )
        return result.rowcount == 1

    def active_pins(self) -> tuple[GenerationPin, ...]:
        with self._database.transaction() as transaction:
            lock_data_lifecycle(transaction)
            rows = transaction.execute(
                """
                SELECT id, owner_kind, owner_id, generation_manifest_sha256,
                       status, lease_expires_at, heartbeat_at
                FROM data.generation_pins
                WHERE status = 'active'
                ORDER BY id
                """
            ).fetchall()
            return tuple(_pin(row) for row in rows)

    def retention_root_ids_in_transaction(
        self,
        transaction: PostgresTransaction,
    ) -> tuple[str, ...]:
        lock_data_lifecycle(transaction)
        roots: set[str] = set()
        pointer = self._heads.current_pointer()
        if pointer is not None:
            roots.add(pointer.generation_manifest_sha256)
        roots.update(
            str(row["generation_manifest_sha256"])
            for row in transaction.execute(
                """
                SELECT generation_manifest_sha256
                FROM data.generation_pins
                WHERE status = 'active'
                """
            ).fetchall()
        )
        roots.update(
            str(row["generation_manifest_sha256"])
            for row in transaction.execute(
                """
                SELECT generation_manifest_sha256
                FROM data.generation_candidates
                WHERE status = 'live'
                """
            ).fetchall()
        )
        # A manually accepted target survives head replacement, capacity blocks
        # and worker restarts until it is published or explicitly cancelled.
        roots.update(
            row["planning_data_generation_id"]
            for row in transaction.execute(
                "SELECT DISTINCT planning_data_generation_id FROM "
                "daily_tracks.session_progressions "
                "WHERE status IN ('queued','running','blocked','stopping') "
                "AND provenance ? 'target'"
            ).fetchall()
        )
        return tuple(sorted(roots))


def lock_data_lifecycle(transaction: PostgresTransaction) -> None:
    transaction.execute(
        "SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))",
        (_LIFECYCLE_LOCK,),
    )


def collection_is_active(transaction: PostgresTransaction) -> bool:
    row = transaction.execute(
        """
        SELECT EXISTS (
            SELECT 1 FROM data.collection_operations WHERE status = 'running'
        ) AS active
        """
    ).fetchone()
    return bool(row and row["active"])


def release_generation_candidate(
    transaction: PostgresTransaction,
    *,
    operation_id: str,
) -> None:
    _require_identity(operation_id, "candidate operation")
    transaction.execute(
        """
        UPDATE data.generation_candidates
        SET status = 'released', released_at = now(), updated_at = now()
        WHERE operation_id = %s AND status = 'live'
        """,
        (operation_id,),
    )


def _pin(row: dict[str, object]) -> GenerationPin:
    return GenerationPin(
        id=str(row["id"]),
        owner_kind=str(row["owner_kind"]),
        owner_id=str(row["owner_id"]),
        generation_manifest_sha256=str(row["generation_manifest_sha256"]),
        status=str(row["status"]),
        lease_expires_at=row["lease_expires_at"],
        heartbeat_at=row["heartbeat_at"],
    )


def _require_identity(value: str, subject: str) -> None:
    if not value.strip():
        raise ValueError(f"{subject} must not be empty")


def _require_lease(value: float) -> None:
    if value <= 0:
        raise ValueError("Generation lifecycle lease must be positive")


__all__ = (
    "DataLifecycleError",
    "DataNotReady",
    "DatasetLifecycle",
    "GenerationPin",
    "collection_is_active",
    "lock_data_lifecycle",
    "release_generation_candidate",
)
