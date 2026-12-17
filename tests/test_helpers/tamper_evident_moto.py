"""A local tamper-evident store on moto server, for tamper-evident logs.

Runs moto server in a subprocess with IAM enforcement on (moto reads
``INITIAL_NO_AUTH_ACTION_COUNT`` once per process, so it cannot share the
in-process server other tests use). Creates three users:

- ``admin``: everything; creates the bucket (Object Lock, COMPLIANCE), and
  a second bucket without Object Lock. Tests make more buckets named
  ``PAGED_BUCKET_PREFIX...``.
- ``evalhost``: ``s3:PutObject`` only, plus the Object Lock settings read.
  moto files ``GET ?object-lock`` under ``s3:ListBucket`` (real S3:
  ``s3:GetBucketObjectLockConfiguration``), so the user also gets
  ``s3:ListBucket`` here.
- ``checker``: read-only.

The bucket has no policy: moto does not evaluate the ``s3:if-none-match``
condition key, so a policy that denies a put without the header denies
every put.
"""

import json
import os
import socket
import subprocess
import sys
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, NamedTuple, Protocol, get_args

import boto3
import httpx

from inspect_ai.log._tamper_evident._s3 import S3Store
from inspect_ai.log._tamper_evident._tamper_check import (
    FindingKind,
    TamperCheckReport,
    tamper_check_store,
)

BUCKET = "tamper-evident-store"
NO_LOCK_BUCKET = f"{BUCKET}-no-lock"
"""A bucket made without Object Lock (the same users' access as ``BUCKET``)."""
PAGED_BUCKET_PREFIX = f"{BUCKET}-paged-"
"""Buckets a test makes for itself (the same users' access as ``BUCKET``)."""
REGION = "us-east-1"


_BUCKETS = (BUCKET, NO_LOCK_BUCKET, f"{PAGED_BUCKET_PREFIX}*")

# create_user, put_user_policy, create_access_key for `admin`
_UNAUTHENTICATED_ACTIONS = 3


@dataclass(frozen=True)
class Keys:
    access_key_id: str
    secret_access_key: str

    def env(self) -> dict[str, str]:
        return {
            "AWS_ACCESS_KEY_ID": self.access_key_id,
            "AWS_SECRET_ACCESS_KEY": self.secret_access_key,
        }


class CliResult(NamedTuple):
    """Exit code and output (stdout and stderr) of `inspect log tamper-check`."""

    command: list[str]
    exit_code: int
    output: str

    def findings(self) -> list[tuple[FindingKind, str]]:
        """(kind, rest of line) for each finding line."""
        kinds: tuple[FindingKind, ...] = get_args(FindingKind)
        return [
            (kind, rest)
            for kind, _, rest in (
                line.partition(" ") for line in self.output.splitlines()
            )
            if kind in kinds
        ]

    def kinds(self) -> set[str]:
        return {kind for kind, _ in self.findings()}

    def stopped(self) -> list[str]:
        """The key of each ``stopped`` line."""
        return self.listed("stopped")

    def not_logged(self) -> list[str]:
        """The key of each ``not_logged`` line."""
        return self.listed("not_logged")

    def listed(self, kind: str) -> list[str]:
        return [
            rest.partition(":")[0]
            for line_kind, _, rest in (
                line.partition(" ") for line in self.output.splitlines()
            )
            if line_kind == kind
        ]


class StoreUnderTest(Protocol):
    """A running tamper-evident store that tests of evals write to and check."""

    @property
    def url(self) -> str: ...

    def host_env(self) -> dict[str, str]:
        """The eval host's environment."""
        ...

    def checker_env(self) -> dict[str, str]:
        """The checker's environment."""
        ...

    def read(self, key: str) -> bytes:
        """A record's value, by its key under the store URL."""
        ...

    def tamper_check(self, log_dir: str | Path) -> TamperCheckReport:
        """Run the tamper check in process, as the checker."""
        ...

    def tamper_check_cli(self, log_dir: str | Path) -> CliResult:
        """Run `inspect log tamper-check` in a subprocess, as the checker."""
        ...


def tamper_check_cli(url: str, env: dict[str, str], log_dir: str | Path) -> CliResult:
    """Run `inspect log tamper-check LOG_DIR --store URL` in a subprocess, with ``env`` added."""
    command = [
        sys.executable,
        "-m",
        "inspect_ai",
        "log",
        "tamper-check",
        str(log_dir),
        "--store",
        url,
    ]
    result = subprocess.run(
        command,
        env={**os.environ, **env, "COLUMNS": "200"},
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        timeout=120,
    )
    return CliResult(command, result.returncode, result.stdout)


