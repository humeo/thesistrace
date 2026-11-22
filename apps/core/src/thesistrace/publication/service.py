from __future__ import annotations

import hashlib
import json
import os
import re
import time
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import AbstractContextManager, contextmanager, nullcontext
from contextvars import ContextVar
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from botocore.client import BaseClient
from botocore.exceptions import (
    ClientError,
    ConnectionClosedError,
    ConnectTimeoutError,
    EndpointConnectionError,
    HTTPClientError,
    ReadTimeoutError,
)
from psycopg import Error as PostgresError
from pyarrow import ArrowException

from thesistrace._postgres import PostgresDatabase, PostgresTransaction
from thesistrace.publication.serialization import (
    ParquetContractError,
    ParquetWriterContract,
    canonical_json_bytes,
    compressed_json_bytes,
    parquet_bytes,
    read_compressed_json_bytes,
)

MANIFEST_SCHEMA_VERSION = 1
OBJECT_READ_ATTEMPTS = 3
OBJECT_STREAM_CHUNK_BYTES = 1024 * 1024
IDENTIFIER_PATTERN = re.compile(r"^[a-z][a-z0-9_.-]{0,127}$")
PUBLICATION_MUTATION_LOCK = "thesistrace-publication-mutation"
PUBLICATION_STAGING_LOCK = "thesistrace-publication-staging"
TRANSIENT_S3_ERRORS = (
    ConnectionClosedError,
    ConnectTimeoutError,
    EndpointConnectionError,
    HTTPClientError,
    ReadTimeoutError,
)


class PublicationPreparationError(ValueError):
    pass


class PublicationVerificationError(ValueError):
    pass


class PublicationPayloadExpired(PublicationVerificationError):
    """A retained diagnostic payload reached its deadline during a read."""


class PublicationUnavailableError(
    PublicationPreparationError,
    PublicationVerificationError,
):
    """The object store could not complete an otherwise valid operation."""


class PublicationNotFoundError(LookupError):
    pass


@dataclass(frozen=True)
class JsonPayload:
    value: object


@dataclass(frozen=True)
class CompressedJsonPayload:
    value: object


@dataclass(frozen=True)
class ParquetRowsPayload:
    rows: Sequence[Mapping[str, object]]
    contract: ParquetWriterContract


@dataclass(frozen=True)
class StagedPayload:
    sha256: str
    byte_size: int
    media_type: str
    serialization: Mapping[str, object]


type PublicationPayload = CompressedJsonPayload | JsonPayload | ParquetRowsPayload | StagedPayload
type StagingAuthority = Callable[[], AbstractContextManager[None]]


def _staging_authority(
    authority: StagingAuthority | None,
) -> AbstractContextManager[None]:
    return nullcontext() if authority is None else authority()


@dataclass(frozen=True)
class PreparedPublication:
    manifest_sha256: str
    _manifest_bytes: bytes = field(repr=False)

    @property
    def kind(self) -> str:
        return str(_load_manifest(self._manifest_bytes, self.manifest_sha256)["kind"])

    @property
    def object_count(self) -> int:
        return len(_manifest_objects(_load_manifest(self._manifest_bytes, self.manifest_sha256)))

    @property
    def payload_sha256s(self) -> dict[str, str]:
        return {
            str(item["name"]): str(item["sha256"])
            for item in _manifest_objects(
                _load_manifest(self._manifest_bytes, self.manifest_sha256)
            )
        }

    @property
    def exact_bytes(self) -> int:
        manifest = _load_manifest(self._manifest_bytes, self.manifest_sha256)
        return len(self._manifest_bytes) + sum(
            int(item["bytes"]) for item in _manifest_objects(manifest)
        )


@dataclass(frozen=True)
class VerifiedPayload:
    media_type: str
    content: bytes
    serialization: Mapping[str, object]


@dataclass(frozen=True)
class VerifiedBundle:
    kind: str
    manifest_sha256: str
    provenance: object
    payloads: Mapping[str, VerifiedPayload]


@dataclass(frozen=True)
class PublishedRef:
    manifest_sha256: str
    kind: str
    provenance: object


def lock_publication_mutation(transaction: PostgresTransaction) -> None:
    """Take the publication fence before any product-row locks in a write transaction."""
    transaction.execute(
        "SELECT pg_advisory_xact_lock(hashtext(%s))",
        (PUBLICATION_MUTATION_LOCK,),
    )


def try_lock_publication_collection(transaction: PostgresTransaction) -> bool:
    """Called after the mutation fence; never wait for a publisher that needs it."""
    row = transaction.execute(
        "SELECT pg_try_advisory_xact_lock(hashtext(%s)) AS acquired",
        (PUBLICATION_STAGING_LOCK,),
    ).fetchone()
    return bool(row and row["acquired"])


def s3_storage_is_available(s3: BaseClient) -> bool:
    try:
        return s3.list_buckets()["ResponseMetadata"]["HTTPStatusCode"] == 200
    except (ClientError, *TRANSIENT_S3_ERRORS):
        return False


