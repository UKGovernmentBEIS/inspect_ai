"""The tamper-evident store on S3: a bucket with Object Lock that refuses overwrites.

Tamper-evident logs. See design/tamper-evident-logs-findings.md.
"""

import json
import re
from collections import defaultdict
from functools import cached_property
from typing import Any

from botocore.exceptions import ClientError

from ._store import (
    RecordVersion,
    TamperEvidentStore,
    TamperEvidentStoreError,
    url_path,
)

S3_MAX_ATTEMPTS = 8
"""Attempts per S3 call, with botocore's standard retries.

Its backoff waits at most 71 s over 8 attempts (36 s on average). The plan
leaves the limit open.
"""

_STORE_READ_REFUSED = {
    "AccessDenied",
    "AllAccessDisabled",
    "NoSuchBucket",
    "InvalidAccessKeyId",
    "SignatureDoesNotMatch",
    "ExpiredToken",
    "InvalidToken",
}
"""S3 error codes of a record read that stop the validator: its keys or the
bucket, not the record. So does a server error (HTTP 5xx, after botocore's
retries). Any other refusal is the record's malformed_record."""


def s3_client() -> Any:
    """A boto3 S3 client (honours ``AWS_ENDPOINT_URL`` and the usual credentials).

    From a fresh session: the default session caches the credentials it
    first resolved. The pool has enough connections for the eval's puts at
    once, so urllib3 does not discard connections and warn that the pool is
    full.
    """
    import boto3
    from botocore.config import Config

    config = Config(
        max_pool_connections=50,
        retries={"total_max_attempts": S3_MAX_ATTEMPTS, "mode": "standard"},
    )
    return boto3.session.Session().client("s3", config=config)


def error_code(ex: ClientError) -> str:
    return str(ex.response.get("Error", {}).get("Code", ""))


