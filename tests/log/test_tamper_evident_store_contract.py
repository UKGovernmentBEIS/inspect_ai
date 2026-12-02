"""The contract every tamper-evident store provider meets, run on each provider's emulator.

A new provider adds a ``Backend`` and a value of the ``backend`` fixture.
Emulators cannot prove the WORM property (moto, for example, does not
evaluate the ``s3:if-none-match`` condition), so each provider also needs a
run against the real service before it ships.
"""

import json
import re
import uuid
from collections.abc import Iterator
from contextlib import AbstractContextManager, contextmanager
from dataclasses import replace
from pathlib import Path
from typing import Any, Literal, Protocol

import anyio
import boto3
import pytest
from botocore.exceptions import ClientError
from test_helpers.tamper_evident_moto import (
    BUCKET,
    IF_NONE_MATCH_CONDITION,
    NO_LOCK_BUCKET,
    PAGED_BUCKET_PREFIX,
    REGION,
    Keys,
    MotoStore,
    moto_tamper_evident_store,
)

from inspect_ai import Task, eval
from inspect_ai.dataset import Sample
from inspect_ai.log._tamper_evident._s3 import S3Store
from inspect_ai.log._tamper_evident._store import (
    RecordVersion,
    TamperEvidentStore,
    TamperEvidentStoreError,
    put,
    put_start_and_check,
    store_from_url,
)
from inspect_ai.log._tamper_evident._validate import validate_store
from inspect_ai.scorer import includes

HostProblem = Literal["can_read", "can_delete", "no_lock"]
SettingsProblem = Literal["no_lock", "unreadable", "narrowed"]


class Backend(Protocol):
    """One provider on its emulator, at a location of the test's own."""

    url: str

    def host(self, url: str | None = None) -> TamperEvidentStore:
        """A store with the eval host's credentials (default: at ``url``)."""
        ...

    def validator(self, url: str | None = None) -> TamperEvidentStore:
        """A store with the validator's credentials (default: at ``url``)."""
        ...

    def host_env(self) -> dict[str, str]:
        """The environment for an eval that writes as the eval host."""
        ...

    def configured(self) -> AbstractContextManager[None]:
        """The settings the validator checks, in place."""
        ...

    def wrong_host(self, problem: HostProblem) -> TamperEvidentStore:
        """A host store whose start check must fail."""
        ...

    def wrong_settings(
        self, problem: SettingsProblem
    ) -> AbstractContextManager[tuple[TamperEvidentStore, str]]:
        """A validator store whose settings must have one message, and a regex it matches."""
        ...

    def overwrite(self, key: str, body: bytes) -> None:
        """Replace a record with the admin's credentials."""
        ...

    def delete(self, key: str) -> None:
        """Delete a record with the admin's credentials."""
        ...

    def paged(self) -> "Backend":
        """A backend at an empty location whose validator lists one entry per page."""
        ...

    def refused_validator(
        self, scope: Literal["record", "store"]
    ) -> TamperEvidentStore:
        """A validator store whose reads are refused for one record, or for the store."""
        ...

    def offline(self) -> AbstractContextManager[None]:
        """Any connection to the provider's service fails."""
        ...


# ------------------------------------------------------------------ S3


class _Paged:
    """A boto3 client whose paginators fetch one entry per page."""

    def __init__(self, client: Any) -> None:
        self._client = client

    def __getattr__(self, name: str) -> Any:
        return getattr(self._client, name)

    def get_paginator(self, name: str) -> Any:
        paginator = self._client.get_paginator(name)

        class OnePerPage:
            def paginate(self, **kwargs: Any) -> Any:
                return paginator.paginate(**kwargs, PaginationConfig={"PageSize": 1})

        return OnePerPage()


class _Refused:
    """A boto3 client that refuses ``operation`` with ``code``."""

    def __init__(self, client: Any, operation: str, code: str) -> None:
        self._client = client
        self._operation = operation
        self._code = code

    def __getattr__(self, name: str) -> Any:
        if name != self._operation:
            return getattr(self._client, name)

        def refuse(**kwargs: Any) -> Any:
            raise ClientError({"Error": {"Code": self._code}}, self._operation)

        return refuse