class Publication:
    def __init__(
        self,
        database: PostgresDatabase,
        s3: BaseClient,
        *,
        bucket: str,
    ) -> None:
        if not bucket:
            raise ValueError("Publication bucket is required")
        self._database = database
        self._s3 = s3
        self._bucket = bucket
        self._bucket_ready = False
        self._verified_read_context: ContextVar[tuple | None] = ContextVar(
            "publication_verified_read_context", default=None,
        )
        self._staging_connection: ContextVar[PostgresTransaction | None] = ContextVar(
            "publication_staging_connection", default=None,
        )

    @contextmanager
    def staging(self) -> Iterator[None]:
        """Protect staged bytes until reference commit or abandonment.

        Concurrent publishers share this fence. Collection retries later instead
        of deleting an object reused from an older, released publication. Keep
        the scope through record's transaction exit; process loss releases it.
        """
        with self._database.session_advisory_lock_shared(PUBLICATION_STAGING_LOCK) as connection:
            token = self._staging_connection.set(connection)
            try:
                yield
            finally:
                self._staging_connection.reset(token)

    def _require_staging_session(self) -> None:
        connection = self._staging_connection.get()
        if connection is not None:
            try:
                connection.execute("SELECT 1")
                connection.commit()
            except PostgresError as error:
                raise PublicationUnavailableError("Publication staging session was lost") from error

    @property
    def storage_identity(self) -> dict[str, str]:
        """Non-secret storage coordinates for explicit maintenance receipts."""
        return {"endpoint": self._s3.meta.endpoint_url, "bucket": self._bucket}

    def storage_is_available(self) -> bool:
        return s3_storage_is_available(self._s3)

    def prepare(
        self,
        *,
        kind: str,
        payloads: Mapping[str, PublicationPayload],
        provenance: object,
        staging_authority: StagingAuthority | None = None,
    ) -> PreparedPublication:
        self._require_staging_session()
        _require_identifier(kind, subject="publication kind")
        if not payloads:
            raise PublicationPreparationError("a publication requires at least one payload")
        canonical_provenance = _canonical_json_value(provenance, subject="provenance")
        serialized: list[tuple[str, bytes, str, dict[str, object]]] = []
        staged: list[tuple[str, StagedPayload]] = []
        for name in sorted(payloads):
            with _staging_authority(staging_authority):
                pass
            _require_identifier(name, subject="payload name")
            payload = payloads[name]
            if isinstance(payload, StagedPayload):
                self._verify_streaming(
                    payload.sha256,
                    payload.byte_size,
                    staging_authority=staging_authority,
                )
                staged.append((name, payload))
            else:
                content, media_type, serialization = _serialize_payload(payload)
                serialized.append((name, content, media_type, serialization))

        self._ensure_bucket(staging_authority=staging_authority)
        manifest_objects: list[dict[str, object]] = []
        for name, content, media_type, serialization in serialized:
            digest = hashlib.sha256(content).hexdigest()
            self._put_immutable(
                digest,
                content,
                media_type=media_type,
                staging_authority=staging_authority,
            )
            manifest_objects.append(
                {
                    "bytes": len(content),
                    "media_type": media_type,
                    "name": name,
                    "serialization": serialization,
                    "sha256": digest,
                }
            )
        manifest_objects.extend(
            {
                "bytes": payload.byte_size,
                "media_type": payload.media_type,
                "name": name,
                "serialization": dict(payload.serialization),
                "sha256": payload.sha256,
            }
            for name, payload in staged
        )
        manifest_objects.sort(key=lambda item: str(item["name"]))

        manifest = {
            "kind": kind,
            "objects": manifest_objects,
            "provenance": canonical_provenance,
            "schema_version": MANIFEST_SCHEMA_VERSION,
        }
        manifest_bytes = canonical_json_bytes(manifest)
        return PreparedPublication(
            manifest_sha256=hashlib.sha256(manifest_bytes).hexdigest(),
            _manifest_bytes=manifest_bytes,
        )

    def stage(
        self,
        payload: JsonPayload | ParquetRowsPayload,
        *,
        staging_authority: StagingAuthority | None = None,
    ) -> StagedPayload:
        self._require_staging_session()
        content, media_type, serialization = _serialize_payload(payload)
        self._ensure_bucket(staging_authority=staging_authority)
        digest = hashlib.sha256(content).hexdigest()
        self._put_immutable(
            digest,
            content,
            media_type=media_type,
            staging_authority=staging_authority,
        )
        return StagedPayload(
            sha256=digest,
            byte_size=len(content),
            media_type=media_type,
            serialization=serialization,
        )

    def stage_file(
        self,
        path: Path,
        *,
        media_type: str,
        serialization: Mapping[str, object],
        staging_authority: StagingAuthority | None = None,
    ) -> StagedPayload:
        """Stage one file without materializing its complete contents in Python memory."""

        self._require_staging_session()
        if not media_type:
            raise PublicationPreparationError("staged file requires a media type")
        canonical_serialization = _canonical_json_value(
            serialization,
            subject="serialization",
        )
        if not isinstance(canonical_serialization, dict):
            raise PublicationPreparationError("staged file serialization must be an object")
        try:
            byte_size, digest = _file_size_and_sha256(path)
        except OSError as error:
            raise PublicationPreparationError("staged file could not be read") from error
        if byte_size <= 0:
            raise PublicationPreparationError("staged file requires content")
        self._ensure_bucket(staging_authority=staging_authority)
        self._put_immutable_file(
            digest,
            path,
            byte_size=byte_size,
            media_type=media_type,
            staging_authority=staging_authority,
        )
        return StagedPayload(
            sha256=digest,
            byte_size=byte_size,
            media_type=media_type,
            serialization=canonical_serialization,
        )

    def verify_prepared(self, prepared: PreparedPublication) -> VerifiedBundle:
        manifest = _load_manifest(prepared._manifest_bytes, prepared.manifest_sha256)
        objects = _manifest_objects(manifest)
        verified_payloads: dict[str, VerifiedPayload] = {}
        for item in objects:
            name, digest, expected_bytes, media_type, serialization = _object_descriptor(item)
            content = self._read_verified(digest, expected_bytes)
            verified_payloads[name] = VerifiedPayload(
                media_type=media_type,
                content=content,
                serialization=serialization,
            )
        return VerifiedBundle(
            kind=str(manifest["kind"]),
            manifest_sha256=prepared.manifest_sha256,
            provenance=manifest["provenance"],
            payloads=verified_payloads,
        )

    def record(
        self,
        transaction: PostgresTransaction,
        prepared: PreparedPublication,
        *, expiring_payloads: frozenset[str] = frozenset(),
    ) -> PublishedRef:
        lock_publication_mutation(transaction)
        self._require_staging_session()
        manifest = _load_manifest(prepared._manifest_bytes, prepared.manifest_sha256)
        objects = _manifest_objects(manifest)

        if not expiring_payloads <= set(prepared.payload_sha256s):
            raise PublicationVerificationError("Expiring payload names are not in the manifest")
        if transaction.execute(
            "SELECT 1 FROM publication.expired_payloads WHERE manifest_sha256 = %s LIMIT 1",
            (prepared.manifest_sha256,),
        ).fetchone():
            raise PublicationVerificationError("An expired publication cannot be republished")

        # Recording verifies each object independently.  It must not retain every
        # object body as verify_prepared() intentionally does for read callers.
        for item in objects:
            _name, digest, byte_size, _media_type, _serialization = _object_descriptor(item)
            self._verify_streaming(digest, byte_size)

        for item in objects:
            _name, digest, byte_size, _media_type, _serialization = _object_descriptor(item)
            transaction.execute(
                """
                INSERT INTO publication.objects (sha256, byte_size)
                VALUES (%s, %s)
                ON CONFLICT (sha256) DO NOTHING
                """,
                (digest, byte_size),
            )
            stored = transaction.execute(
                "SELECT byte_size FROM publication.objects WHERE sha256 = %s",
                (digest,),
            ).fetchone()
            if stored != {"byte_size": byte_size}:
                raise PublicationVerificationError("Publication object record conflicts")

        transaction.execute(
            """
            INSERT INTO publication.manifests (
                sha256,
                schema_version,
                kind,
                manifest_bytes
            )
            VALUES (%s, %s, %s, %s)
            ON CONFLICT (sha256) DO NOTHING
            """,
            (
                prepared.manifest_sha256,
                manifest["schema_version"],
                manifest["kind"],
                prepared._manifest_bytes,
            ),
        )
        stored_manifest = transaction.execute(
            """
            SELECT schema_version, kind, manifest_bytes
            FROM publication.manifests
            WHERE sha256 = %s
            """,
            (prepared.manifest_sha256,),
        ).fetchone()
        if stored_manifest is None or (
            stored_manifest["schema_version"] != manifest["schema_version"]
            or stored_manifest["kind"] != manifest["kind"]
            or bytes(stored_manifest["manifest_bytes"]) != prepared._manifest_bytes
        ):
            raise PublicationVerificationError("Publication manifest record conflicts")

        for ordinal, item in enumerate(objects):
            name, digest, _byte_size, _media_type, _serialization = _object_descriptor(item)
            transaction.execute(
                """
                INSERT INTO publication.manifest_objects (
                    manifest_sha256,
                    ordinal,
                    logical_name,
                    object_sha256
                )
                VALUES (%s, %s, %s, %s)
                ON CONFLICT DO NOTHING
                """,
                (prepared.manifest_sha256, ordinal, name, digest),
            )
        self._verify_recorded_links(transaction, prepared.manifest_sha256, objects)
        if expiring_payloads:
            transaction.execute(
                "INSERT INTO publication.payload_retention "
                "(manifest_sha256, payload_names, published_at, expires_at) "
                "VALUES (%s, %s, now(), now() + interval '7 days') ON CONFLICT DO NOTHING",
                (prepared.manifest_sha256, sorted(expiring_payloads)),
            )
            row = transaction.execute(
                "SELECT payload_names FROM publication.payload_retention "
                "WHERE manifest_sha256 = %s",
                (prepared.manifest_sha256,),
            ).fetchone()
            if row["payload_names"] != sorted(expiring_payloads):
                raise PublicationVerificationError("Publication retention scope conflicts")
        return PublishedRef(
            manifest_sha256=prepared.manifest_sha256,
            kind=str(manifest["kind"]),
            provenance=manifest["provenance"],
        )

    def read(self, published_ref: PublishedRef) -> VerifiedBundle:
        with self._database.transaction() as transaction:
            return self.read_in_transaction(transaction, published_ref)

    def payload_names(self, published_ref: PublishedRef) -> frozenset[str]:
        """Inspect verified manifest inventory without downloading payload bodies."""
        with self._database.transaction() as transaction:
            return self.payload_names_in_transaction(transaction, published_ref)

    def payload_names_in_transaction(
        self, transaction: PostgresTransaction, published_ref: PublishedRef,
    ) -> frozenset[str]:
        manifest = self._validated_published_manifest(transaction, published_ref)
        return frozenset(_object_descriptor(item)[0] for item in _manifest_objects(manifest))

    @contextmanager
    def verified_read_scope(self, transaction: PostgresTransaction, reference: PublishedRef):
        """Reuse verified immutable inventory while the caller holds its retention row lock."""
        manifest = self._validated_published_manifest(transaction, reference)
        identity = (reference.manifest_sha256, reference.kind,
                    canonical_json_bytes(reference.provenance))
        descriptors = _manifest_descriptors(manifest)
        token = self._verified_read_context.set((transaction, identity, manifest, descriptors))
        try:
            yield
        finally:
            self._verified_read_context.reset(token)

    def read_selected(
        self,
        published_ref: PublishedRef,
        payload_names: frozenset[str],
    ) -> VerifiedBundle:
        with self._database.transaction() as transaction:
            return self.read_selected_in_transaction(
                transaction,
                published_ref,
                payload_names,
            )

    def materialize_payload(
        self,
        published_ref: PublishedRef,
        payload_name: str,
        destination: Path,
        *,
        staging_authority: StagingAuthority | None = None,
    ) -> StagedPayload:
        """Stream one committed payload to an atomically completed local file."""

        _require_identifier(payload_name, subject="payload name")
        if destination.exists():
            raise PublicationPreparationError("Publication destination already exists")
        partial = destination.with_name(f"{destination.name}.partial")
        if partial.exists():
            raise PublicationPreparationError("Publication destination scratch already exists")
        with self._database.transaction() as transaction:
            manifest = self._validated_published_manifest(transaction, published_ref)
            self._require_live_payloads(transaction, published_ref, {payload_name})
        descriptors = {
            name: (digest, expected_bytes, media_type, serialization)
            for name, digest, expected_bytes, media_type, serialization in (
                _object_descriptor(item) for item in _manifest_objects(manifest)
            )
        }
        descriptor = descriptors.get(payload_name)
        if descriptor is None:
            raise PublicationVerificationError("Selected Publication payload does not exist")
        digest, expected_bytes, media_type, serialization = descriptor
        destination.parent.mkdir(parents=True, exist_ok=True)
        self._materialize_verified(
            digest,
            expected_bytes,
            partial,
            destination,
            staging_authority=staging_authority,
        )
        return StagedPayload(
            sha256=digest,
            byte_size=expected_bytes,
            media_type=media_type,
            serialization=serialization,
        )

    def read_in_transaction(
        self,
        transaction: PostgresTransaction,
        published_ref: PublishedRef,
    ) -> VerifiedBundle:
        return self._read_in_transaction(transaction, published_ref, payload_names=None)

    def read_selected_in_transaction(
        self,
        transaction: PostgresTransaction,
        published_ref: PublishedRef,
        payload_names: frozenset[str],
    ) -> VerifiedBundle:
        return self._read_in_transaction(
            transaction,
            published_ref,
            payload_names=payload_names,
        )

    def _read_in_transaction(
        self,
        transaction: PostgresTransaction,
        published_ref: PublishedRef,
        *,
        payload_names: frozenset[str] | None,
    ) -> VerifiedBundle:
        manifest = self._validated_published_manifest(transaction, published_ref)
        context = self._verified_read_context.get()
        if context is not None and context[2] is manifest:
            descriptors = context[3]
        else:
            descriptors = _manifest_descriptors(manifest)
        selected_names = set(descriptors) if payload_names is None else payload_names
        if not all(name in descriptors for name in selected_names):
            raise PublicationVerificationError("Selected Publication payload does not exist")
        self._require_live_payloads(transaction, published_ref, selected_names)
        verified_payloads: dict[str, VerifiedPayload] = {}
        for name in sorted(selected_names):
            digest, expected_bytes, media_type, serialization = descriptors[name]
            content = self._read_verified(digest, expected_bytes)
            verified_payloads[name] = VerifiedPayload(
                media_type=media_type,
                content=content,
                serialization=serialization,
            )
        return VerifiedBundle(
            kind=str(manifest["kind"]),
            manifest_sha256=published_ref.manifest_sha256,
            provenance=manifest["provenance"],
            payloads=verified_payloads,
        )

    @staticmethod
    def _require_live_payloads(transaction, published_ref, names):
        if transaction.execute(
            "SELECT 1 FROM publication.payload_retention WHERE manifest_sha256 = %s "
            "AND payload_names && %s "
            "AND (expired_at IS NOT NULL OR expires_at <= clock_timestamp())",
            (published_ref.manifest_sha256, sorted(names)),
        ).fetchone():
            raise PublicationPayloadExpired("Selected diagnostic payloads have expired")

    def _validated_published_manifest(
        self,
        transaction: PostgresTransaction,
        published_ref: PublishedRef,
    ) -> dict[str, object]:
        context = self._verified_read_context.get()
        identity = (published_ref.manifest_sha256, published_ref.kind,
                    canonical_json_bytes(published_ref.provenance))
        if context is not None and context[0] is transaction and context[1] == identity:
            return context[2]
        row = transaction.execute(
            """
            SELECT schema_version, kind, manifest_bytes
            FROM publication.manifests
            WHERE sha256 = %s
            """,
            (published_ref.manifest_sha256,),
        ).fetchone()
        if row is None:
            raise PublicationNotFoundError("Publication is not committed")
        manifest_bytes = bytes(row["manifest_bytes"])
        manifest = _load_manifest(manifest_bytes, published_ref.manifest_sha256)
        objects = _manifest_objects(manifest)
        self._verify_recorded_links(transaction, published_ref.manifest_sha256, objects)
        if row["schema_version"] != manifest["schema_version"]:
            raise PublicationVerificationError(
                "Publication manifest schema record does not match manifest"
            )
        if row["kind"] != published_ref.kind or manifest["kind"] != published_ref.kind:
            raise PublicationVerificationError("PublishedRef kind does not match manifest")
        if canonical_json_bytes(manifest["provenance"]) != canonical_json_bytes(
            published_ref.provenance
        ):
            raise PublicationVerificationError("PublishedRef provenance does not match manifest")
        return manifest

    def release_manifest_in_transaction(
        self,
        transaction: PostgresTransaction,
        manifest_sha256: str,
        *,
        still_referenced: bool,
    ) -> None:
        """Release one product reference and enqueue only newly unreferenced bytes."""
        lock_publication_mutation(transaction)
        if still_referenced:
            return
        objects = transaction.execute(
            """
            SELECT object_sha256
            FROM publication.manifest_objects
            WHERE manifest_sha256 = %s
            """,
            (manifest_sha256,),
        ).fetchall()
        transaction.execute(
            "DELETE FROM publication.manifest_objects WHERE manifest_sha256 = %s",
            (manifest_sha256,),
        )
        transaction.execute(
            "DELETE FROM publication.manifests WHERE sha256 = %s",
            (manifest_sha256,),
        )
        for row in objects:
            digest = str(row["object_sha256"])
            transaction.execute(
                """
                INSERT INTO publication.object_deletions (object_sha256)
                SELECT %s
                WHERE NOT EXISTS (
                    SELECT 1
                    FROM publication.manifest_objects
                    WHERE object_sha256 = %s
                )
                ON CONFLICT (object_sha256) DO NOTHING
                """,
                (digest, digest),
            )

    def collect_one_pending_deletion(self) -> bool:
        """Delete one queued object after checking its committed references."""
        with self._database.transaction() as transaction:
            return self.collect_pending_deletion_in_transaction(transaction) is not None

    def collect_pending_deletion_in_transaction(
        self, transaction: PostgresTransaction, *, deadline: float | None = None,
        object_sha256: str | None = None,
    ) -> str | None:
        """Use the caller's maintenance connection and per-object transaction."""
        lock_publication_mutation(transaction)
        if not try_lock_publication_collection(transaction):
            return None
        row = transaction.execute(
            """
            SELECT object_sha256
            FROM publication.object_deletions
            WHERE (%s::text IS NULL OR object_sha256 = %s)
            ORDER BY created_at, object_sha256
            FOR UPDATE SKIP LOCKED
            LIMIT 1
            """,
            (object_sha256, object_sha256),
        ).fetchone()
        if row is None:
            return None
        digest = str(row["object_sha256"])
        referenced = transaction.execute(
            """
            SELECT 1
            FROM publication.manifest_objects
            WHERE object_sha256 = %s
            LIMIT 1
            """,
            (digest,),
        ).fetchone()
        if referenced is not None:
            transaction.execute(
                "DELETE FROM publication.object_deletions WHERE object_sha256 = %s",
                (digest,),
            )
            return "retained"
        if deadline is not None and time.monotonic() >= deadline:
            return None
        self._delete_immutable(digest)
        transaction.execute(
            "DELETE FROM publication.object_deletions WHERE object_sha256 = %s",
            (digest,),
        )
        transaction.execute(
            """
            DELETE FROM publication.objects
            WHERE sha256 = %s
              AND NOT EXISTS (
                SELECT 1
                FROM publication.manifest_objects
                WHERE object_sha256 = %s
              )
            """,
            (digest, digest),
        )
        return "deleted"

    @staticmethod
    def _verify_recorded_links(
        transaction: PostgresTransaction,
        manifest_sha256: str,
        objects: Sequence[Mapping[str, Any]],
    ) -> None:
        rows = transaction.execute(
            """
            SELECT
                mo.ordinal,
                mo.logical_name,
                mo.object_sha256,
                o.byte_size
            FROM publication.manifest_objects AS mo
            JOIN publication.objects AS o ON o.sha256 = mo.object_sha256
            WHERE mo.manifest_sha256 = %s
            UNION ALL
            SELECT ordinal, logical_name, object_sha256, byte_size
            FROM publication.expired_payloads WHERE manifest_sha256 = %s
            ORDER BY ordinal
            """,
            (manifest_sha256, manifest_sha256),
        ).fetchall()
        expected = []
        for ordinal, item in enumerate(objects):
            name, digest, byte_size, _media_type, _serialization = _object_descriptor(item)
            expected.append(
                {
                    "ordinal": ordinal,
                    "logical_name": name,
                    "object_sha256": digest,
                    "byte_size": byte_size,
                }
            )
        if rows != expected:
            raise PublicationVerificationError("Publication manifest-object records conflict")

    def _ensure_bucket(self, *, staging_authority: StagingAuthority | None) -> None:
        if self._bucket_ready:
            return
        try:
            with _staging_authority(staging_authority):
                self._s3.head_bucket(Bucket=self._bucket)
            self._bucket_ready = True
            return
        except ClientError as error:
            if _error_code(error) not in {"404", "NoSuchBucket", "NotFound"}:
                if _client_error_is_transient(error):
                    raise PublicationUnavailableError(
                        "Publication bucket is temporarily unavailable"
                    ) from error
                raise PublicationPreparationError("Publication bucket is unavailable") from error
        except TRANSIENT_S3_ERRORS as error:
            raise PublicationUnavailableError(
                "Publication bucket is temporarily unavailable"
            ) from error
        try:
            with _staging_authority(staging_authority):
                self._s3.create_bucket(Bucket=self._bucket)
        except ClientError as error:
            if _error_code(error) not in {"BucketAlreadyExists", "BucketAlreadyOwnedByYou"}:
                if _client_error_is_transient(error):
                    raise PublicationUnavailableError(
                        "Publication bucket could not be reached"
                    ) from error
                raise PublicationPreparationError(
                    "Publication bucket could not be created"
                ) from error
        except TRANSIENT_S3_ERRORS as error:
            raise PublicationUnavailableError("Publication bucket could not be reached") from error
        self._bucket_ready = True

    def _delete_immutable(self, digest: str) -> None:
        try:
            self._s3.delete_object(Bucket=self._bucket, Key=_object_key(digest))
        except ClientError as error:
            if _client_error_is_transient(error):
                raise PublicationUnavailableError(
                    "Publication object deletion is temporarily unavailable"
                ) from error
            raise PublicationPreparationError("Publication object deletion failed") from error
        except TRANSIENT_S3_ERRORS as error:
            raise PublicationUnavailableError(
                "Publication object deletion is temporarily unavailable"
            ) from error

    def _put_immutable(
        self,
        digest: str,
        content: bytes,
        *,
        media_type: str,
        staging_authority: StagingAuthority | None,
    ) -> None:
        try:
            with _staging_authority(staging_authority):
                self._s3.put_object(
                    Bucket=self._bucket,
                    Key=_object_key(digest),
                    Body=content,
                    ContentLength=len(content),
                    ContentType=media_type,
                    IfNoneMatch="*",
                    Metadata={"sha256": digest},
                )
        except ClientError as error:
            if _error_code(error) not in {
                "409",
                "412",
                "ConditionalRequestConflict",
                "PreconditionFailed",
            }:
                if _client_error_is_transient(error):
                    raise PublicationUnavailableError(
                        "Publication object upload is temporarily unavailable"
                    ) from error
                raise PublicationPreparationError("Publication object upload failed") from error
        except TRANSIENT_S3_ERRORS as error:
            raise PublicationUnavailableError(
                "Publication object upload is temporarily unavailable"
            ) from error
        self._verify_streaming(
            digest,
            len(content),
            staging_authority=staging_authority,
        )

    def _put_immutable_file(
        self,
        digest: str,
        path: Path,
        *,
        byte_size: int,
        media_type: str,
        staging_authority: StagingAuthority | None,
    ) -> None:
        try:
            with path.open("rb") as content_file, _staging_authority(staging_authority):
                self._s3.put_object(
                    Bucket=self._bucket,
                    Key=_object_key(digest),
                    Body=content_file,
                    ContentLength=byte_size,
                    ContentType=media_type,
                    IfNoneMatch="*",
                    Metadata={"sha256": digest},
                )
        except ClientError as error:
            if _error_code(error) not in {
                "409",
                "412",
                "ConditionalRequestConflict",
                "PreconditionFailed",
            }:
                if _client_error_is_transient(error):
                    raise PublicationUnavailableError(
                        "Publication object upload is temporarily unavailable"
                    ) from error
                raise PublicationPreparationError("Publication object upload failed") from error
        except TRANSIENT_S3_ERRORS as error:
            raise PublicationUnavailableError(
                "Publication object upload is temporarily unavailable"
            ) from error
        except OSError as error:
            raise PublicationPreparationError("staged file could not be read") from error
        self._verify_streaming(
            digest,
            byte_size,
            staging_authority=staging_authority,
        )

    def _verify_streaming(
        self,
        digest: str,
        expected_bytes: int,
        *,
        staging_authority: StagingAuthority | None = None,
    ) -> None:
        observed_bytes, observed_digest = self._stream_object(
            digest,
            staging_authority=staging_authority,
        )
        if observed_bytes != expected_bytes:
            raise PublicationVerificationError("Publication object length is invalid")
        if observed_digest != digest:
            raise PublicationVerificationError("Publication object checksum is invalid")

    def _materialize_verified(
        self,
        digest: str,
        expected_bytes: int,
        partial: Path,
        destination: Path,
        *,
        staging_authority: StagingAuthority | None,
    ) -> None:
        try:
            observed_bytes, observed_digest = self._stream_object(
                digest,
                destination=partial,
                staging_authority=staging_authority,
            )
            if observed_bytes != expected_bytes:
                raise PublicationVerificationError("Publication object length is invalid")
            if observed_digest != digest:
                raise PublicationVerificationError("Publication object checksum is invalid")
            os.replace(partial, destination)
        except Exception:
            partial.unlink(missing_ok=True)
            raise

    def _stream_object(
        self,
        digest: str,
        *,
        destination: Path | None = None,
        staging_authority: StagingAuthority | None = None,
    ) -> tuple[int, str]:
        last_transient_error: Exception | None = None
        for _attempt in range(OBJECT_READ_ATTEMPTS):
            body = None
            target = None
            attempt_failed_transiently = False
            try:
                if destination is not None:
                    target = destination.open("wb")
                with _staging_authority(staging_authority):
                    body = self._s3.get_object(
                        Bucket=self._bucket,
                        Key=_object_key(digest),
                    )["Body"]
                    checksum = hashlib.sha256()
                    byte_size = 0
                    while chunk := body.read(OBJECT_STREAM_CHUNK_BYTES):
                        checksum.update(chunk)
                        byte_size += len(chunk)
                        if target is not None:
                            target.write(chunk)
                    if target is not None:
                        target.flush()
                        os.fsync(target.fileno())
                    return byte_size, checksum.hexdigest()
            except ClientError as error:
                if not _client_error_is_transient(error):
                    self._require_staging_session()
                    raise PublicationVerificationError("Publication object is missing") from error
                last_transient_error = error
                attempt_failed_transiently = True
            except TRANSIENT_S3_ERRORS as error:
                last_transient_error = error
                attempt_failed_transiently = True
            finally:
                if body is not None:
                    body.close()
                if target is not None:
                    target.close()
                if destination is not None and attempt_failed_transiently:
                    destination.unlink(missing_ok=True)
        raise PublicationUnavailableError(
            "Publication object read is temporarily unavailable"
        ) from last_transient_error

    def _read_verified(
        self,
        digest: str,
        expected_bytes: int,
        *,
        staging_authority: StagingAuthority | None = None,
    ) -> bytes:
        content = self._read_object_bytes(
            digest,
            unavailable_message="Publication object read is temporarily unavailable",
            missing_message="Publication object is missing",
            staging_authority=staging_authority,
        )
        if len(content) != expected_bytes:
            raise PublicationVerificationError("Publication object length is invalid")
        if hashlib.sha256(content).hexdigest() != digest:
            raise PublicationVerificationError("Publication object checksum is invalid")
        return content

    def _read_object_bytes(
        self,
        digest: str,
        *,
        unavailable_message: str,
        missing_message: str,
        staging_authority: StagingAuthority | None = None,
    ) -> bytes:
        last_transient_error: Exception | None = None
        for _attempt in range(OBJECT_READ_ATTEMPTS):
            try:
                with _staging_authority(staging_authority):
                    body = self._s3.get_object(
                        Bucket=self._bucket,
                        Key=_object_key(digest),
                    )["Body"]
                    try:
                        return bytes(body.read())
                    finally:
                        body.close()
            except ClientError as error:
                if not _client_error_is_transient(error):
                    raise PublicationVerificationError(missing_message) from error
                last_transient_error = error
            except TRANSIENT_S3_ERRORS as error:
                last_transient_error = error
        raise PublicationUnavailableError(unavailable_message) from last_transient_error