@dataclass(frozen=True)
class MotoStore:
    endpoint: str
    admin: Keys
    evalhost: Keys
    checker: Keys
    url: str = f"s3://{BUCKET}/evals"

    @property
    def bucket(self) -> str:
        return self.url.removeprefix("s3://").partition("/")[0]

    @property
    def prefix(self) -> str:
        return self.url.removeprefix("s3://").partition("/")[2]

    def client(self, keys: Keys) -> Any:
        return boto3.client(
            "s3",
            endpoint_url=self.endpoint,
            region_name=REGION,
            aws_access_key_id=keys.access_key_id,
            aws_secret_access_key=keys.secret_access_key,
        )

    def env(self, keys: Keys) -> dict[str, str]:
        return {
            "AWS_ENDPOINT_URL": self.endpoint,
            "AWS_DEFAULT_REGION": REGION,
            **keys.env(),
        }

    def tamper_check(self, log_dir: str | Path) -> TamperCheckReport:
        """Run the tamper check in process, with the checker's keys."""
        return tamper_check_store(
            S3Store(self.url, self.client(self.checker)), str(log_dir)
        )

    def host_env(self) -> dict[str, str]:
        return self.env(self.evalhost)

    def checker_env(self) -> dict[str, str]:
        return self.env(self.checker)

    def read(self, key: str) -> bytes:
        """A record's current value under the store prefix, with the admin's keys."""
        body: bytes = (
            self.client(self.admin)
            .get_object(Bucket=self.bucket, Key=f"{self.prefix}/{key}")["Body"]
            .read()
        )
        return body

    def tamper_check_cli(self, log_dir: str | Path) -> CliResult:
        """Run `inspect log tamper-check LOG_DIR --store URL` in a subprocess, with the checker's keys."""
        return tamper_check_cli(self.url, self.checker_env(), log_dir)

    def remove_version(self, key: str) -> None:
        """Delete the only version of a record for good (no delete marker).

        Real S3 refuses this under COMPLIANCE retention, for every user. moto
        lets the admin shorten the retention first, so the tests use it to show
        what the checker sees when a record is gone.
        """
        s3 = self.client(self.admin)
        full_key = f"{self.prefix}/{key}"
        (version,) = [
            v
            for v in s3.list_object_versions(Bucket=BUCKET, Prefix=self.prefix)[
                "Versions"
            ]
            if v["Key"] == full_key
        ]
        s3.put_object_retention(
            Bucket=BUCKET,
            Key=full_key,
            VersionId=version["VersionId"],
            Retention={
                "Mode": "COMPLIANCE",
                "RetainUntilDate": datetime(2020, 1, 1, tzinfo=timezone.utc),
            },
        )
        s3.delete_object(Bucket=BUCKET, Key=full_key, VersionId=version["VersionId"])


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _policy(*statements: dict[str, Any]) -> str:
    return json.dumps({"Version": "2012-10-17", "Statement": list(statements)})


@contextmanager
def moto_tamper_evident_store() -> Iterator[MotoStore]:
    port = _free_port()
    endpoint = f"http://127.0.0.1:{port}"
    server = subprocess.Popen(
        [sys.executable, "-m", "moto.server", "-p", str(port)],
        env={
            **os.environ,
            "INITIAL_NO_AUTH_ACTION_COUNT": str(_UNAUTHENTICATED_ACTIONS),
        },
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        deadline = time.monotonic() + 30
        while True:
            try:
                httpx.get(f"{endpoint}/moto-api/", timeout=1)
                break
            except httpx.TransportError:
                assert time.monotonic() < deadline, "moto server did not start"
                time.sleep(0.1)

        def iam(keys: Keys | None = None) -> Any:
            keys = keys or Keys("bootstrap", "bootstrap")
            return boto3.client(
                "iam",
                endpoint_url=endpoint,
                region_name=REGION,
                aws_access_key_id=keys.access_key_id,
                aws_secret_access_key=keys.secret_access_key,
            )

        def user(client: Any, name: str, policy: str) -> Keys:
            client.create_user(UserName=name)
            client.put_user_policy(
                UserName=name, PolicyName=name, PolicyDocument=policy
            )
            key = client.create_access_key(UserName=name)["AccessKey"]
            return Keys(key["AccessKeyId"], key["SecretAccessKey"])

        admin = user(
            iam(), "admin", _policy({"Effect": "Allow", "Action": "*", "Resource": "*"})
        )
        evalhost = user(
            iam(admin),
            "evalhost",
            _policy(
                {
                    "Effect": "Allow",
                    "Action": "s3:PutObject",
                    "Resource": [f"arn:aws:s3:::{b}/*" for b in _BUCKETS],
                },
                {
                    "Effect": "Allow",
                    "Action": ["s3:GetBucketObjectLockConfiguration", "s3:ListBucket"],
                    "Resource": [f"arn:aws:s3:::{b}" for b in _BUCKETS],
                },
            ),
        )
        checker = user(
            iam(admin),
            "checker",
            _policy(
                {
                    "Effect": "Allow",
                    "Action": ["s3:Get*", "s3:List*"],
                    "Resource": [
                        arn
                        for b in _BUCKETS
                        for arn in (f"arn:aws:s3:::{b}", f"arn:aws:s3:::{b}/*")
                    ],
                }
            ),
        )
        store = MotoStore(endpoint, admin, evalhost, checker)
        s3 = store.client(admin)
        s3.create_bucket(Bucket=BUCKET, ObjectLockEnabledForBucket=True)
        s3.put_object_lock_configuration(
            Bucket=BUCKET,
            ObjectLockConfiguration={
                "ObjectLockEnabled": "Enabled",
                "Rule": {"DefaultRetention": {"Mode": "COMPLIANCE", "Days": 1}},
            },
        )
        s3.create_bucket(Bucket=NO_LOCK_BUCKET)
        s3.put_bucket_versioning(
            Bucket=NO_LOCK_BUCKET, VersioningConfiguration={"Status": "Enabled"}
        )
        yield store
    finally:
        server.terminate()
        try:
            server.wait(timeout=10)
        except subprocess.TimeoutExpired:
            # under CI load the server can be slow to exit
            server.kill()
            server.wait()