class S3Backend:
    def __init__(
        self,
        moto: MotoStore,
        monkeypatch: pytest.MonkeyPatch,
        url: str | None = None,
        paged: bool = False,
    ) -> None:
        self.moto = moto
        self.url = url or f"s3://{BUCKET}/{uuid.uuid4().hex}"
        self._monkeypatch = monkeypatch
        self._paged = paged

    def _at(self, url: str | None) -> MotoStore:
        return replace(self.moto, url=url or self.url)

    def host(self, url: str | None = None) -> TamperEvidentStore:
        return S3Store(url or self.url, self.moto.client(self.moto.evalhost))

    def validator(self, url: str | None = None) -> TamperEvidentStore:
        client = self.moto.client(self.moto.validator)
        return S3Store(url or self.url, _Paged(client) if self._paged else client)

    def host_env(self) -> dict[str, str]:
        return self.moto.env(self.moto.evalhost)

    def configured(self) -> AbstractContextManager[None]:
        # moto refuses every put while the policy is in place
        return self._at(None)._policy_in_place()

    def wrong_host(self, problem: HostProblem) -> TamperEvidentStore:
        if problem == "no_lock":
            return self.host(f"s3://{NO_LOCK_BUCKET}/{uuid.uuid4().hex}")
        action = {"can_read": "s3:GetObject", "can_delete": "s3:DeleteObject"}
        keys = self._user(["s3:PutObject", action[problem]])
        return S3Store(self.url, self.moto.client(keys))

    def _user(self, actions: list[str]) -> Keys:
        """A new user with ``actions`` on the bucket's objects, and its lock read."""
        iam = boto3.client(
            "iam",
            endpoint_url=self.moto.endpoint,
            region_name=REGION,
            aws_access_key_id=self.moto.admin.access_key_id,
            aws_secret_access_key=self.moto.admin.secret_access_key,
        )
        name = f"host-{uuid.uuid4().hex[:8]}"
        iam.create_user(UserName=name)
        iam.put_user_policy(
            UserName=name,
            PolicyName=name,
            PolicyDocument=_policy(
                {
                    "Effect": "Allow",
                    "Action": actions,
                    "Resource": f"arn:aws:s3:::{BUCKET}/*",
                },
                {
                    "Effect": "Allow",
                    "Action": ["s3:GetBucketObjectLockConfiguration", "s3:ListBucket"],
                    "Resource": f"arn:aws:s3:::{BUCKET}",
                },
            ),
        )
        key = iam.create_access_key(UserName=name)["AccessKey"]
        return Keys(key["AccessKeyId"], key["SecretAccessKey"])

    @contextmanager
    def wrong_settings(
        self, problem: SettingsProblem
    ) -> Iterator[tuple[TamperEvidentStore, str]]:
        match problem:
            case "no_lock":
                url = f"s3://{NO_LOCK_BUCKET}/{uuid.uuid4().hex}"
                with self._at(url)._policy_in_place():
                    yield self.validator(url), "Object Lock is not enabled"
            case "unreadable":
                client = self.moto.client(self.moto.validator)
                with self.configured():
                    yield (
                        S3Store(
                            self.url,
                            _Refused(client, "get_bucket_policy", "AccessDenied"),
                        ),
                        "Cannot read the bucket policy: AccessDenied",
                    )
            case "narrowed":
                condition = {
                    **IF_NONE_MATCH_CONDITION,
                    "IpAddress": {"aws:SourceIp": "10.0.0.0/8"},
                }
                with self._at(None)._policy_in_place(condition=condition):
                    yield (
                        self.validator(),
                        "No bucket policy statement denies a put without If-None-Match",
                    )

    def _admin_key(self, key: str) -> dict[str, str]:
        store = S3Store(self.url)
        return {"Bucket": store.bucket, "Key": store._key(key)}

    def overwrite(self, key: str, body: bytes) -> None:
        self.moto.client(self.moto.admin).put_object(**self._admin_key(key), Body=body)

    def delete(self, key: str) -> None:
        self.moto.client(self.moto.admin).delete_object(**self._admin_key(key))

    def paged(self) -> Backend:
        # moto's signature check fails on a "/" in the listing's key marker,
        # so this lists the root of a bucket of its own
        bucket = f"{PAGED_BUCKET_PREFIX}{uuid.uuid4().hex}"
        admin = self.moto.client(self.moto.admin)
        admin.create_bucket(Bucket=bucket)
        admin.put_bucket_versioning(
            Bucket=bucket, VersioningConfiguration={"Status": "Enabled"}
        )
        return S3Backend(self.moto, self._monkeypatch, url=f"s3://{bucket}", paged=True)

    def refused_validator(
        self, scope: Literal["record", "store"]
    ) -> TamperEvidentStore:
        if scope == "store":
            bad = Keys(self.moto.validator.access_key_id, "wrong-secret")
            return S3Store(self.url, self.moto.client(bad))
        client = self.moto.client(self.moto.validator)
        return S3Store(self.url, _Refused(client, "get_object", "InvalidObjectState"))

    @contextmanager
    def offline(self) -> Iterator[None]:
        def no_client() -> Any:
            raise ConnectionError("offline")

        with self._monkeypatch.context() as m:
            m.setattr("inspect_ai.log._tamper_evident._s3.s3_client", no_client)
            yield