def _serialize_payload(
    payload: PublicationPayload,
) -> tuple[bytes, str, dict[str, object]]:
    if isinstance(payload, CompressedJsonPayload):
        try:
            raw = canonical_json_bytes(payload.value)
            content = compressed_json_bytes(payload.value)
        except (TypeError, ValueError) as error:
            raise PublicationPreparationError("Compressed JSON payload is invalid") from error
        return content, "application/gzip", {
            "format": "canonical-json-gzip", "version": 1, "uncompressed_bytes": len(raw),
        }
    if isinstance(payload, JsonPayload):
        try:
            content = canonical_json_bytes(payload.value)
        except (TypeError, ValueError) as error:
            raise PublicationPreparationError("JSON payload is not canonicalizable") from error
        return content, "application/json", {"format": "canonical-json", "version": 1}
    if isinstance(payload, ParquetRowsPayload):
        try:
            content = parquet_bytes(payload.rows, payload.contract)
        except (ArrowException, ParquetContractError, TypeError, OverflowError) as error:
            raise PublicationPreparationError("Parquet payload violates its contract") from error
        return (
            content,
            "application/vnd.apache.parquet",
            {"format": "canonical-parquet", "writer_contract": payload.contract.descriptor()},
        )
    raise PublicationPreparationError("unsupported Publication payload type")