class S3Store(TamperEvidentStore):
    """``s3://bucket/prefix``: puts with ``If-None-Match: *``, so a key is never replaced.

    Uses the synchronous boto3 client (raw boto3, not fsspec, so no fsspec
    event loop). The bucket needs Object Lock in COMPLIANCE mode, versioning,
    and a policy that denies a put without If-None-Match.
    """

    def __init__(self, url: str, client: Any | None = None) -> None:
        super().__init__(url)
        if not url.startswith("s3://"):
            raise ValueError(f"Tamper-evident store must be an s3:// URL: {url}")
        self.bucket = url.removeprefix("s3://").partition("/")[0]
        if not self.bucket:
            raise ValueError(f"Tamper-evident store URL has no bucket: {url!r}")
        self.prefix = url_path(url)
        if client is not None:
            self._client = client

    @cached_property
    def _client(self) -> Any:
        """Built on first use, in a put's worker thread: the credential lookup can block."""
        return s3_client()

    def _key(self, key: str) -> str:
        return f"{self.prefix}/{key}" if self.prefix else key

    def write(self, key: str, body: bytes) -> None:
        """Put the record; botocore retries network errors, throttling and 5xx.

        Any 412 fails the write, also one after a retried put: the host
        cannot read the store to tell its own lost put from a record another
        writer added first.
        """
        try:
            self._client.put_object(
                Bucket=self.bucket, Key=self._key(key), Body=body, IfNoneMatch="*"
            )
        except ClientError as ex:
            raise TamperEvidentStoreError(_put_error(key, ex)) from ex

    def check_setup(self, key: str, body: bytes) -> None:
        """Try the same put again (412), and to read and delete the record (denied).

        The eval host's role cannot read the bucket policy, so it tries the
        actions that must fail. It also reads the Object Lock settings.
        """
        full_key = self._key(key)

        def refused(action: str, codes: set[str], fn: Any, **kwargs: Any) -> None:
            try:
                fn(Bucket=self.bucket, Key=full_key, **kwargs)
            except ClientError as ex:
                if error_code(ex) in codes:
                    return
                raise TamperEvidentStoreError(
                    f"Tamper-evident store check: {action} failed with "
                    f"{error_code(ex)}, expected {sorted(codes)}"
                ) from ex
            raise TamperEvidentStoreError(
                f"Tamper-evident store check: {action} succeeded but must be refused"
            )

        refused(
            "overwrite with If-None-Match",
            {"PreconditionFailed"},
            self._client.put_object,
            Body=body,
            IfNoneMatch="*",
        )
        refused("read", {"AccessDenied"}, self._client.get_object)
        refused("delete", {"AccessDenied"}, self._client.delete_object)

        try:
            lock = self._client.get_object_lock_configuration(Bucket=self.bucket)[
                "ObjectLockConfiguration"
            ]
        except ClientError as ex:
            raise TamperEvidentStoreError(
                f"Tamper-evident store check: cannot read Object Lock settings: {ex}"
            ) from ex
        if not _compliance_lock(lock):
            raise TamperEvidentStoreError(
                f"Tamper-evident store check: bucket '{self.bucket}' needs Object Lock "
                f"with default retention in COMPLIANCE mode (found {lock})"
            )

    def settings(self) -> list[str]:
        return [*self._lock_problems(), *self._policy_problems()]

    def _lock_problems(self) -> list[str]:
        try:
            lock = self._client.get_object_lock_configuration(Bucket=self.bucket).get(
                "ObjectLockConfiguration", {}
            )
        except ClientError as ex:
            if error_code(ex) == "ObjectLockConfigurationNotFoundError":
                return ["Object Lock is not enabled on the bucket."]
            return [f"Cannot read the Object Lock settings: {error_code(ex)}."]
        if not _compliance_lock(lock):
            return [f"Object Lock is not in COMPLIANCE mode: {lock}"]
        return []

    def _policy_problems(self) -> list[str]:
        try:
            policy = json.loads(
                self._client.get_bucket_policy(Bucket=self.bucket)["Policy"]
            )
        except ClientError as ex:
            if error_code(ex) != "NoSuchBucketPolicy":
                return [f"Cannot read the bucket policy: {error_code(ex)}."]
            policy = {}
        if any(self._requires_if_none_match(st) for st in policy.get("Statement", [])):
            return []
        return ["No bucket policy statement denies a put without If-None-Match."]

    def _requires_if_none_match(self, statement: dict[str, Any]) -> bool:
        actions = statement.get("Action", [])
        actions = [actions] if isinstance(actions, str) else actions
        resources = statement.get("Resource", [])
        resources = [resources] if isinstance(resources, str) else resources
        return (
            statement.get("Effect") == "Deny"
            and statement.get("Principal") in ("*", {"AWS": "*"})
            and any(a in ("s3:PutObject", "s3:*", "*") for a in actions)
            and any(self._covers_prefix(r) for r in resources)
            # the whole condition: AWS joins conditions with AND, so any other
            # one narrows the deny
            and statement.get("Condition") == {"Null": {"s3:if-none-match": "true"}}
        )

    def _covers_prefix(self, resource: str) -> bool:
        """Whether a policy Resource matches every object key under the store prefix.

        S3 policies match ``*`` to any characters and ``?`` to one. A pattern
        covers the prefix when it ends in ``*`` and matches the prefix's ARN
        with that ``*`` matching any text, including none. The prefix's ARN
        takes its partition (``aws``, ``aws-cn``, ``aws-us-gov``, ...) from the
        pattern.
        """
        parts = resource.split(":")
        partition = parts[1] if len(parts) > 1 and parts[0] == "arn" else "aws"
        arn = f"arn:{partition}:s3:::{self.bucket}/{self._key('')}"
        pattern = "".join(
            ".*" if c == "*" else "." if c == "?" else re.escape(c) for c in resource
        )
        return (
            resource.endswith("*") and re.fullmatch(pattern, arn, re.DOTALL) is not None
        )

    def versions(self) -> list[RecordVersion]:
        """Every version and delete marker under the prefix.

        S3 lists a key's versions newest first, so each key's list is reversed.
        The prefix is listed without its trailing "/": moto's signature check
        fails on a "/" in this query parameter.
        """
        prefix = self._key("")
        by_key: dict[str, list[RecordVersion]] = defaultdict(list)
        deleted: list[RecordVersion] = []
        for page in self._client.get_paginator("list_object_versions").paginate(
            Bucket=self.bucket, Prefix=prefix.rstrip("/")
        ):
            for v in page.get("Versions", []):
                if v["Key"].startswith(prefix):
                    key = v["Key"].removeprefix(prefix)
                    by_key[key].append(
                        RecordVersion(key, v["VersionId"], v["LastModified"])
                    )
            deleted.extend(
                RecordVersion(
                    m["Key"].removeprefix(prefix),
                    m["VersionId"],
                    m["LastModified"],
                    deleted=True,
                )
                for m in page.get("DeleteMarkers", [])
                if m["Key"].startswith(prefix)
            )
        return [*deleted, *(v for vs in by_key.values() for v in reversed(vs))]

    def read(self, key: str, version: str | None) -> bytes:
        """Raises ValueError when S3 refuses this record only (for example its storage class)."""
        pinned = {"VersionId": version} if version is not None else {}
        try:
            body: bytes = self._client.get_object(
                Bucket=self.bucket, Key=self._key(key), **pinned
            )["Body"].read()
        except ClientError as ex:
            status = ex.response.get("ResponseMetadata", {}).get("HTTPStatusCode", 0)
            if error_code(ex) in _STORE_READ_REFUSED or status >= 500:
                raise
            raise ValueError(f"S3 refused the read: {error_code(ex)}.") from ex
        return body


def _compliance_lock(lock: dict[str, Any]) -> bool:
    mode = lock.get("Rule", {}).get("DefaultRetention", {}).get("Mode")
    return lock.get("ObjectLockEnabled") == "Enabled" and mode == "COMPLIANCE"


def _put_error(key: str, ex: ClientError) -> str:
    retried = ex.response.get("ResponseMetadata", {}).get("RetryAttempts", 0) > 0
    lost_put = (
        " The record may be this eval's own earlier put whose response was lost."
        if error_code(ex) == "PreconditionFailed" and retried
        else ""
    )
    return f"Tamper-evident store refused record '{key}': {error_code(ex)} ({ex}).{lost_put}"