def _policy(*statements: dict[str, Any]) -> str:
    return json.dumps({"Version": "2012-10-17", "Statement": list(statements)})


# ------------------------------------------------------------- fixtures


@pytest.fixture(scope="module")
def moto() -> Iterator[MotoStore]:
    with moto_tamper_evident_store() as store:
        yield store


@pytest.fixture(params=["s3"])
def backend(
    request: pytest.FixtureRequest, moto: MotoStore, monkeypatch: pytest.MonkeyPatch
) -> Backend:
    match request.param:
        case "s3":
            return S3Backend(moto, monkeypatch)
    raise AssertionError(request.param)


def _live(versions: list[RecordVersion], key: str) -> list[RecordVersion]:
    return [v for v in versions if v.key == key and not v.deleted]


# ---------------------------------------------------------------- tests


async def test_write_then_read(backend: Backend) -> None:
    """A written record is listed with an arrival time, and reads back."""
    await put(backend.host(), "e/start", b"one")
    validator = backend.validator()
    (listed,) = validator.versions()
    assert listed.key == "e/start" and not listed.deleted
    assert listed.arrival is not None
    assert validator.read("e/start", listed.version) == b"one"
    assert validator.read("e/start", None) == b"one"


async def test_write_existing_key_fails(backend: Backend) -> None:
    host = backend.host()
    await put(host, "e/start", b"one")
    with pytest.raises(Exception):
        host.write("e/start", b"two")
    with pytest.raises(TamperEvidentStoreError):
        await put(host, "e/start", b"two")
    assert backend.validator().read("e/start", None) == b"one"


class _Failing(TamperEvidentStore):
    """A provider whose write and start check raise ``error``."""

    def __init__(self, error: Exception) -> None:
        super().__init__("fake://")
        self.error = error

    def write(self, key: str, body: bytes) -> None:
        raise self.error

    def check_setup(self, key: str, body: bytes) -> None:
        raise self.error

    def settings(self) -> list[str]:
        return []

    def versions(self) -> list[RecordVersion]:
        return []

    def read(self, key: str, version: str | None) -> bytes:
        return b""


async def test_put_fails_closed() -> None:
    """Any provider error becomes TamperEvidentStoreError; one already of that type keeps its message."""
    with pytest.raises(TamperEvidentStoreError, match="boom"):
        await put(_Failing(RuntimeError("boom")), "k", b"")
    with pytest.raises(TamperEvidentStoreError, match="^own message$"):
        await put(_Failing(TamperEvidentStoreError("own message")), "k", b"")

    class CheckFails(_Failing):
        def write(self, key: str, body: bytes) -> None:
            pass

    with pytest.raises(TamperEvidentStoreError, match="boom"):
        await put_start_and_check(CheckFails(RuntimeError("boom")), "k", b"")