def _file_size_and_sha256(path: Path) -> tuple[int, str]:
    checksum = hashlib.sha256()
    byte_size = 0
    with path.open("rb") as source:
        while chunk := source.read(OBJECT_STREAM_CHUNK_BYTES):
            checksum.update(chunk)
            byte_size += len(chunk)
    return byte_size, checksum.hexdigest()


def _canonical_json_value(value: object, *, subject: str) -> object:
    try:
        return json.loads(canonical_json_bytes(value))
    except (TypeError, ValueError) as error:
        raise PublicationPreparationError(f"{subject} is not canonicalizable JSON") from error


def _require_identifier(value: str, *, subject: str) -> None:
    if not isinstance(value, str) or IDENTIFIER_PATTERN.fullmatch(value) is None:
        raise PublicationPreparationError(f"{subject} must be a stable identifier")


def _object_key(digest: str) -> str:
    return f"publication/v1/sha256/{digest[:2]}/{digest}"


def _digest_from_object_key(key: str) -> str | None:
    parts = key.split("/")
    if len(parts) != 5 or parts[:3] != ["publication", "v1", "sha256"]:
        return None
    digest = parts[4]
    if parts[3] != digest[:2]:
        return None
    if len(digest) != 64 or any(character not in "0123456789abcdef" for character in digest):
        return None
    return digest


