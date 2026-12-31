"""The HTTP tamper-evident store: the folder server and the client's own behaviour.

What every provider meets is in ``test_tamper_evident_store_contract.py``.
"""

import difflib
import json
import os
import random
import ssl
import subprocess
import sys
import threading
import time
import traceback
import tracemalloc
from collections.abc import Callable, Iterator
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Literal, NamedTuple

import fastapi
import httpx
import pytest
from click.testing import CliRunner
from fastapi.testclient import TestClient
from jsonschema import Draft202012Validator
from openapi_spec_validator import validate
from packaging.version import Version
from starlette.types import Message, Scope
from test_helpers.tamper_evident_http import (
    APPEND_TOKEN,
    BOTH_TOKEN,
    READ_TOKEN,
    STORE,
    TOKENS,
    _free_port,
    http_tamper_evident_server,
)

from inspect_ai._cli.log import log_command
from inspect_ai.log._tamper_evident._http import (
    TOKEN_ENV,
    HttpStore,
    _is_cert_failure,
    http_client,
)
from inspect_ai.log._tamper_evident._server import Backend, Entry, Token, create_app
from inspect_ai.log._tamper_evident._server._backend import make_dirs_durable
from inspect_ai.log._tamper_evident._server._serve import prepare_root
from inspect_ai.log._tamper_evident._store import (
    TamperEvidentStoreError,
    put,
    sample_key_part,
    store_from_url,
)

# ----------------------------------------------------------------- server


@pytest.fixture
def root(tmp_path: Path) -> Path:
    return tmp_path / "root"


@pytest.fixture
def endpoint(root: Path) -> Iterator[str]:
    with http_tamper_evident_server(root) as url:
        yield url


def _records(endpoint: str, store: str = STORE) -> str:
    return f"{endpoint}/v1/stores/{store}/records"