async def test_check_setup_passes(backend: Backend) -> None:
    await put_start_and_check(backend.host(), "e/start", b"{}")


@pytest.mark.parametrize("problem", ["can_read", "can_delete", "no_lock"])
async def test_check_setup_fails(backend: Backend, problem: HostProblem) -> None:
    with pytest.raises(TamperEvidentStoreError):
        await put_start_and_check(backend.wrong_host(problem), "e/start", b"{}")


async def test_settings_pass(backend: Backend) -> None:
    with backend.configured():
        assert backend.validator().settings() == []


@pytest.mark.parametrize("problem", ["no_lock", "unreadable", "narrowed"])
def test_settings_report_problem(backend: Backend, problem: SettingsProblem) -> None:
    with backend.wrong_settings(problem) as (validator, message):
        (reported,) = validator.settings()
        assert re.search(message, reported), reported


async def test_admin_overwrite_and_delete_are_listed(backend: Backend) -> None:
    """An overwrite is a second version, oldest first; a delete is a deleted entry."""
    host = backend.host()
    await put(host, "e/start", b"first")
    await put(host, "e/closing", b"{}")
    backend.overwrite("e/start", b"second")
    backend.delete("e/closing")
    validator = backend.validator()
    listed = validator.versions()
    start = _live(listed, "e/start")
    assert [validator.read("e/start", v.version) for v in start] == [
        b"first",
        b"second",
    ]
    assert any(v.key == "e/closing" and v.deleted for v in listed)


async def test_earliest_and_current_across_pages(backend: Backend) -> None:
    """``read(key, versions[0].version)`` is the first body; ``read(key, None)`` the current one."""
    paged = backend.paged()
    await put(paged.host(), "start", b"first")
    paged.overwrite("start", b"second")
    paged.overwrite("start", b"third")
    validator = paged.validator()
    start = _live(validator.versions(), "start")
    assert len(start) == 3
    assert validator.read("start", start[0].version) == b"first"
    assert validator.read("start", None) == b"third"


async def test_sibling_prefix_not_listed(backend: Backend) -> None:
    """A store at ``.../evals`` does not list ``.../evalsx``."""
    await put(backend.host(), "e/start", b"{}")
    await put(backend.host(f"{backend.url}x"), "e/start", b"{}")
    assert [v.key for v in backend.validator().versions()] == ["e/start"]


async def test_read_errors(backend: Backend) -> None:
    """A refusal of one record is ValueError; a refusal of the store is another error."""
    await put(backend.host(), "e/start", b"{}")
    with pytest.raises(ValueError):
        backend.refused_validator("record").read("e/start", None)
    with pytest.raises(Exception) as raised:
        backend.refused_validator("store").read("e/start", None)
    assert not isinstance(raised.value, ValueError)


def test_store_from_url_refuses_empty_and_unknown() -> None:
    with pytest.raises(ValueError):
        store_from_url("")
    with pytest.raises(ValueError, match="'gopher://'"):
        store_from_url("gopher://host/prefix")


async def test_building_a_store_does_no_io(backend: Backend) -> None:
    with backend.offline():
        store = store_from_url(backend.url)
        with pytest.raises(TamperEvidentStoreError, match="offline"):
            await put(store, "e/start", b"{}")


async def test_puts_at_once_all_land(backend: Backend) -> None:
    host = backend.host()
    async with anyio.create_task_group() as tg:
        for i in range(20):
            tg.start_soon(put, host, f"e/s.1/1/{i}", b"{}")
    keys = {v.key for v in backend.validator().versions()}
    assert keys == {f"e/s.1/1/{i}" for i in range(20)}


def test_eval_validates(
    backend: Backend, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for key, value in backend.host_env().items():
        monkeypatch.setenv(key, value)
    log = eval(
        Task(dataset=[Sample(input="hi", target="Default")], scorer=includes()),
        model="mockllm/model",
        log_dir=str(tmp_path),
        display="none",
        tamper_evident_store=backend.url,
    )[0]
    assert log.status == "success", log.error
    with backend.configured():
        report = validate_store(backend.validator(), str(tmp_path))
    assert report.findings == []
    assert report.samples_compared == 1
