"""Store immutable report migration artifacts in R2."""

import base64
import hashlib

from botocore.exceptions import ClientError


def put_immutable(s3, bucket: str, key: str, body: bytes, digest: str) -> None:
    """R2 enforces the checksum on upload and create-only semantics on reuse."""

    def verify_existing(saved):
        if saved["ContentLength"] != len(body) or saved["Metadata"].get("sha256") != digest:
            raise ValueError("Conflicting immutable dataset file")

    # A new snapshot normally reuses most historical partitions. Avoid sending them again.
    if key.startswith("data/"):
        try:
            existing = s3.head_object(Bucket=bucket, Key=key)
        except ClientError as error:
            if error.response["ResponseMetadata"]["HTTPStatusCode"] != 404:
                raise
        else:
            verify_existing(existing)
            return
    try:
        s3.put_object(
            Bucket=bucket,
            Key=key,
            Body=body,
            Metadata={"sha256": digest},
            IfNoneMatch="*",
            ContentMD5=base64.b64encode(hashlib.md5(body, usedforsecurity=False).digest()).decode(
                "ascii"
            ),
        )
    except ClientError as error:
        if error.response["ResponseMetadata"]["HTTPStatusCode"] != 412:
            raise
        verify_existing(s3.head_object(Bucket=bucket, Key=key))