def _auth(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def test_concurrent_creates_of_one_key_give_one_201(endpoint: str, root: Path) -> None:
    statuses: dict[int, int] = {}

    def create(i: int) -> None:
        statuses[i] = httpx.put(
            _records(endpoint),
            params={"key": "e/new/start"},
            content=f"{i}".encode(),
            headers=_auth(APPEND_TOKEN),
        ).status_code

    threads = [threading.Thread(target=create, args=(i,)) for i in range(20)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    (winner,) = [i for i, status in statuses.items() if status == 201]
    assert sorted(statuses.values()) == [201] + [409] * 19
    assert (
        HttpStore(f"{endpoint}/{STORE}", READ_TOKEN).read("e/new/start", None)
        == f"{winner}".encode()
    )
    assert list((root / "tmp").iterdir()) == []


@pytest.mark.parametrize("sample_id", [".hidden", "..", "%41", "/a/b", "é中", "a.b"])
async def test_sample_id_round_trips(endpoint: str, sample_id: str) -> None:
    key = f"e/{sample_key_part(sample_id, 1)}/1/1"
    await put(HttpStore(f"{endpoint}/{STORE}", APPEND_TOKEN), key, b"body")
    checker = HttpStore(f"{endpoint}/{STORE}", READ_TOKEN)
    assert [v.key for v in checker.versions()] == [key]
    assert checker.read(key, None) == b"body"


@pytest.mark.parametrize(
    "key",
    ["", "e/./x", "e/../x", "../x", "..", "e//x", "e/x/", "e/a b", "e/a\\b", "e/x\n"],
)
def test_bad_key_refused(endpoint: str, root: Path, key: str) -> None:
    for method, token in [("PUT", APPEND_TOKEN), ("GET", READ_TOKEN)]:
        r = httpx.request(
            method, _records(endpoint), params={"key": key}, headers=_auth(token)
        )
        assert r.status_code == 400, (method, r.text)
    assert list((root / "stores" / STORE).iterdir()) == []


def test_key_deeper_than_inspects_refused(endpoint: str, root: Path) -> None:
    """Inspect's deepest keys have four segments; a fifth would only make folders."""
    store = HttpStore(f"{endpoint}/{STORE}", APPEND_TOKEN)
    store.write("rescores/e/r/s0.1", b"x")
    r = httpx.put(
        _records(endpoint),
        params={"key": "a/b/c/d/e"},
        content=b"x",
        headers=_auth(APPEND_TOKEN),
    )
    assert r.status_code == 400
    assert not (root / "stores" / STORE / "a").exists()
    checker = HttpStore(f"{endpoint}/{STORE}", READ_TOKEN)
    assert [v.key for v in checker.versions()] == ["rescores/e/r/s0.1"]


def test_key_segment_over_255_refused(endpoint: str, root: Path) -> None:
    """A 400, which the client does not retry, not a filesystem error."""
    with pytest.raises(TamperEvidentStoreError, match="HTTP 400"):
        HttpStore(f"{endpoint}/{STORE}", APPEND_TOKEN).write(f"e/{'x' * 300}", b"{}")
    assert list((root / "tmp").iterdir()) == []


def test_oversize_body_refused(tmp_path: Path) -> None:
    root = tmp_path / "root"
    with http_tamper_evident_server(root, max_record_bytes=10) as endpoint:

        def chunks() -> Iterator[bytes]:
            yield b"x" * 8
            yield b"x" * 8

        streamed = httpx.put(
            _records(endpoint),
            params={"key": "e/streamed"},
            content=chunks(),
            headers=_auth(APPEND_TOKEN),
        )
        declared = httpx.put(
            _records(endpoint),
            params={"key": "e/declared"},
            content=b"x" * 11,
            headers=_auth(APPEND_TOKEN),
        )
        at_cap = httpx.put(
            _records(endpoint),
            params={"key": "e/at-cap"},
            content=b"x" * 10,
            headers=_auth(APPEND_TOKEN),
        )
    assert "content-length" not in streamed.request.headers
    assert (streamed.status_code, declared.status_code) == (413, 413)
    assert at_cap.status_code == 201
    assert [p.name for p in (root / "stores" / STORE / "e").iterdir()] == ["at-cap"]
    assert list((root / "tmp").iterdir()) == []


def test_token_store_and_role_checks(tmp_path: Path) -> None:
    """No or an unknown token: 401. A token for another store, ``ab`` next to ``a``, or role: 403."""
    tokens = [
        Token(name="a-host", token="a-append", role="append", store="a"),
        Token(name="a-checker", token="a-read", role="read", store="a"),
        Token(name="ab-host", token="ab-append", role="append", store="ab"),
    ]
    with http_tamper_evident_server(tmp_path / "root", tokens) as endpoint:
        HttpStore(f"{endpoint}/ab", "ab-append").write("e/start", b"{}")

        def status(method: str, path: str, headers: dict[str, str]) -> int:
            return httpx.request(
                method,
                f"{endpoint}/v1/stores/{path}",
                params={"key": "e/start"},
                headers=headers,
            ).status_code

        assert status("GET", "a/keys", {}) == 401
        assert status("GET", "a/keys", _auth("nope")) == 401
        assert status("GET", "a/keys", {"Authorization": "a-read"}) == 401
        assert status("PUT", "a/records", _auth("a-read")) == 403
        assert status("GET", "a/records", _auth("a-append")) == 403
        assert status("GET", "a/keys", _auth("a-append")) == 403
        assert status("GET", "ab/keys", _auth("a-read")) == 403
        assert status("GET", "ab/records", _auth("a-read")) == 403
        assert status("PUT", "ab/records", _auth("a-append")) == 403
        assert status("PUT", "nostore/records", _auth("a-append")) == 403
        assert status("DELETE", "a/records", _auth("a-append")) == 405
        assert status("GET", "a/keys", _auth("a-read")) == 200
        assert status("GET", "a/records", _auth("a-read")) == 404


@pytest.mark.parametrize(
    "entry,problem",
    [
        ('{"name": "x", "token": "SECRET-1", "role": "write", "store": "s"}', "role"),
        ('{"name": "x", "token": "SECRET-1", "role": "read", "store": "S"}', "store"),
        (
            '{"name": "x", "token": "SECRET-1", "role": "read", "store": "s", "x": 1}',
            "x",
        ),
        ('{"name": "x", "token": "SECRET-1", "role": "read", "store": "s"', "JSON"),
        (
            '{"name": "x", "token": "SECRET-1\\n", "role": "read", "store": "s"}',
            "token",
        ),
        ('{"name": "x", "token": "SECRET 1", "role": "read", "store": "s"}', "token"),
    ],
)
def test_bad_token_file_refused_without_token(
    tmp_path: Path, entry: str, problem: str
) -> None:
    """Store names are lowercase, so none shares a folder with another on a case-insensitive filesystem."""
    tokens = tmp_path / "tokens.json"
    tokens.write_text(f"[{entry}]")
    result = CliRunner().invoke(
        log_command,
        ["tamper-store", "serve", str(tmp_path / "root"), "--tokens", str(tokens)],
    )
    assert result.exit_code != 0
    message = str(result.exception)
    assert "Cannot read the token file" in message and problem in message
    rendered = "".join(traceback.format_exception(result.exception))
    assert "SECRET" not in rendered


def test_token_in_two_stores_refused_without_token(tmp_path: Path) -> None:
    tokens = tmp_path / "tokens.json"
    tokens.write_text(
        '[{"name": "a", "token": "SECRET-1", "role": "append", "store": "a"},'
        ' {"name": "b", "token": "SECRET-2", "role": "read", "store": "a"},'
        ' {"name": "SECRET-label", "token": "SECRET-1", "role": "read", "store": "b"}]'
    )
    result = CliRunner().invoke(
        log_command,
        ["tamper-store", "serve", str(tmp_path / "root"), "--tokens", str(tokens)],
    )
    assert result.exit_code != 0
    assert "entry 2 has a token of another store" in str(result.exception)
    rendered = "".join(traceback.format_exception(result.exception))
    assert "SECRET" not in rendered


def test_create_app_refuses_token_in_two_stores() -> None:
    """A relay passes tokens to ``create_app`` without the token file."""
    tokens = [
        Token(name="a", token="SECRET-1", role="append", store="a"),
        Token(name="SECRET-label", token="SECRET-1", role="read", store="b"),
    ]
    with pytest.raises(ValueError, match="entry 1 has a token of another store") as ex:
        create_app(_MemoryAtCreate(), tokens)
    assert "SECRET" not in "".join(traceback.format_exception(ex.value))


class _MemoryAtCreate(Backend):
    """Records the traced memory in use when ``create`` is called."""

    def __init__(self) -> None:
        self.in_use = 0

    def create(self, store: str, key: str, body: bytes) -> bool:
        self.in_use = tracemalloc.get_traced_memory()[0]
        return True

    def read(self, store: str, key: str) -> bytes | None:
        return None

    def list(self, store: str) -> list[Entry]:
        return []


def test_put_chunks_released_before_backend(tmp_path: Path) -> None:
    """During the backend's write the app holds the body once, not also its chunks.

    The client streams small chunks, so only the server holds the body.
    """
    size = 8 * 1024 * 1024
    backend = _MemoryAtCreate()
    with http_tamper_evident_server(tmp_path, backend=backend) as endpoint:
        tracemalloc.start()
        try:
            before = tracemalloc.get_traced_memory()[0]
            response = httpx.put(
                _records(endpoint),
                params={"key": "e/start"},
                content=(b"x" * 65536 for _ in range(size // 65536)),
                headers=_auth(APPEND_TOKEN),
            )
        finally:
            tracemalloc.stop()
    assert response.status_code == 201
    assert backend.in_use - before < 1.5 * size


async def test_put_of_small_chunks_assembled_in_one_buffer() -> None:
    """Peak memory stays near the body size, not a Python object per chunk."""
    size = 1024 * 1024
    chunks = iter(range(size // 4))

    async def receive() -> Message:
        more = next(chunks, None) is not None
        return {
            "type": "http.request",
            "body": b"abcd" if more else b"",
            "more_body": more,
        }

    sent: list[Message] = []

    async def send(message: Message) -> None:
        sent.append(message)

    scope: Scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "PUT",
        "scheme": "http",
        "path": f"/v1/stores/{STORE}/records",
        "raw_path": f"/v1/stores/{STORE}/records".encode(),
        "query_string": b"key=e%2Fstart",
        "root_path": "",
        "headers": [(b"authorization", f"Bearer {APPEND_TOKEN}".encode())],
        "client": ("127.0.0.1", 1),
        "server": ("testserver", 80),
    }
    app = create_app(_MemoryAtCreate(), TOKENS)
    tracemalloc.start()
    try:
        before = tracemalloc.get_traced_memory()[0]
        await app(scope, receive, send)
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
    assert sent[0]["status"] == 201
    assert peak - before < 4 * size


def test_get_of_folder_or_through_record_is_404(endpoint: str) -> None:
    """``e`` names a folder and ``e/start/extra`` passes through a record: no record, not a server error."""
    HttpStore(f"{endpoint}/{STORE}", APPEND_TOKEN).write("e/start", b"x")
    for key in ["e", "e/start/extra"]:
        r = httpx.get(
            _records(endpoint), params={"key": key}, headers=_auth(READ_TOKEN)
        )
        assert r.status_code == 404, key


@pytest.mark.skipif(
    sys.platform == "win32" or os.geteuid() == 0,
    reason="needs POSIX permissions that bind the user",
)
def test_unreadable_ancestor_skipped_at_start(tmp_path: Path) -> None:
    """A traverse-only folder above the root is not the server's own: skipped, not fatal."""
    locked = tmp_path / "locked"
    root = locked / "root"
    root.mkdir(parents=True)
    locked.chmod(0o111)
    try:
        make_dirs_durable(root, mode=0o700)
        prepare_root(root, TOKENS)
    finally:
        locked.chmod(0o755)
    assert (root / "stores" / STORE).is_dir()


def test_new_folders_made_durable_at_start(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    synced: list[Path] = []
    monkeypatch.setattr(
        "inspect_ai.log._tamper_evident._server._backend._fsync_dir", synced.append
    )
    root = tmp_path / "new" / "root"
    make_dirs_durable(root, mode=0o700)
    prepare_root(root, TOKENS)
    store_dir = root / "stores" / STORE
    assert synced == [root, *root.parents, store_dir, *store_dir.parents]


@pytest.mark.skipif(
    sys.platform == "win32" or os.geteuid() == 0, reason="needs folder permissions"
)
def test_unreadable_folder_fails_listing_and_check(
    endpoint: str, root: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A listing never leaves out a folder it cannot read: the check fails instead."""
    monkeypatch.setattr("inspect_ai.log._tamper_evident._http._BACKOFF_BASE", 0.001)
    url = f"{endpoint}/{STORE}"
    HttpStore(url, APPEND_TOKEN).write("e/start", b"{}")
    hidden = root / "stores" / STORE / "e"
    hidden.chmod(0)
    try:
        with pytest.raises(TamperEvidentStoreError, match="listing failed: HTTP 500"):
            HttpStore(url, READ_TOKEN).versions()
        monkeypatch.setenv(TOKEN_ENV, READ_TOKEN)
        result = CliRunner().invoke(
            log_command, ["tamper-check", str(tmp_path), "--store", url]
        )
    finally:
        hidden.chmod(0o700)
    assert result.exit_code != 0
    assert "listing failed: HTTP 500" in str(result.exception)


def test_get_key_segment_over_255_refused(endpoint: str) -> None:
    HttpStore(f"{endpoint}/{STORE}", APPEND_TOKEN).write("e/start", b"{}")
    r = httpx.get(
        _records(endpoint), params={"key": f"e/{'x' * 256}"}, headers=_auth(READ_TOKEN)
    )
    assert r.status_code == 400
    r = httpx.get(
        _records(endpoint), params={"key": f"e/{'x' * 255}"}, headers=_auth(READ_TOKEN)
    )
    assert r.status_code == 404


# ----------------------------------------------------------------- protocol spec

SPEC_PATH = Path(__file__).parents[2] / "docs" / "tamper-evident-store-openapi.json"
"""The published protocol: the app's own ``openapi()``, checked in."""

SPEC = json.loads(SPEC_PATH.read_text())

_SPEC_VALIDATOR = Draft202012Validator(
    SPEC, format_checker=Draft202012Validator.FORMAT_CHECKER
)
"""Resolves the spec's ``$ref``s in a schema that it evolves to."""

_ROLE_TOKENS = {"append": APPEND_TOKEN, "read": READ_TOKEN}


class _SpecCase(NamedTuple):
    """One request, and the response in the spec that it must get."""

    method: str
    path: str
    status: str
    key: str | None = "e/start"
    token: Literal["role", "other role", "unknown", "none"] = "role"
    body: bytes = b"{}"


_RECORDS = "/v1/stores/{store}/records"
_KEYS = "/v1/stores/{store}/keys"

_SPEC_CASES = [
    _SpecCase("put", _RECORDS, "201", key="e/new"),
    _SpecCase("put", _RECORDS, "400", key="e/../x"),
    _SpecCase("put", _RECORDS, "400", key=None),
    _SpecCase("put", _RECORDS, "401", token="unknown"),
    _SpecCase("put", _RECORDS, "401", token="none"),
    _SpecCase("put", _RECORDS, "403", token="other role"),
    _SpecCase("put", _RECORDS, "409"),
    _SpecCase("put", _RECORDS, "413", key="e/new", body=b"x" * 11),
    _SpecCase("put", _RECORDS, "5XX", key="e/new"),
    _SpecCase("get", _RECORDS, "200"),
    _SpecCase("get", _RECORDS, "400", key="a/b/c/d/e"),
    _SpecCase("get", _RECORDS, "401", token="unknown"),
    _SpecCase("get", _RECORDS, "403", token="other role"),
    _SpecCase("get", _RECORDS, "404", key="e/missing"),
    _SpecCase("get", _RECORDS, "5XX"),
    _SpecCase("get", _KEYS, "200", key=None),
    _SpecCase("get", _KEYS, "401", key=None, token="none"),
    _SpecCase("get", _KEYS, "403", key=None, token="other role"),
    _SpecCase("get", _KEYS, "5XX", key=None),
]


class _FailingBackend(Backend):
    def create(self, store: str, key: str, body: bytes) -> bool:
        raise OSError("disk failed")

    def read(self, store: str, key: str) -> bytes | None:
        raise OSError("disk failed")

    def list(self, store: str) -> list[Entry]:
        raise OSError("disk failed")


def _spec_operations() -> dict[tuple[str, str], dict[str, Any]]:
    return {
        (method, path): operation
        for path, item in SPEC["paths"].items()
        for method, operation in item.items()
    }


@pytest.mark.skipif(
    Version(fastapi.__version__) < Version("0.123.0"),
    reason="FastAPI before 0.123.0 leaves the roles out of the security "
    "requirements; the published spec is generated with the locked FastAPI",
)
def test_published_spec_is_the_apps() -> None:
    """A route change must regenerate the published file, with the command in the message."""
    generated = (
        json.dumps(create_app(_FailingBackend(), TOKENS).openapi(), indent=2) + "\n"
    )
    published = SPEC_PATH.read_text()
    if generated != published:
        diff = difflib.unified_diff(
            published.splitlines(),
            generated.splitlines(),
            "published",
            "app",
            lineterm="",
        )
        pytest.fail(
            f"{SPEC_PATH.name} differs from the app's openapi(). Regenerate it with:\n"
            "python -c 'import json, pathlib; "
            "from inspect_ai.log._tamper_evident._server import create_app; "
            "from inspect_ai.log._tamper_evident._server._backend import FolderBackend; "
            "print(json.dumps(create_app(FolderBackend(pathlib.Path()), []).openapi(), indent=2))'"
            f" > docs/{SPEC_PATH.name}\n" + "\n".join(diff)
        )


def test_published_spec_is_valid_openapi() -> None:
    validate(SPEC)


def test_every_spec_status_has_a_case() -> None:
    """``4XX`` is any other client error; ``test_no_other_methods`` covers it."""
    specified = {
        (method, path, status)
        for (method, path), operation in _spec_operations().items()
        for status in operation["responses"]
        if status != "4XX"
    }
    assert {(c.method, c.path, c.status) for c in _SPEC_CASES} == specified


@pytest.mark.parametrize("case", _SPEC_CASES, ids=lambda c: " ".join(c[:3]))
def test_server_answers_as_spec_says(tmp_path: Path, case: _SpecCase) -> None:
    operation = _spec_operations()[(case.method, case.path)]
    if case.status == "5XX":
        backend: Backend = _FailingBackend()
    else:
        backend = prepare_root(tmp_path, TOKENS)
        backend.create(STORE, "e/start", b"{}")
    (role,) = operation["security"][0]["bearerAuth"]
    (other_role,) = set(_ROLE_TOKENS) - {role}
    headers = {
        "role": _auth(_ROLE_TOKENS[role]),
        "other role": _auth(_ROLE_TOKENS[other_role]),
        "unknown": _auth("nope"),
        "none": {},
    }[case.token]
    client = TestClient(
        create_app(backend, TOKENS, max_record_bytes=10),
        raise_server_exceptions=False,
    )

    response = client.request(
        case.method,
        case.path.format(store=STORE),
        params={} if case.key is None else {"key": case.key},
        content=case.body if case.method == "put" else None,
        headers=headers,
    )

    status = response.status_code
    assert (
        500 <= status < 600 if case.status == "5XX" else str(status) == case.status
    ), (status, response.text)
    content = operation["responses"][case.status].get("content")
    if content is not None:
        media_type = response.headers["content-type"].partition(";")[0]
        assert media_type in content
        schema = content[media_type].get("schema")
        if schema is not None:
            _SPEC_VALIDATOR.evolve(schema=schema).validate(response.json())


def test_409_keeps_the_record(tmp_path: Path) -> None:
    client = TestClient(create_app(prepare_root(tmp_path, TOKENS), TOKENS))
    url = f"/v1/stores/{STORE}/records"
    for body, status in [(b"first", 201), (b"second", 409), (b"first", 409)]:
        r = client.put(
            url, params={"key": "e/x"}, content=body, headers=_auth(BOTH_TOKEN)
        )
        assert r.status_code == status
    r = client.get(url, params={"key": "e/x"}, headers=_auth(BOTH_TOKEN))
    assert r.content == b"first"


class _ArrivalBackend(_FailingBackend):
    def __init__(self, arrival: datetime) -> None:
        self.arrival = arrival

    def list(self, store: str) -> list[Entry]:
        return [Entry("e/start", self.arrival)]


def test_relay_arrival_read_back_in_utc(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An offset with seconds keeps its instant; a naive time is still refused."""
    monkeypatch.setattr("inspect_ai.log._tamper_evident._http._BACKOFF_BASE", 0.001)
    offset = timezone(timedelta(seconds=45))
    noon = datetime(2026, 1, 31, 12, 0, 0, tzinfo=offset)
    aware = _ArrivalBackend(noon)
    with http_tamper_evident_server(root, backend=aware) as endpoint:
        (version,) = HttpStore(f"{endpoint}/{STORE}", READ_TOKEN).versions()
    assert version.arrival == datetime(2026, 1, 31, 11, 59, 15, tzinfo=timezone.utc)
    naive = _ArrivalBackend(noon.replace(tzinfo=None))
    with http_tamper_evident_server(root, backend=naive) as endpoint:
        with pytest.raises(TamperEvidentStoreError, match="listing failed: HTTP 500"):
            HttpStore(f"{endpoint}/{STORE}", READ_TOKEN).versions()


@pytest.mark.parametrize(
    "first,second",
    [
        ("e/dir/record", "e/dir"),
        ("e/record", "e/record/x"),
        ("e/record", "e/record/x/y"),
    ],
)
def test_folder_server_409_for_overlapping_key(
    tmp_path: Path, first: str, second: str
) -> None:
    """As the spec's ``409`` says: each key segment is a file or a folder."""
    client = TestClient(create_app(prepare_root(tmp_path, TOKENS), TOKENS))
    url = f"/v1/stores/{STORE}/records"
    for key, status in [(first, 201), (second, 409)]:
        r = client.put(
            url, params={"key": key}, content=b"x", headers=_auth(BOTH_TOKEN)
        )
        assert r.status_code == status
    r = client.get(url, params={"key": second}, headers=_auth(BOTH_TOKEN))
    assert r.status_code == 404


@pytest.mark.parametrize("method", ["DELETE", "POST", "PATCH"])
@pytest.mark.parametrize("path", [_RECORDS, _KEYS])
def test_no_other_methods(tmp_path: Path, method: str, path: str) -> None:
    """No overwrite or delete: any other request is refused, and the record stays."""
    client = TestClient(create_app(prepare_root(tmp_path, TOKENS), TOKENS))
    records = _RECORDS.format(store=STORE)
    client.put(records, params={"key": "e/x"}, content=b"x", headers=_auth(BOTH_TOKEN))
    r = client.request(
        method,
        path.format(store=STORE),
        params={"key": "e/x"},
        content=b"y",
        headers=_auth(BOTH_TOKEN),
    )
    assert r.status_code == 405
    r = client.get(records, params={"key": "e/x"}, headers=_auth(BOTH_TOKEN))
    assert r.content == b"x"


# ----------------------------------------------------------------- client

Handler = Callable[[httpx.Request], httpx.Response]


@pytest.fixture
def transport(monkeypatch: pytest.MonkeyPatch) -> Callable[[Handler], list[str]]:
    """Answer the store's requests with ``handler``; returns the list of requests made."""

    def install(handler: Handler) -> list[str]:
        requests: list[str] = []

        def record(request: httpx.Request) -> httpx.Response:
            requests.append(request.method)
            return handler(request)

        monkeypatch.setattr(
            "inspect_ai.log._tamper_evident._http.http_client",
            lambda url, token: httpx.Client(transport=httpx.MockTransport(record)),
        )
        monkeypatch.setattr("inspect_ai.log._tamper_evident._http._BACKOFF_BASE", 0.001)
        return requests

    return install


STORE_URL = "http://store.example/evals"


def _answers(*answers: int | Exception) -> Handler:
    queue = list(answers)

    def handler(request: httpx.Request) -> httpx.Response:
        answer = queue.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return httpx.Response(answer)

    return handler


def test_retry_then_success(transport: Callable[[Handler], list[str]]) -> None:
    requests = transport(_answers(503, httpx.ConnectError("refused"), 201))
    HttpStore(STORE_URL, "t").write("e/start", b"{}")
    assert requests == ["PUT"] * 3


@pytest.mark.parametrize("status", [400, 401, 403, 413])
def test_no_retry_on_4xx(
    transport: Callable[[Handler], list[str]], status: int
) -> None:
    requests = transport(_answers(status))
    with pytest.raises(TamperEvidentStoreError, match=f"HTTP {status}"):
        HttpStore(STORE_URL, "t").write("e/start", b"{}")
    assert len(requests) == 1


def test_attempts_capped(transport: Callable[[Handler], list[str]]) -> None:
    requests = transport(_answers(*[httpx.ConnectError("refused")] * 8))
    with pytest.raises(TamperEvidentStoreError):
        HttpStore(STORE_URL, "t").write("e/start", b"{}")
    assert len(requests) == 8


@pytest.mark.parametrize(
    "error", [httpx.ConnectError("SECRET"), httpx.UnsupportedProtocol("SECRET")]
)
def test_transport_failure_is_store_error(
    transport: Callable[[Handler], list[str]], error: httpx.HTTPError
) -> None:
    """Retried or not, it names the request and the exception class only: httpx messages can quote the server."""
    transport(lambda request: (_ for _ in ()).throw(error))
    with pytest.raises(TamperEvidentStoreError) as ex:
        HttpStore(STORE_URL, "t").versions()
    assert str(ex.value) == (
        f"Tamper-evident store request GET keys failed: {type(error).__name__}."
    )
    assert ex.value.__cause__ is None and ex.value.__suppress_context__
    assert "SECRET" not in "".join(traceback.format_exception(ex.value))


def test_certificate_failure_not_retried_and_hinted(
    transport: Callable[[Handler], list[str]],
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        try:
            raise ssl.SSLCertVerificationError("SECRET")
        except ssl.SSLCertVerificationError as cause:
            raise httpx.ConnectError("SECRET") from cause

    requests = transport(handler)
    with pytest.raises(TamperEvidentStoreError) as ex:
        HttpStore(STORE_URL, "t").versions()
    assert requests == ["GET"]
    assert "ConnectError. The certificate verification failed" in str(ex.value)
    assert "SECRET" not in "".join(traceback.format_exception(ex.value))


def test_transient_proxy_error_retried(
    transport: Callable[[Handler], list[str]],
) -> None:
    requests = transport(_answers(httpx.ProxyError("busy"), 201))
    HttpStore(STORE_URL, "t").write("e/start", b"{}")
    assert requests == ["PUT", "PUT"]


class _CutOffBody(httpx.SyncByteStream):
    def __iter__(self) -> Iterator[bytes]:
        raise httpx.ReadError("cut off")


def _cut_off(status: int) -> httpx.Response:
    return httpx.Response(status, stream=_CutOffBody())


def test_body_cut_off_after_201_is_a_write(
    transport: Callable[[Handler], list[str]],
) -> None:
    """The ``201`` headers confirm the write: no retry, which would get ``409``."""
    requests = transport(lambda request: _cut_off(201))
    HttpStore(STORE_URL, "t").write("e/start", b"{}")
    assert requests == ["PUT"]


def test_body_cut_off_after_probe_refusals(
    transport: Callable[[Handler], list[str]],
) -> None:
    statuses = {"PUT": 409, "GET": 403, "DELETE": 405}
    requests = transport(lambda request: _cut_off(statuses[request.method]))
    HttpStore(STORE_URL, "t").probe_append_only("e/start", b"{}")
    assert requests == ["PUT", "GET", "DELETE"]


def test_unexpected_201_with_cut_off_body_fails_probe(
    transport: Callable[[Handler], list[str]],
) -> None:
    """A store that accepts the duplicate write fails the probe, also when the ``201`` body is cut off."""
    answers = [_cut_off(201), httpx.Response(409)]
    requests = transport(lambda request: answers.pop(0))
    with pytest.raises(TamperEvidentStoreError, match="write again got HTTP 201"):
        HttpStore(STORE_URL, "t").probe_append_only("e/start", b"{}")
    assert requests == ["PUT"]


def test_body_cut_off_on_read_is_retried(
    transport: Callable[[Handler], list[str]],
) -> None:
    answers = [_cut_off(200), httpx.Response(200, content=b"record")]
    requests = transport(lambda request: answers.pop(0))
    assert HttpStore(STORE_URL, "t").read("e/start", None) == b"record"
    assert requests == ["GET", "GET"]


def test_deadline_stops_retries(
    transport: Callable[[Handler], list[str]], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("inspect_ai.log._tamper_evident._http.HTTP_DEADLINE", 0.0)
    requests = transport(_answers(503))
    with pytest.raises(TamperEvidentStoreError, match="HTTP 503"):
        HttpStore(STORE_URL, "t").write("e/start", b"{}")
    assert len(requests) == 1


def test_late_wake_up_stops_retries(
    transport: Callable[[Handler], list[str]], monkeypatch: pytest.MonkeyPatch
) -> None:
    """No attempt starts after the deadline, also when the backoff sleep wakes late."""
    clock = [0.0]

    def oversleep(seconds: float) -> None:
        clock[0] += 3600.0

    monkeypatch.setattr(
        "inspect_ai.log._tamper_evident._http.time",
        SimpleNamespace(monotonic=lambda: clock[0], sleep=oversleep),
    )
    requests = transport(_answers(503))
    with pytest.raises(TamperEvidentStoreError, match="HTTP 503"):
        HttpStore(STORE_URL, "t").write("e/start", b"{}")
    assert len(requests) == 1


def test_409_after_retry_has_lost_reply_note(
    transport: Callable[[Handler], list[str]],
) -> None:
    transport(_answers(httpx.ReadTimeout("lost"), 409, 409))
    with pytest.raises(TamperEvidentStoreError, match="reply was lost"):
        HttpStore(STORE_URL, "t").write("e/start", b"{}")
    with pytest.raises(TamperEvidentStoreError) as ex:
        HttpStore(STORE_URL, "t").write("e/start", b"{}")
    assert "HTTP 409" in str(ex.value) and "reply was lost" not in str(ex.value)


def test_no_redirects(transport: Callable[[Handler], list[str]]) -> None:
    requests = transport(
        lambda request: httpx.Response(
            307, headers={"Location": "http://elsewhere.example/"}
        )
    )
    with pytest.raises(TamperEvidentStoreError, match="HTTP 307"):
        HttpStore(STORE_URL, "t").write("e/start", b"{}")
    assert len(requests) == 1


def test_no_proxy_on_loopback(endpoint: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """Proxy variables point at a closed port; the loopback store is reached directly."""
    for name in ["HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "all_proxy"]:
        monkeypatch.setenv(name, "http://127.0.0.1:9")
    for name in ["NO_PROXY", "no_proxy"]:
        monkeypatch.delenv(name, raising=False)
    HttpStore(f"{endpoint}/{STORE}", APPEND_TOKEN).write("e/start", b"{}")


@pytest.mark.parametrize(
    "url",
    [
        "http://host",
        "http://host/",
        "http://host/evals/",
        "http://host/a/b",
        "http://host/a.b",
        "http://user:SECRET@host/evals",
        "http://host/Evals",
        "http://host:99999/evals",
        "http://host:0/evals",
        "http://host:/evals",
        "http://localhost /evals",
        "http://localhost\u00a0/evals",
        "http://localhost\\/evals",
        "http://%6cocalhost/evals",
        "http://täst.example/evals",
        "http://[::1]:/evals",
        "http://host:SECRET/evals",
        "http://127.0.0.01/evals",
        "http://ｌｏｃａｌｈｏｓｔ/evals",
        "http://host/evals?x=1",
        "http://host/evals#x",
        "ftp://host/evals",
        "http:///evals",
    ],
)
def test_bad_url_refused(url: str) -> None:
    """Refused without quoting the URL, which may hold a credential."""
    with pytest.raises(ValueError) as ex:
        HttpStore(url)
    assert url not in str(ex.value) and "SECRET" not in str(ex.value)


@pytest.mark.parametrize(
    "url",
    [
        "http://user:SECRET@[v1.SECRET]/evals",
        "http://user:SECRET@[::1/evals",
        "http://user:SECRET@[SECRET]/evals?q=SECRET",
        "http://[v1.SECRET]/evals",
        " http://[v1.SECRET]/evals",
        "http://xn--tst-qla.tamper_store:7577/demo",
        "http://xn--tamper_store:7577/demo",
    ],
)
def test_unparseable_url_refused_without_echo(url: str) -> None:
    """The parser's own message can quote the URL; neither error path shows it."""
    for build in (HttpStore, store_from_url):
        with pytest.raises(ValueError) as ex:
            build(url)
        rendered = "".join(traceback.format_exception(ex.value))
        assert "SECRET" not in rendered and "tamper_store" not in rendered, rendered


@pytest.mark.parametrize(
    "host,loopback",
    [
        ("localhost", True),
        ("localhost.", True),
        ("a.localhost", True),
        ("127.0.0.1", True),
        ("127.9.9.9", True),
        ("::1", True),
        ("::ffff:127.0.0.1", True),
        ("::ffff:7f00:1", True),
        ("::ffff:10.0.0.1", False),
        ("example.com", False),
        ("localhost.example.com", False),
        ("10.0.0.1", False),
    ],
)
def test_loopback_hosts_skip_proxies(host: str, loopback: bool) -> None:
    netloc = f"[{host}]" if ":" in host else host
    client = http_client(f"http://{netloc}:8000/evals", "t")
    assert client.trust_env is not loopback


def test_proxy_check_uses_request_host() -> None:
    """With a leading space httpx reads no host from the URL, but requests go to ``localhost``."""
    assert HttpStore(" http://localhost/demo", "t")._client.trust_env is False


def test_cert_check_ends_on_exception_cycle() -> None:
    """A chain that loops through ``__cause__`` and ``__context__`` is walked once."""
    error, retry = ValueError("x"), RuntimeError("retry")
    error.__context__ = retry
    retry.__cause__ = error
    result: list[bool] = []
    walker = threading.Thread(
        target=lambda: result.append(_is_cert_failure(error)), daemon=True
    )
    walker.start()
    walker.join(timeout=5)
    assert result == [False]


def test_jitter_leaves_module_rng_alone(
    transport: Callable[[Handler], list[str]],
) -> None:
    """An eval that seeds and uses ``random`` sees the same sequence with store writes on."""
    transport(_answers(201, 503, 201))
    before = random.getstate()
    HttpStore(STORE_URL, "t").write("e/start", b"{}")
    HttpStore(STORE_URL, "t").write("e/start", b"{}")
    assert random.getstate() == before


def test_underscore_in_host_reaches_server(
    transport: Callable[[Handler], list[str]],
) -> None:
    """A Docker Compose service name such as ``tamper_store`` can have ``_``."""
    hosts: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        hosts.append(request.url.host)
        return httpx.Response(201)

    transport(handler)
    HttpStore("http://tamper_store:7577/evals", "t").write("e/start", b"{}")
    assert hosts == ["tamper_store"]
    assert http_client("http://tamper_store:7577/evals", "t").trust_env


@pytest.mark.parametrize(
    "url", ["http://xn--tst-qla.example/evals", "http://tamper_store:7577/evals"]
)
def test_ascii_hosts_accepted(url: str) -> None:
    HttpStore(url, "t")


def test_store_from_url_does_no_io(monkeypatch: pytest.MonkeyPatch) -> None:
    def no_client(url: str, token: str) -> httpx.Client:
        raise AssertionError("client built")

    monkeypatch.setattr("inspect_ai.log._tamper_evident._http.http_client", no_client)
    monkeypatch.delenv(TOKEN_ENV, raising=False)
    assert isinstance(store_from_url("https://store.example:8443/evals"), HttpStore)


def _list_keys(port: int) -> httpx.Response | None:
    """The unauthenticated listing (``401``), or None while nothing listens."""
    try:
        return httpx.get(f"http://127.0.0.1:{port}/v1/stores/{STORE}/keys")
    except httpx.TransportError:
        return None


def test_serve_starts_with_web_concurrency_set(tmp_path: Path) -> None:
    """Uvicorn takes ``WEB_CONCURRENCY`` as a worker count unless one is passed."""
    tokens = tmp_path / "tokens.json"
    tokens.write_text("[" + ",".join(t.model_dump_json() for t in TOKENS) + "]")
    port = _free_port()
    server = subprocess.Popen(
        [sys.executable, "-m", "inspect_ai", "log", "tamper-store", "serve"]
        + [str(tmp_path / "root"), "--tokens", str(tokens), "--port", str(port)],
        env={**os.environ, "WEB_CONCURRENCY": "2"},
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
    )
    try:
        deadline = time.monotonic() + 60
        while (response := _list_keys(port)) is None:
            assert server.poll() is None, server.communicate()[1].decode()
            assert time.monotonic() < deadline, "server did not start"
            time.sleep(0.1)
        assert response.status_code == 401
    finally:
        server.terminate()
        server.wait(timeout=30)


def test_missing_token_fails_on_first_write(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(TOKEN_ENV, raising=False)
    with pytest.raises(TamperEvidentStoreError, match=TOKEN_ENV) as ex:
        HttpStore(STORE_URL).write("e/start", b"{}")
    assert "store.example" not in str(ex.value)


def test_probe_error_has_no_record_body(
    transport: Callable[[Handler], list[str]],
) -> None:
    """A host that can read gets an error without the record, which holds the nonce."""
    transport(
        lambda request: httpx.Response(
            409 if request.method == "PUT" else 200, content=b'{"nonce": "secret"}'
        )
    )
    with pytest.raises(TamperEvidentStoreError, match="read got HTTP 200") as ex:
        HttpStore(STORE_URL, "t").probe_append_only("e/start", b"{}")
    assert "secret" not in str(ex.value)


@pytest.mark.parametrize(
    "body",
    [
        b"{}",
        b'{"key": "e/start"}',
        b"[{}]",
        b"not json",
        b'[{"key": "e/start", "arrival": "2026-01-01T00:00:00"}]',
    ],
)
def test_listing_not_an_array_of_keys_fails(
    transport: Callable[[Handler], list[str]], body: bytes
) -> None:
    """Never zero records: an empty object would let the check pass with nothing listed."""
    transport(lambda request: httpx.Response(200, content=body))
    with pytest.raises(TamperEvidentStoreError, match="not a JSON array"):
        HttpStore(STORE_URL, "t").versions()


@pytest.mark.parametrize("token", ["SECRET\n", "SECRET 1", "SECRÉT", "SECRET\r\nX: y"])
def test_bad_token_refused_without_echo(
    transport: Callable[[Handler], list[str]], token: str
) -> None:
    requests = transport(lambda request: httpx.Response(201))
    with pytest.raises(TamperEvidentStoreError) as ex:
        HttpStore(STORE_URL, token).write("e/start", b"{}")
    assert "SECRET" not in "".join(traceback.format_exception(ex.value))
    assert requests == []


@pytest.mark.parametrize("status", [400, 403, 500, 502])
def test_error_body_not_in_message(
    transport: Callable[[Handler], list[str]], status: int
) -> None:
    """A server or gateway error body can echo the request, token and nonce included."""
    transport(
        lambda request: httpx.Response(
            status, content=b"Authorization: Bearer SECRET; nonce SECRET"
        )
    )
    with pytest.raises(TamperEvidentStoreError) as ex:
        HttpStore(STORE_URL, "t").write("e/start", b"{}")
    assert f"HTTP {status}" in str(ex.value)
    assert "SECRET" not in str(ex.value)


@pytest.mark.parametrize("status", [403, 500, 599])
def test_reason_phrase_not_in_message(
    transport: Callable[[Handler], list[str]], status: int
) -> None:
    """The server's reason phrase can echo the request too: only the standard phrase is shown."""
    transport(
        lambda request: httpx.Response(
            status, extensions={"reason_phrase": b"Bearer SECRET"}
        )
    )
    with pytest.raises(TamperEvidentStoreError) as ex:
        HttpStore(STORE_URL, "t").write("e/start", b"{}")
    assert "SECRET" not in str(ex.value)
    standard = {403: " (Forbidden)", 500: " (Internal Server Error)", 599: ""}[status]
    assert f"HTTP {status}{standard}" in str(ex.value)


def test_startup_fsyncs_existing_folders(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """On a restart, every folder from the store folders and the root up to ``/`` is fsynced again.

    An earlier start may have stopped after making several new levels above
    the root and before fsyncing their parents.
    """
    root = tmp_path / "a" / "b" / "c" / "root"
    make_dirs_durable(root)
    prepare_root(root, TOKENS)
    synced: list[Path] = []
    monkeypatch.setattr(
        "inspect_ai.log._tamper_evident._server._backend._fsync_dir", synced.append
    )
    make_dirs_durable(root, mode=0o700)
    prepare_root(root, TOKENS)
    store_dir = root / "stores" / STORE
    assert synced == [root, *root.parents, store_dir, *store_dir.parents]
    assert {tmp_path / "a", tmp_path / "a" / "b", Path(root.anchor)} <= set(synced)


def test_restart_with_relative_root_fsyncs_to_filesystem_root(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A relative root's walk does not stop at the working folder."""
    monkeypatch.chdir(tmp_path)
    make_dirs_durable(Path("a/root"))
    synced: list[Path] = []
    monkeypatch.setattr(
        "inspect_ai.log._tamper_evident._server._backend._fsync_dir", synced.append
    )
    make_dirs_durable(Path("a/root"), mode=0o700)
    root = (tmp_path / "a" / "root").resolve()
    assert synced == [root, *root.parents]