def _load_manifest(payload: bytes, expected_sha256: str) -> dict[str, Any]:
    if hashlib.sha256(payload).hexdigest() != expected_sha256:
        raise PublicationVerificationError("Publication manifest checksum is invalid")
    try:
        value = json.loads(payload)
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        raise PublicationVerificationError("Publication manifest is invalid JSON") from error
    if not isinstance(value, dict) or canonical_json_bytes(value) != payload:
        raise PublicationVerificationError("Publication manifest is not canonical")
    if value.get("schema_version") != MANIFEST_SCHEMA_VERSION:
        raise PublicationVerificationError("Publication manifest schema is unsupported")
    if not isinstance(value.get("kind"), str) or "provenance" not in value:
        raise PublicationVerificationError("Publication manifest is incomplete")
    return value


def _manifest_descriptors(manifest):
    return {
        name: (digest, size, media, encoding)
        for name, digest, size, media, encoding in map(
            _object_descriptor, _manifest_objects(manifest),
        )
    }


def _manifest_objects(manifest: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    objects = manifest.get("objects")
    if not isinstance(objects, list) or not objects:
        raise PublicationVerificationError("Publication manifest objects are invalid")
    if not all(isinstance(item, dict) for item in objects):
        raise PublicationVerificationError("Publication manifest object is invalid")
    return objects


def _object_descriptor(
    item: Mapping[str, Any],
) -> tuple[str, str, int, str, Mapping[str, object]]:
    if set(item) != {"bytes", "media_type", "name", "serialization", "sha256"}:
        raise PublicationVerificationError("Publication object descriptor is malformed")
    name = item["name"]
    digest = item["sha256"]
    expected_bytes = item["bytes"]
    media_type = item["media_type"]
    serialization = item["serialization"]
    if (
        not isinstance(name, str)
        or not isinstance(digest, str)
        or len(digest) != 64
        or any(character not in "0123456789abcdef" for character in digest)
        or isinstance(expected_bytes, bool)
        or not isinstance(expected_bytes, int)
        or expected_bytes < 0
        or not isinstance(media_type, str)
        or not isinstance(serialization, dict)
    ):
        raise PublicationVerificationError("Publication object descriptor is invalid")
    return name, digest, expected_bytes, media_type, serialization


def _error_code(error: ClientError) -> str:
    return str(error.response.get("Error", {}).get("Code", ""))


def _client_error_is_transient(error: ClientError) -> bool:
    status = error.response.get("ResponseMetadata", {}).get("HTTPStatusCode")
    return (
        isinstance(status, int)
        and status >= 500
        or _error_code(error)
        in {
            "500",
            "502",
            "503",
            "504",
            "InternalError",
            "RequestTimeout",
            "ServiceUnavailable",
            "SlowDown",
        }
    )


def decode_compressed_json(payload: VerifiedPayload) -> object:
    descriptor = payload.serialization
    if (
        payload.media_type != "application/gzip"
        or set(descriptor) != {"format", "version", "uncompressed_bytes"}
        or descriptor["format"] != "canonical-json-gzip"
        or type(descriptor["version"]) is not int
        or descriptor["version"] != 1
    ):
        raise PublicationVerificationError("Compressed JSON encoding is invalid")
    try:
        return read_compressed_json_bytes(payload.content, descriptor["uncompressed_bytes"])
    except (TypeError, ValueError) as error:
        raise PublicationVerificationError("Compressed JSON payload is invalid") from error
