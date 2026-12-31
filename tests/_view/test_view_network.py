import base64
import ftplib
import importlib
import inspect
import json
import os
from collections.abc import Iterator, Mapping
from pathlib import Path
from typing import Any, Protocol
from urllib.parse import quote

import pytest
from fastapi import APIRouter, Depends, FastAPI, Request
from starlette.applications import Starlette
from starlette.routing import Mount
from starlette.testclient import TestClient
from starlette.types import ASGIApp

from inspect_ai._util.file import FileInfo, FileSystem, filesystem
from inspect_ai._view import fastapi_server
from inspect_ai._view._csp import (
    CSP_FILENAME,
    ContentSecurityPolicyError,
    read_content_security_policy,
)
from inspect_ai._view.common import LogFilesResponse
from inspect_ai._view.fastapi_server import (
    VIEW_REQUEST_HEADER,
    VIEW_REQUEST_HEADER_VALUE,
    standalone_view_app,
    view_server,
)
from inspect_ai._view.network import (
    Authority,
    Origin,
    ViewerNetworkPolicy,
    ViewerNetworkPolicyError,
    resolve_viewer_network_policy,
    serves_only_log_dir,
    unsafe_network_warning,
)


def _policy(
    *,
    bind_host: str = "127.0.0.1",
    port: int = 7575,
    trusted_hosts: tuple[str, ...] = (),
    trusted_origins: tuple[str, ...] = (),
    authorization: str | None = None,
    unsafe_allow_unauthenticated: bool = False,
    restrict_to_log_dir: bool | None = None,
) -> ViewerNetworkPolicy:
    return resolve_viewer_network_policy(
        bind_host=bind_host,
        port=port,
        trusted_hosts=trusted_hosts,
        trusted_origins=trusted_origins,
        authorization=authorization,
        unsafe_allow_unauthenticated=unsafe_allow_unauthenticated,
        restrict_to_log_dir=restrict_to_log_dir,
    )


def _app(tmp_path: Path, policy: ViewerNetworkPolicy) -> tuple[ASGIApp, Path]:
    log_dir = tmp_path / "logs"
    log_dir.mkdir(parents=True)
    dist_dir = tmp_path / "dist"
    dist_dir.mkdir(parents=True)
    (dist_dir / "index.html").write_text("<html>viewer</html>", encoding="utf-8")
    app = standalone_view_app(
        log_dir=str(log_dir),
        network_policy=policy,
        dist_dir=dist_dir,
    )
    return app, log_dir


class _ResponseLike(Protocol):
    """The slice of a client response the framing assertions need.

    Structural rather than `httpx.Response` because starlette's TestClient
    returns httpx2 responses when the httpx2 package is installed (pulled in
    by recent fastapi/mcp releases), and the two Response types don't unify.
    """

    @property
    def headers(self) -> Mapping[str, str]: ...


def _assert_framing_headers(response: _ResponseLike) -> None:
    assert "frame-ancestors 'none'" in response.headers["content-security-policy"]
    assert response.headers["x-frame-options"] == "DENY"


def test_loopback_policy_defaults() -> None:
    policy = _policy()
    assert Authority("127.0.0.1", 7575) in policy.trusted_hosts
    assert Authority("localhost", 7575) in policy.trusted_hosts
    assert Origin("http", Authority("127.0.0.1", 7575)) in policy.trusted_origins
    assert Origin("http", Authority("localhost", 7575)) in policy.trusted_origins


def test_ipv6_loopback_policy_defaults() -> None:
    policy = _policy(bind_host="::1")
    assert Authority("::1", 7575) in policy.trusted_hosts
    assert Authority("localhost", 7575) in policy.trusted_hosts


def test_custom_loopback_dns_origin_adds_host_authority() -> None:
    policy = _policy(
        trusted_origins=("HTTP://My-Inspect.:7575/",),
    )
    authority = Authority("my-inspect", 7575)
    assert authority in policy.trusted_hosts
    assert Origin("http", authority) in policy.trusted_origins


def test_trusted_host_does_not_authorize_browser_origin() -> None:
    policy = _policy(trusted_hosts=("my-inspect:7575",))
    assert Authority("my-inspect", 7575) in policy.trusted_hosts
    assert Origin("http", Authority("my-inspect", 7575)) not in policy.trusted_origins


def test_default_origin_ports_are_canonicalized() -> None:
    policy = _policy(trusted_origins=("https://Inspect.Example:443",))
    origin = Origin("https", Authority("inspect.example"))
    assert origin in policy.trusted_origins
    assert origin.authority in policy.trusted_hosts


@pytest.mark.parametrize(
    "origin",
    [
        "null",
        "ftp://inspect.example",
        "http://user@inspect.example",
        "http://inspect.example/path",
        "http://inspect.example?query",
        "http://inspect.example#fragment",
        "http://*.inspect.example",
        "http://inspect_example",
        "http://inspect.example:",
        "http://inspect.example:0",
        "http://inspect.example:65536",
    ],
)
def test_invalid_trusted_origins_rejected(origin: str) -> None:
    with pytest.raises(ViewerNetworkPolicyError):
        _policy(trusted_origins=(origin,))


@pytest.mark.parametrize(
    "host",
    [
        "*.inspect.example",
        "inspect.example/path",
        "user@inspect.example",
        "inspect_example",
        "[::1",
        "::1",
        "inspect.example:0",
        "inspect.example:65536",
    ],
)
def test_invalid_trusted_hosts_rejected(host: str) -> None:
    with pytest.raises(ViewerNetworkPolicyError):
        _policy(trusted_hosts=(host,))


def test_concrete_non_loopback_bind_requires_authorization() -> None:
    with pytest.raises(ViewerNetworkPolicyError, match="without request authorization"):
        _policy(bind_host="192.0.2.10")

    policy = _policy(bind_host="192.0.2.10", authorization="secret")
    assert Authority("192.0.2.10", 7575) in policy.trusted_hosts
    assert Origin("http", Authority("192.0.2.10", 7575)) in policy.trusted_origins


def test_wildcard_bind_requires_explicit_trust_even_with_authorization() -> None:
    with pytest.raises(ViewerNetworkPolicyError, match="explicit trusted"):
        _policy(bind_host="0.0.0.0", authorization="secret")

    policy = _policy(
        bind_host="0.0.0.0",
        trusted_origins=("https://inspect.example",),
        authorization="secret",
    )
    assert Origin("https", Authority("inspect.example")) in policy.trusted_origins


def test_explicit_unsafe_non_loopback_policy_warns() -> None:
    policy = _policy(
        bind_host="0.0.0.0",
        trusted_origins=("http://192.0.2.10:7575",),
        unsafe_allow_unauthenticated=True,
    )
    warning = unsafe_network_warning(policy)
    assert warning is not None
    assert "0.0.0.0:7575" in warning
    assert "Any network client" in warning


def test_unsafe_flag_does_not_warn_when_authorization_is_configured() -> None:
    policy = _policy(
        bind_host="0.0.0.0",
        trusted_origins=("https://inspect.example",),
        authorization="secret",
        unsafe_allow_unauthenticated=True,
    )
    assert unsafe_network_warning(policy) is None


def test_attacker_selected_host_rejected_for_document_and_api(
    tmp_path: Path,
) -> None:
    app, _ = _app(tmp_path, _policy())
    with TestClient(app, base_url="http://localhost:7575") as client:
        document = client.get("/", headers={"Host": "rebind.test:7575"})
        api = client.get(
            "/api/app-config",
            headers={
                "Host": "rebind.test:7575",
                "Origin": "http://rebind.test:7575",
                "Sec-Fetch-Site": "same-origin",
            },
        )

    assert document.status_code == 400
    assert api.status_code == 400
    _assert_framing_headers(document)
    _assert_framing_headers(api)


def test_trusted_host_only_rejects_browser_fetch_but_allows_non_browser(
    tmp_path: Path,
) -> None:
    app, _ = _app(
        tmp_path,
        _policy(trusted_hosts=("health.internal:7575",)),
    )
    with TestClient(app, base_url="http://health.internal:7575") as client:
        browser = client.get(
            "/api/app-config",
            headers={"Sec-Fetch-Site": "same-origin"},
        )
        non_browser = client.get("/api/app-config")

    assert browser.status_code == 403
    assert non_browser.status_code == 200


def test_duplicate_host_headers_are_rejected(tmp_path: Path) -> None:
    app, _ = _app(tmp_path, _policy())
    with TestClient(app, base_url="http://localhost:7575") as client:
        response = client.get(
            "/",
            headers=[
                ("Host", "localhost:7575"),
                ("Host", "rebind.test:7575"),
            ],
        )

    assert response.status_code == 400


def test_matching_loopback_host_and_origin_can_read_api(tmp_path: Path) -> None:
    app, _ = _app(tmp_path, _policy())
    with TestClient(app, base_url="http://localhost:7575") as client:
        response = client.get(
            "/api/app-config",
            headers={
                "Origin": "http://localhost:7575",
                "Sec-Fetch-Site": "same-origin",
            },
        )
        without_origin = client.get(
            "/api/app-config",
            headers={"Sec-Fetch-Site": "same-origin"},
        )

    assert response.status_code == 200
    assert without_origin.status_code == 200
    assert "access-control-allow-origin" not in response.headers
    _assert_framing_headers(response)


def test_custom_loopback_dns_origin_is_configurable(tmp_path: Path) -> None:
    trusted_app, _ = _app(
        tmp_path / "trusted",
        _policy(trusted_origins=("http://my-inspect:7575",)),
    )
    with TestClient(trusted_app, base_url="http://my-inspect:7575") as client:
        trusted = client.get(
            "/api/app-config",
            headers={"Origin": "http://my-inspect:7575"},
        )

    untrusted_app, _ = _app(tmp_path / "untrusted", _policy())
    with TestClient(untrusted_app, base_url="http://my-inspect:7575") as client:
        untrusted = client.get(
            "/api/app-config",
            headers={"Origin": "http://my-inspect:7575"},
        )

    assert trusted.status_code == 200
    assert untrusted.status_code == 400


def test_untrusted_or_mismatched_browser_origin_rejected(tmp_path: Path) -> None:
    app, _ = _app(
        tmp_path,
        _policy(
            trusted_origins=(
                "http://my-inspect:7575",
                "http://other-inspect:7575",
            )
        ),
    )
    with TestClient(app, base_url="http://my-inspect:7575") as client:
        attacker = client.get(
            "/api/app-config",
            headers={"Origin": "https://attacker.example"},
        )
        other_trusted_host = client.get(
            "/api/app-config",
            headers={"Origin": "http://other-inspect:7575"},
        )

    assert attacker.status_code == 403
    assert other_trusted_host.status_code == 403
    _assert_framing_headers(attacker)


def test_origin_scheme_must_match_request_scheme(tmp_path: Path) -> None:
    app, _ = _app(
        tmp_path,
        _policy(trusted_origins=("https://inspect.example",)),
    )
    with TestClient(app, base_url="http://inspect.example") as client:
        response = client.get(
            "/api/app-config",
            headers={"Origin": "https://inspect.example"},
        )

    assert response.status_code == 403


def test_cross_site_fetch_metadata_rejected_without_origin(
    tmp_path: Path,
) -> None:
    app, _ = _app(tmp_path, _policy())
    with TestClient(app, base_url="http://localhost:7575") as client:
        response = client.get(
            "/api/app-config",
            headers={"Sec-Fetch-Site": "cross-site"},
        )

    assert response.status_code == 403


def test_same_site_fetch_metadata_rejected_with_trusted_origin(
    tmp_path: Path,
) -> None:
    app, _ = _app(tmp_path, _policy())
    with TestClient(app, base_url="http://localhost:7575") as client:
        response = client.get(
            "/api/app-config",
            headers={
                "Origin": "http://localhost:7575",
                "Sec-Fetch-Site": "same-site",
            },
        )

    assert response.status_code == 403


def test_null_and_duplicate_origins_are_rejected(tmp_path: Path) -> None:
    app, _ = _app(tmp_path, _policy())
    with TestClient(app, base_url="http://localhost:7575") as client:
        null_origin = client.get(
            "/api/app-config",
            headers={"Origin": "null"},
        )
        duplicate_origin = client.get(
            "/api/app-config",
            headers=[
                ("Origin", "http://localhost:7575"),
                ("Origin", "https://attacker.example"),
            ],
        )

    assert null_origin.status_code == 403
    assert duplicate_origin.status_code == 403


def test_authorized_non_browser_request_without_origin_succeeds(
    tmp_path: Path,
) -> None:
    app, _ = _app(tmp_path, _policy(authorization="secret"))
    with TestClient(app, base_url="http://localhost:7575") as client:
        response = client.get(
            "/api/app-config",
            headers={"Authorization": "secret"},
        )
        unauthorized = client.get("/api/app-config")

    assert response.status_code == 200
    assert unauthorized.status_code == 401
    _assert_framing_headers(unauthorized)


def test_authorization_does_not_bypass_origin_validation(
    tmp_path: Path,
) -> None:
    app, _ = _app(tmp_path, _policy(authorization="secret"))
    with TestClient(app, base_url="http://localhost:7575") as client:
        response = client.get(
            "/api/app-config",
            headers={
                "Authorization": "secret",
                "Origin": "https://attacker.example",
            },
        )

    assert response.status_code == 403


def test_authenticated_reverse_proxy_origin_succeeds(tmp_path: Path) -> None:
    policy = _policy(
        bind_host="0.0.0.0",
        trusted_origins=("https://inspect.example",),
        authorization="secret",
    )
    app, _ = _app(tmp_path, policy)
    with TestClient(app, base_url="https://inspect.example") as client:
        response = client.get(
            "/api/app-config",
            headers={
                "Authorization": "secret",
                "Origin": "https://inspect.example",
                "Sec-Fetch-Site": "same-origin",
            },
        )

    assert response.status_code == 200


def test_untrusted_origin_cannot_delete_with_public_frontend_headers(
    tmp_path: Path,
) -> None:
    app, log_dir = _app(tmp_path, _policy())
    fixture = log_dir / "fixture.eval"
    fixture.write_bytes(b"fixture")

    with TestClient(app, base_url="http://localhost:7575") as client:
        response = client.delete(
            f"/api/log-delete/{fixture}",
            headers={
                "Origin": "https://attacker.example",
                VIEW_REQUEST_HEADER: VIEW_REQUEST_HEADER_VALUE,
                "Sec-Fetch-Dest": "empty",
            },
        )

    assert response.status_code == 403
    assert fixture.exists()


def test_local_origin_switch_cannot_delete(tmp_path: Path) -> None:
    app, log_dir = _app(tmp_path, _policy())
    fixture = log_dir / "fixture.eval"
    fixture.write_bytes(b"fixture")

    with TestClient(app, base_url="http://localhost:7575") as client:
        response = client.delete(
            f"/api/log-delete/{fixture}",
            headers={
                "Host": "rebind.test:7575",
                "Origin": "http://rebind.test:7575",
                "Sec-Fetch-Site": "same-origin",
                VIEW_REQUEST_HEADER: VIEW_REQUEST_HEADER_VALUE,
                "Sec-Fetch-Dest": "empty",
            },
        )

    assert response.status_code == 400
    assert fixture.exists()


def test_framing_headers_cover_static_and_error_responses(
    tmp_path: Path,
) -> None:
    app, _ = _app(tmp_path, _policy())
    with TestClient(app, base_url="http://localhost:7575") as client:
        root = client.get("/")
        missing = client.get("/missing")
        forbidden = client.get(
            "/api/app-config",
            headers={"Origin": "https://attacker.example"},
        )

    assert root.status_code == 200
    assert missing.status_code == 404
    assert forbidden.status_code == 403
    _assert_framing_headers(root)
    _assert_framing_headers(missing)
    _assert_framing_headers(forbidden)


_VIEWER_CSP_DIRECTIVES: dict[str, list[str]] = {
    "default-src": ["'none'"],
    "script-src": ["'self'", "'sha256-abc+/='", "'wasm-unsafe-eval'"],
    "worker-src": ["'self'"],
    "style-src-attr": ["'unsafe-inline'"],
    "img-src": ["'self'", "data:"],
}
_VIEWER_CSP = (
    "default-src 'none'; "
    "script-src 'self' 'sha256-abc+/=' 'wasm-unsafe-eval'; "
    "worker-src 'self'; "
    "style-src-attr 'unsafe-inline'; "
    "img-src 'self' data:"
)


def _dist_with_policy(tmp_path: Path, policy_json: str | None) -> Path:
    dist_dir = tmp_path / "dist"
    (dist_dir / "assets").mkdir(parents=True)
    (dist_dir / "index.html").write_text("<html>viewer</html>", encoding="utf-8")
    (dist_dir / "assets" / "worker.js").write_text("", encoding="utf-8")
    if policy_json is not None:
        (dist_dir / CSP_FILENAME).write_text(policy_json, encoding="utf-8")
    return dist_dir


@pytest.mark.parametrize(
    ("policy_json", "viewer_expected"),
    [
        (None, "frame-ancestors 'none'"),
        (
            json.dumps({"version": 1, "directives": _VIEWER_CSP_DIRECTIVES}),
            f"{_VIEWER_CSP}; frame-ancestors 'none'",
        ),
    ],
    ids=["no-policy-file", "policy-file"],
)
def test_viewer_csp_header_scoped_to_viewer_files(
    tmp_path: Path, policy_json: str | None, viewer_expected: str
) -> None:
    dist_dir = _dist_with_policy(tmp_path, policy_json)
    log_dir = tmp_path / "logs"
    log_dir.mkdir()
    app = standalone_view_app(
        log_dir=str(log_dir), network_policy=_policy(), dist_dir=dist_dir
    )
    # Encoded aliases beneath the docs endpoints reach the static mount, which
    # resolves the `..` and serves a viewer file. A bare `/api` isn't under
    # the API mount, so it reaches the static mount too.
    viewer_status = {
        "/": 200,
        "/assets/worker.js": 200,
        "/missing": 404,
        "/docs%2f..%2findex.html": 200,
        "/docs%2F..%2Fassets/worker.js": 200,
        "/docs/oauth2-redirect%2f..%2f..%2findex.html": 200,
        "/redoc%2f..%2findex.html": 200,
        "/openapi.json%2f..%2fassets/worker.js": 200,
        "/api": 404,
    }
    with TestClient(app, base_url="http://localhost:7575") as client:
        viewer = {path: client.get(path) for path in viewer_status}
        # the API mount gets every path beneath it, `..` included
        api_aliases = {
            path: client.get(path)
            for path in ("/api%2f..%2findex.html", "/api/..%2fassets/worker.js")
        }
        non_viewer = {
            path: client.get(path)
            for path in (
                "/api/app-config",
                "/api/docs",
                "/api/openapi.json",
                "/docs",
                "/docs/oauth2-redirect",
                "/redoc",
                "/openapi.json",
            )
        }
        forbidden = client.get(
            "/api/app-config", headers={"Origin": "https://attacker.example"}
        )

    assert {path: r.status_code for path, r in viewer.items()} == viewer_status
    assert all(
        r.status_code == 404 and r.json() == {"detail": "Not Found"}
        for r in api_aliases.values()
    )
    assert all(r.status_code == 200 for r in non_viewer.values())
    assert forbidden.status_code == 403

    # a duplicate header would read back comma-joined, failing equality
    for response in viewer.values():
        assert response.headers["content-security-policy"] == viewer_expected
    for response in [*api_aliases.values(), *non_viewer.values(), forbidden]:
        assert response.headers["content-security-policy"] == "frame-ancestors 'none'"
    for response in [
        *viewer.values(),
        *api_aliases.values(),
        *non_viewer.values(),
        forbidden,
    ]:
        assert response.headers["x-frame-options"] == "DENY"


def test_read_content_security_policy_joins_directives_in_file_order(
    tmp_path: Path,
) -> None:
    dist_dir = _dist_with_policy(
        tmp_path, json.dumps({"version": 1, "directives": _VIEWER_CSP_DIRECTIVES})
    )
    assert read_content_security_policy(dist_dir) == _VIEWER_CSP


def test_read_content_security_policy_allows_value_less_directives(
    tmp_path: Path,
) -> None:
    dist_dir = _dist_with_policy(
        tmp_path,
        json.dumps(
            {
                "version": 1,
                "directives": {
                    "default-src": ["'none'"],
                    "upgrade-insecure-requests": [],
                    "img-src": ["'self'"],
                },
            }
        ),
    )
    assert (
        read_content_security_policy(dist_dir)
        == "default-src 'none'; upgrade-insecure-requests; img-src 'self'"
    )


def test_read_content_security_policy_absent_file_is_none(tmp_path: Path) -> None:
    assert read_content_security_policy(_dist_with_policy(tmp_path, None)) is None


@pytest.mark.parametrize(
    "policy_json",
    [
        "",
        "{not json",
        "[]",
        json.dumps({"directives": {"default-src": ["'none'"]}}),
        json.dumps({"version": 2, "directives": {"default-src": ["'none'"]}}),
        json.dumps({"version": "1", "directives": {"default-src": ["'none'"]}}),
        json.dumps({"version": True, "directives": {"default-src": ["'none'"]}}),
        json.dumps({"version": 1}),
        json.dumps({"version": 1, "directives": {}}),
        json.dumps({"version": 1, "directives": [["default-src", ["'none'"]]]}),
        json.dumps({"version": 1, "directives": {"": ["'none'"]}}),
        json.dumps({"version": 1, "directives": {"default-src": None}}),
        json.dumps({"version": 1, "directives": {"default-src": "'none'"}}),
        json.dumps({"version": 1, "directives": {"default-src": [""]}}),
        json.dumps({"version": 1, "directives": {"default-src": [1]}}),
        json.dumps({"version": 1, "directives": {"default-src": ["'none';"]}}),
        json.dumps({"version": 1, "directives": {"default-src": ["'none',"]}}),
        json.dumps({"version": 1, "directives": {"default-src": ["a\nb"]}}),
        json.dumps({"version": 1, "directives": {"default-src": ["a\u0000"]}}),
        json.dumps({"version": 1, "directives": {"default-src": ["a b"]}}),
        json.dumps({"version": 1, "directives": {"default-src": ["\u00e9"]}}),
        json.dumps({"version": 1, "directives": {"default;src": ["'none'"]}}),
        json.dumps({"version": 1, "directives": {"frame-ancestors": ["'none'"]}}),
        json.dumps(
            {
                "version": 1,
                "directives": {"default-src": ["'none'"], "Default-Src": ["'self'"]},
            }
        ),
        '{"version": 1, "directives": {"img-src": ["data:"], "img-src": ["*"]}}',
    ],
)
def test_malformed_viewer_csp_file_raises(tmp_path: Path, policy_json: str) -> None:
    dist_dir = _dist_with_policy(tmp_path, policy_json)
    with pytest.raises(ContentSecurityPolicyError, match=CSP_FILENAME):
        read_content_security_policy(dist_dir)


def test_malformed_viewer_csp_file_fails_server_startup(tmp_path: Path) -> None:
    dist_dir = _dist_with_policy(tmp_path, json.dumps({"version": 1}))
    log_dir = tmp_path / "logs"
    log_dir.mkdir()
    with pytest.raises(ContentSecurityPolicyError):
        standalone_view_app(
            log_dir=str(log_dir), network_policy=_policy(), dist_dir=dist_dir
        )


def test_unsafe_bind_is_rejected_before_port_acquisition(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    view_module = importlib.import_module("inspect_ai._view.view")
    acquired = False

    def acquire_port(_app_dir: Path, _port: int) -> None:
        nonlocal acquired
        acquired = True

    monkeypatch.setattr(view_module, "init_dotenv", lambda: None)
    monkeypatch.setattr(view_module, "init_logger", lambda _level: None)
    monkeypatch.setattr(view_module, "view_acquire_port", acquire_port)

    with pytest.raises(ViewerNetworkPolicyError):
        view_module.view(
            log_dir=str(tmp_path),
            host="0.0.0.0",
            trusted_origins=("http://192.0.2.10:7575",),
        )

    assert acquired is False


def test_existing_view_positional_parameter_order_is_preserved() -> None:
    view_module = importlib.import_module("inspect_ai._view.view")
    assert list(inspect.signature(view_module.view).parameters)[:7] == [
        "log_dir",
        "recursive",
        "host",
        "port",
        "authorization",
        "log_level",
        "fs_options",
    ]
    assert list(inspect.signature(view_server).parameters)[:7] == [
        "log_dir",
        "recursive",
        "host",
        "port",
        "authorization",
        "fs_options",
        "generate_direct_urls",
    ]


_PROXY_ORIGIN = "https://inspect.example"


@pytest.mark.parametrize(
    ("bind_host", "authorization", "unsafe", "requested", "restricted"),
    [
        # loopback, no authorization: always restricted
        ("127.0.0.1", None, False, None, True),
        ("127.0.0.1", None, False, True, True),
        # loopback with authorization (the VS Code extension): unrestricted
        # unless the restriction is asked for
        ("127.0.0.1", "secret", False, None, False),
        ("localhost", "secret", False, None, False),
        ("::1", "secret", False, None, False),
        ("127.0.0.1", "secret", False, False, False),
        ("127.0.0.1", "secret", False, True, True),
        # beyond loopback: always restricted
        ("192.0.2.10", "secret", False, None, True),
        ("192.0.2.10", "secret", False, True, True),
        ("0.0.0.0", "secret", False, None, True),
        ("0.0.0.0", "secret", False, True, True),
        ("192.0.2.10", None, True, None, True),
        ("0.0.0.0", None, True, None, True),
    ],
)
def test_log_dir_restriction_resolution(
    bind_host: str,
    authorization: str | None,
    unsafe: bool,
    requested: bool | None,
    restricted: bool,
) -> None:
    policy = _policy(
        bind_host=bind_host,
        # only a wildcard bind needs a trusted origin; on loopback one would
        # itself turn the restriction on (tested below)
        trusted_origins=(_PROXY_ORIGIN,) if bind_host == "0.0.0.0" else (),
        authorization=authorization,
        unsafe_allow_unauthenticated=unsafe,
        restrict_to_log_dir=requested,
    )
    assert policy.restrict_to_log_dir is restricted


@pytest.mark.parametrize(
    ("trusted_origins", "trusted_hosts"),
    [
        ((_PROXY_ORIGIN,), ()),
        ((), ("inspect.example",)),
    ],
)
def test_trusted_origin_or_host_keeps_authorized_loopback_restricted(
    trusted_origins: tuple[str, ...], trusted_hosts: tuple[str, ...]
) -> None:
    """A trusted origin or host means something other than the editor is a client."""
    default = _policy(
        authorization="secret",
        trusted_origins=trusted_origins,
        trusted_hosts=trusted_hosts,
    )
    lifted = _policy(
        authorization="secret",
        trusted_origins=trusted_origins,
        trusted_hosts=trusted_hosts,
        restrict_to_log_dir=False,
    )
    assert default.restrict_to_log_dir is True
    assert lifted.restrict_to_log_dir is False


@pytest.mark.parametrize(
    ("bind_host", "authorization", "restricted"),
    [
        ("0.0.0.0", "secret", True),
        ("192.0.2.10", "secret", True),
        ("127.0.0.1", None, True),
        ("127.0.0.1", "secret", False),
    ],
)
def test_policy_built_directly_cannot_lift_the_restriction_elsewhere(
    bind_host: str, authorization: str | None, restricted: bool
) -> None:
    policy = ViewerNetworkPolicy(
        bind_host=bind_host,
        port=7575,
        trusted_hosts=frozenset(),
        trusted_origins=frozenset(),
        authorization=authorization,
        restrict_to_log_dir=False,
    )
    assert serves_only_log_dir(policy) is restricted


@pytest.mark.parametrize(
    ("bind_host", "authorization", "unsafe"),
    [
        ("127.0.0.1", None, False),
        ("192.0.2.10", "secret", False),
        ("0.0.0.0", "secret", False),
        ("192.0.2.10", None, True),
    ],
)
def test_log_dir_restriction_can_only_be_lifted_on_authorized_loopback(
    bind_host: str, authorization: str | None, unsafe: bool
) -> None:
    with pytest.raises(ViewerNetworkPolicyError, match="log directory"):
        _policy(
            bind_host=bind_host,
            trusted_origins=(_PROXY_ORIGIN,),
            authorization=authorization,
            unsafe_allow_unauthenticated=unsafe,
            restrict_to_log_dir=False,
        )


def test_policy_built_directly_is_restricted_to_its_log_dir() -> None:
    policy = ViewerNetworkPolicy(
        bind_host="127.0.0.1",
        port=7575,
        trusted_hosts=frozenset(),
        trusted_origins=frozenset(),
        authorization="secret",
    )
    assert policy.restrict_to_log_dir is True


def _outside_requests(
    client: TestClient, outside_dir: Path, headers: dict[str, str]
) -> dict[str, int]:
    """Status of each kind of request for a path outside the log directory."""
    outside_file = outside_dir / "outside.eval"
    mutating = {
        **headers,
        VIEW_REQUEST_HEADER: VIEW_REQUEST_HEADER_VALUE,
        "Sec-Fetch-Dest": "empty",
    }
    return {
        "log": client.get(f"/api/logs/{outside_file}", headers=headers).status_code,
        "log-size": client.get(
            f"/api/log-size/{outside_file}", headers=headers
        ).status_code,
        "log-download": client.get(
            f"/api/log-download/{outside_file}", headers=headers
        ).status_code,
        "log-bytes": client.get(
            f"/api/log-bytes/{outside_file}",
            params={"start": 0, "end": 3},
            headers=headers,
        ).status_code,
        "log-files": client.get(
            "/api/log-files", params={"log_dir": str(outside_dir)}, headers=headers
        ).status_code,
        "logs": client.get(
            "/api/logs", params={"log_dir": str(outside_dir)}, headers=headers
        ).status_code,
        "log-dir": client.get(
            "/api/log-dir", params={"log_dir": str(outside_dir)}, headers=headers
        ).status_code,
        "log-edit": client.post(
            f"/api/log-edit/{outside_file}",
            json={"edits": [], "provenance": {"author": "tester"}},
            headers=mutating,
        ).status_code,
        "log-delete": client.delete(
            f"/api/log-delete/{outside_file}", headers=mutating
        ).status_code,
        "remote-download": client.get(
            "/api/log-download/https://example.invalid/outside.eval", headers=headers
        ).status_code,
        "remote-list": client.get(
            "/api/log-files",
            params={"log_dir": "s3://example-bucket/logs"},
            headers=headers,
        ).status_code,
    }


def _outside_dir(tmp_path: Path) -> Path:
    outside_dir = tmp_path / "outside"
    outside_dir.mkdir()
    (outside_dir / "outside.eval").write_bytes(b"outside")
    return outside_dir


def test_authorized_requests_beyond_loopback_are_restricted_to_the_log_dir(
    tmp_path: Path,
) -> None:
    policy = _policy(
        bind_host="0.0.0.0",
        trusted_origins=(_PROXY_ORIGIN,),
        authorization="secret",
    )
    app, log_dir = _app(tmp_path, policy)
    (log_dir / "inside.eval").write_bytes(b"inside")
    outside_dir = _outside_dir(tmp_path)
    headers = {"Authorization": "secret"}

    with TestClient(app, base_url=_PROXY_ORIGIN) as client:
        statuses = _outside_requests(client, outside_dir, headers)
        inside = client.get(
            f"/api/log-download/{log_dir / 'inside.eval'}", headers=headers
        )
        listing = client.get("/api/log-files", headers=headers)

    assert statuses == dict.fromkeys(statuses, 403)
    assert (outside_dir / "outside.eval").read_bytes() == b"outside"
    assert inside.status_code == 200
    assert inside.content == b"inside"
    assert listing.status_code == 200


def test_authorized_loopback_requests_reach_other_directories_by_default(
    tmp_path: Path,
) -> None:
    """The VS Code extension opens logs wherever the user asks."""
    app, _ = _app(tmp_path, _policy(authorization="secret"))
    outside_dir = _outside_dir(tmp_path)
    headers = {"Authorization": "secret"}

    with TestClient(app, base_url="http://localhost:7575") as client:
        download = client.get(
            f"/api/log-download/{outside_dir / 'outside.eval'}", headers=headers
        )
        listing = client.get(
            "/api/log-files", params={"log_dir": str(outside_dir)}, headers=headers
        )

    assert download.status_code == 200
    assert download.content == b"outside"
    assert listing.status_code == 200
    assert "outside.eval" in listing.text


def test_authorized_loopback_requests_are_restricted_when_asked(
    tmp_path: Path,
) -> None:
    policy = _policy(authorization="secret", restrict_to_log_dir=True)
    app, log_dir = _app(tmp_path, policy)
    (log_dir / "inside.eval").write_bytes(b"inside")
    outside_dir = _outside_dir(tmp_path)
    headers = {"Authorization": "secret"}

    with TestClient(app, base_url="http://localhost:7575") as client:
        statuses = _outside_requests(client, outside_dir, headers)
        inside = client.get(
            f"/api/log-download/{log_dir / 'inside.eval'}", headers=headers
        )

    assert statuses == dict.fromkeys(statuses, 403)
    assert (outside_dir / "outside.eval").read_bytes() == b"outside"
    assert inside.status_code == 200


def _b64(path: object) -> str:
    return base64.urlsafe_b64encode(str(path).encode()).decode().rstrip("=")


def _restricted_app(tmp_path: Path) -> tuple[ASGIApp, Path, Path]:
    policy = _policy(
        bind_host="0.0.0.0",
        trusted_origins=(_PROXY_ORIGIN,),
        authorization="secret",
    )
    app, log_dir = _app(tmp_path, policy)
    return app, log_dir, _outside_dir(tmp_path)


class _ScoutStore:
    """Stands in for Scout's search stores, which live in the user's data dir."""

    def __enter__(self) -> "_ScoutStore":
        return self

    def __exit__(self, *args: object) -> None:
        pass

    def get(self, key: str) -> str:
        return '{"value": "found"}'

    def list_by_prefix(self, prefix: str) -> list[tuple[str, str]]:
        return []


@pytest.fixture
def scout_stores(monkeypatch: pytest.MonkeyPatch) -> None:
    search = pytest.importorskip("inspect_scout._view._api_v2_search")
    monkeypatch.setattr(search, "_search_result_store", _ScoutStore)
    monkeypatch.setattr(search, "_search_input_store", _ScoutStore)


def test_scout_search_is_restricted_to_the_log_dir(
    scout_stores: None, tmp_path: Path
) -> None:
    app, log_dir, outside_dir = _restricted_app(tmp_path)
    headers = {"Authorization": "secret"}
    mutating = {**headers, VIEW_REQUEST_HEADER: VIEW_REQUEST_HEADER_VALUE}

    with TestClient(app, base_url=_PROXY_ORIGIN) as client:
        search = client.post(
            f"/api/scout/transcripts/{_b64(outside_dir)}/any/search",
            json={"type": "grep", "query": "outside"},
            headers=mutating,
        )
        statuses = {
            name: client.get(f"/api/scout{path}", headers=headers).status_code
            for name, path in {
                "inside": f"/transcripts/{_b64(log_dir)}/any/searches/any",
                "inside, as listed": (
                    f"/transcripts/{_b64(log_dir.as_uri())}/any/searches/any"
                ),
                "outside": f"/transcripts/{_b64(outside_dir)}/any/searches/any",
                # not base64, and base64 of bytes that are not text
                "undecodable": "/transcripts/a/any/searches/any",
                "not text": "/transcripts/_w/any/searches/any",
                # other people reach a proxied viewer, and this list is not
                # kept per directory
                "search history": "/searches?type=grep",
            }.items()
        }

    assert search.status_code == 403
    assert statuses == {
        "inside": 200,
        "inside, as listed": 200,
        "outside": 403,
        "undecodable": 403,
        "not text": 403,
        "search history": 403,
    }


def test_scout_search_history_is_served_to_a_local_only_viewer(
    scout_stores: None, tmp_path: Path
) -> None:
    app, _ = _app(tmp_path, _policy())
    outside_dir = _outside_dir(tmp_path)

    with TestClient(app, base_url="http://localhost:7575") as client:
        history = client.get("/api/scout/searches?type=grep")
        outside = client.get(
            f"/api/scout/transcripts/{_b64(outside_dir)}/any/searches/any"
        )

    assert history.status_code == 200
    assert outside.status_code == 403


@pytest.mark.parametrize(
    "policy",
    [
        # reached through a trusted origin, though bound to loopback
        {"trusted_origins": (_PROXY_ORIGIN,), "authorization": "secret"},
        # reachable from other machines, with no authorization
        {
            "bind_host": "0.0.0.0",
            "trusted_hosts": ("viewer.example:7575",),
            "unsafe_allow_unauthenticated": True,
        },
    ],
    ids=["authorized on loopback", "unauthenticated beyond loopback"],
)
def test_restricted_viewer_refuses_scout_search_history_unless_it_is_local_only(
    scout_stores: None, tmp_path: Path, policy: dict[str, Any]
) -> None:
    app, _ = _app(tmp_path, _policy(**policy))
    headers = {"Authorization": policy.get("authorization", "")}
    origin = (
        _PROXY_ORIGIN if "trusted_origins" in policy else "http://viewer.example:7575"
    )

    with TestClient(app, base_url=origin) as client:
        history = client.get("/api/scout/searches?type=grep", headers=headers)
        log_dir = client.get("/api/log-dir", headers=headers)

    assert log_dir.status_code == 200
    assert history.status_code == 403


def test_scout_search_history_is_recognized_when_the_app_is_mounted_with_a_parameter(
    scout_stores: None, tmp_path: Path
) -> None:
    api = fastapi_server.view_server_app(
        access_policy=fastapi_server.OnlyDirAccessPolicy(str(tmp_path)),
        default_dir=str(tmp_path),
    )
    outer = Starlette(routes=[Mount("/tenants/{tenant}", app=api)])

    with TestClient(outer) as client:
        history = client.get("/tenants/one/scout/searches?type=grep")
        outside = client.get(
            f"/tenants/one/scout/transcripts/{_b64(tmp_path.parent)}/any/searches/any"
        )

    assert history.status_code == 200
    assert outside.status_code == 403


@pytest.mark.parametrize("name", ["plain", "my logs", "Über", "a+b"])
def test_scout_directory_is_also_checked_by_its_file_uri(
    tmp_path: Path, name: str
) -> None:
    directory = tmp_path / name
    directory.mkdir()
    # the name a listing gives the directory
    listed = filesystem(str(directory)).path_as_uri(str(directory))

    class ListedNamesOnly:
        """An embedder's policy that knows the directory by its listed name."""

        async def can_read(self, request: Request, file: str) -> bool:
            return file == listed

        can_list = can_delete = can_write = can_read

    api = FastAPI()
    check = fastapi_server._scout_dir_access(ListedNamesOnly(), "/scout", True)
    api.include_router(
        _fake_scout_router(), prefix="/scout", dependencies=[Depends(check)]
    )

    with TestClient(api) as client:
        inside = client.get(f"/scout/transcripts/{_b64(directory)}/id/searches/sid")
        outside = client.get(f"/scout/transcripts/{_b64(tmp_path)}/id/searches/sid")

        chain = client.get(
            f"/scout/transcripts/{_b64(f'{directory}::memory')}/id/searches/sid"
        )

    assert inside.status_code == 200
    assert outside.status_code == 403
    assert chain.status_code == 403


def _fake_scout_router() -> APIRouter:
    router = APIRouter()

    @router.get("/recent")
    async def recent() -> str:
        return "recent"

    @router.get("/transcripts/{dir}/{id}/searches/{search_id}")
    async def saved(dir: str, id: str, search_id: str) -> str:
        return "saved"

    @router.get("/other/{location}")
    async def other(location: str) -> str:
        return "other"

    return router


def test_scout_routes_are_checked_by_the_directory_they_name(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(fastapi_server, "get_scout_search_router", _fake_scout_router)
    app, log_dir, outside_dir = _restricted_app(tmp_path)
    headers = {"Authorization": "secret"}

    with TestClient(app, base_url=_PROXY_ORIGIN) as client:
        statuses = {
            name: client.get(f"/api/scout{path}", headers=headers).status_code
            for name, path in {
                "no directory": "/recent",
                "inside": f"/transcripts/{_b64(log_dir)}/id/searches/sid",
                "outside": f"/transcripts/{_b64(outside_dir)}/id/searches/sid",
                # a route this viewer cannot check is refused, not served
                "unknown shape": f"/other/{_b64(log_dir)}",
            }.items()
        }

    assert statuses == {
        "no directory": 403,
        "inside": 200,
        "outside": 403,
        "unknown shape": 403,
    }


def test_scout_routes_are_unchecked_on_an_unrestricted_viewer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(fastapi_server, "get_scout_search_router", _fake_scout_router)
    app, _ = _app(tmp_path, _policy(authorization="secret"))
    outside_dir = _outside_dir(tmp_path)

    with TestClient(app, base_url="http://localhost:7575") as client:
        response = client.get(
            f"/api/scout/transcripts/{_b64(outside_dir)}/id/searches/sid",
            headers={"Authorization": "secret"},
        )

    assert response.status_code == 200


def test_refused_request_creates_no_filesystem(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app, log_dir, _ = _restricted_app(tmp_path)
    created: list[str] = []

    def record(path: str, *args: object, **kwargs: object) -> None:
        created.append(path)
        raise AssertionError(f"filesystem created for {path}")

    # the policy's own filesystem exists by now; nothing else may be created
    monkeypatch.setattr(fastapi_server, "filesystem", record)
    ftp = importlib.import_module("fsspec.implementations.ftp")
    monkeypatch.setattr(ftp.FTPFileSystem, "__init__", record)
    headers = {"Authorization": "secret"}

    with TestClient(app, base_url=_PROXY_ORIGIN) as client:
        statuses = [
            client.get(
                "/api/log-dir", params={"log_dir": location}, headers=headers
            ).status_code
            for location in [
                "ftp://192.0.2.1/logs",
                "s3://example-bucket/logs",
                f"simplecache::file://{log_dir}",
                f"local://{tmp_path}/outside",
            ]
        ]

    assert statuses == [403, 403, 403, 403]
    assert created == []


def _escapes_kept(location: str) -> str:
    """`location` as a URL path segment that reaches the access check as written.

    Between this test's client and the route handler a requested path is
    decoded three times before the check, so the percent-escapes in
    `location` need three more layers to survive.
    """
    return quote(quote(quote(location, safe=""), safe=""), safe="")


@pytest.mark.parametrize("route", ["log-download", "log-bytes"])
def test_path_that_decodes_to_a_file_outside_the_log_dir_is_refused(
    tmp_path: Path, route: str
) -> None:
    app, log_dir, _ = _restricted_app(tmp_path)
    # a folder literally named with a percent-escape, holding a file with the
    # name of one outside the log directory
    (log_dir / "%2e%2e").mkdir()
    (log_dir / "%2e%2e" / "secret.eval").write_bytes(b"inside")
    (tmp_path / "secret.eval").write_bytes(b"outside")
    location = f"file://{log_dir.as_posix()}/%2e%2e/secret.eval"

    with TestClient(app, base_url=_PROXY_ORIGIN) as client:
        response = client.get(
            f"/api/{route}/{_escapes_kept(location)}",
            params={"start": 0, "end": 6} if route == "log-bytes" else None,
            headers={"Authorization": "secret"},
        )

    assert response.status_code == 403
    assert b"outside" not in response.content


@pytest.mark.parametrize("route", ["log-download", "log-bytes"])
def test_path_that_decodes_to_another_file_in_the_log_dir_is_served(
    tmp_path: Path, route: str
) -> None:
    app, log_dir, _ = _restricted_app(tmp_path)
    (log_dir / "a%20b.eval").write_bytes(b"literal")
    (log_dir / "a b.eval").write_bytes(b"decoded")
    location = f"file://{log_dir.as_posix()}/a%20b.eval"

    with TestClient(app, base_url=_PROXY_ORIGIN) as client:
        response = client.get(
            f"/api/{route}/{_escapes_kept(location)}",
            params={"start": 0, "end": 7} if route == "log-bytes" else None,
            headers={"Authorization": "secret"},
        )

    assert response.status_code == 200
    assert response.content == b"decoded"


_AZURE_DIR = "abfss://container@account.dfs.core.windows.net/logs"


def _fsspec_config() -> dict[str, Any]:
    """The configuration fsspec reads for itself, which a machine may have set."""
    conf: dict[str, Any] = importlib.import_module("fsspec.config").conf
    return conf


@pytest.fixture
def no_azure_environment(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    adlfs = pytest.importorskip("adlfs")
    for name in list(os.environ):
        if name.startswith("AZURE_"):
            monkeypatch.delenv(name)
    for protocol in adlfs.AzureBlobFileSystem.protocol:
        monkeypatch.delitem(_fsspec_config(), protocol, raising=False)
    # filesystems are cached by their arguments, not by the environment
    adlfs.AzureBlobFileSystem.clear_instance_cache()
    yield
    adlfs.AzureBlobFileSystem.clear_instance_cache()


_AZURE_CONNECTION_STRING = (
    "DefaultEndpointsProtocol=https;AccountName=account;AccountKey=a2V5;"
    "EndpointSuffix=core.windows.net"
)


@pytest.mark.parametrize(
    "environment",
    [
        {},
        {"AZURE_STORAGE_ACCOUNT_NAME": "account"},
        {"AZURE_STORAGE_CONNECTION_STRING": _AZURE_CONNECTION_STRING},
    ],
    ids=["url only", "account in environment", "connection string"],
)
def test_azure_requests_are_restricted_to_the_log_dirs_account(
    no_azure_environment: None,
    monkeypatch: pytest.MonkeyPatch,
    environment: dict[str, str],
) -> None:
    for name, value in environment.items():
        monkeypatch.setenv(name, value)
    policy = fastapi_server.OnlyDirAccessPolicy(_AZURE_DIR)

    def allowed(location: str) -> bool:
        return policy._validate_log_dir(location)

    assert allowed(f"{_AZURE_DIR}/a.eval")
    assert allowed("abfs://container@account.dfs.core.windows.net/logs/a.eval")
    assert allowed("abfss://container@ACCOUNT.dfs.core.windows.net/logs/a.eval")
    # names listed from the directory carry no account: they are the log
    # directory's own
    assert allowed("abfs://container/logs")
    assert allowed("abfs://container/logs/a.eval")
    assert allowed("az://container/logs/a.eval")
    assert not allowed("abfss://container@other.dfs.core.windows.net/logs/a.eval")
    assert not allowed("abfss://other@account.dfs.core.windows.net/logs/a.eval")
    assert not allowed("abfs://other/logs/a.eval")
    assert not allowed("abfs://container/logs2/a.eval")


def test_azure_name_without_an_account_is_refused_once_the_environment_names_another(
    no_azure_environment: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    policy = fastapi_server.OnlyDirAccessPolicy(_AZURE_DIR)
    # such a name would now be opened on the environment's account
    monkeypatch.setenv("AZURE_STORAGE_ACCOUNT_NAME", "other")

    assert not policy._validate_log_dir("abfs://container/logs/a.eval")
    assert policy._validate_log_dir(f"{_AZURE_DIR}/a.eval")


def test_azure_name_without_an_account_is_refused_when_fsspec_is_configured_with_another(
    no_azure_environment: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    policy = fastapi_server.OnlyDirAccessPolicy(_AZURE_DIR)
    # fsspec would open such a name on the account its configuration gives
    monkeypatch.setitem(_fsspec_config(), "abfs", {"account_name": "other"})

    assert not policy._validate_log_dir("abfs://container/logs/a.eval")
    assert policy._validate_log_dir(f"{_AZURE_DIR}/a.eval")


def test_ftp_requests_are_restricted_to_the_log_dirs_host_and_port(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # constructing the log directory's filesystem connects to the server
    monkeypatch.setattr(ftplib.FTP, "connect", lambda *args, **kwargs: "")
    monkeypatch.setattr(ftplib.FTP, "login", lambda *args, **kwargs: "")
    monkeypatch.delitem(_fsspec_config(), "ftp", raising=False)
    policy = fastapi_server.OnlyDirAccessPolicy("ftp://host:2121/logs")

    assert policy._validate_log_dir("ftp://host:2121/logs/a.eval")
    assert policy._validate_log_dir("ftp://HOST:2121/logs/a.eval")
    # with no port named, the filesystem would connect to its default one
    assert not policy._validate_log_dir("ftp://host/logs/a.eval")
    assert not policy._validate_log_dir("ftp://host:21/logs/a.eval")
    assert not policy._validate_log_dir("ftp://other:2121/logs/a.eval")

    # user names and passwords are compared exactly, unlike host names
    login = fastapi_server.OnlyDirAccessPolicy("ftp://alice:Secret.@host/logs")
    assert login._validate_log_dir("ftp://alice:Secret.@HOST/logs/a.eval")
    assert not login._validate_log_dir("ftp://Alice:Secret.@host/logs/a.eval")
    assert not login._validate_log_dir("ftp://alice:secret@host/logs/a.eval")

    default_port = fastapi_server.OnlyDirAccessPolicy("ftp://host/logs")
    assert default_port._validate_log_dir("ftp://host/logs/a.eval")
    assert default_port._validate_log_dir("ftp://host:21/logs/a.eval")
    assert not default_port._validate_log_dir("ftp://host:2121/logs/a.eval")


@pytest.mark.parametrize("parent", ["%2e%2e", "%2E.", ".%2e", "%252e%252e"])
def test_remote_path_whose_escapes_hide_a_parent_segment_is_refused(
    parent: str,
) -> None:
    policy = fastapi_server.OnlyDirAccessPolicy("https://example.com/logs")

    assert policy._validate_log_dir("https://example.com/logs/a%20b.eval")
    assert policy._validate_log_dir("https://example.com/logs/sub/", opened=False)
    assert not policy._validate_log_dir(
        f"https://example.com/logs/{parent}/other/a.eval"
    )
    assert not policy._validate_log_dir(
        f"https://example.com/logs/{parent}/other", opened=False
    )


def test_log_named_with_a_double_colon_is_served(tmp_path: Path) -> None:
    app, log_dir, _ = _restricted_app(tmp_path)
    (log_dir / "suite::case.eval").write_bytes(b"inside")
    location = f"{log_dir.as_uri()}/suite::case.eval"

    with TestClient(app, base_url=_PROXY_ORIGIN) as client:
        response = client.get(
            f"/api/log-download/{quote(location, safe='')}",
            headers={"Authorization": "secret"},
        )

    assert (response.status_code, response.content) == (200, b"inside")


@pytest.mark.parametrize("host", ["example.com", "[::1]:8080"])
def test_remote_log_named_with_a_double_colon_is_allowed(host: str) -> None:
    policy = fastapi_server.OnlyDirAccessPolicy(f"http://{host}/logs")

    for name in ["a.eval", "task::taskid.eval", "sub/task::taskid.eval"]:
        assert policy._validate_log_dir(f"http://{host}/logs/{name}"), name
    assert not policy._validate_log_dir(f"http://{host}/logs/a.eval::s3://bucket/k")
    assert not policy._validate_log_dir(f"http://{host}/other/task::taskid.eval")


def test_name_with_a_double_colon_is_also_checked_up_to_it(tmp_path: Path) -> None:
    log_dir = tmp_path / "logs"
    log_dir.mkdir()
    (tmp_path / "outside.json").write_text("{}")
    (log_dir / "suite").symlink_to(tmp_path / "outside.json")
    policy = fastapi_server.OnlyDirAccessPolicy(str(log_dir))

    assert policy._validate_log_dir(f"{log_dir.as_uri()}/other::case.json")
    # a reader that stops at the `::` would open the link's target
    assert not policy._validate_log_dir(f"{log_dir.as_uri()}/suite::case.json")
    assert not policy._validate_log_dir(f"{log_dir}/suite::case.json")


@pytest.mark.parametrize(
    "chain",
    [
        "simplecache::{dir}/a.eval",
        "{dir}/a.eval::s3://bucket/key",
        "{dir}/a.eval::memory",
        "{dir}/a.eval::cached",
    ],
)
def test_name_fsspec_reads_as_a_chain_of_filesystems_is_refused(
    tmp_path: Path, chain: str
) -> None:
    log_dir = tmp_path / "logs"
    log_dir.mkdir()
    policy = fastapi_server.OnlyDirAccessPolicy(str(log_dir))

    assert policy._validate_log_dir(f"{log_dir.as_uri()}/suite::case.eval")
    assert not policy._validate_log_dir(chain.format(dir=log_dir.as_uri()))


def test_home_relative_name_is_checked_as_the_readers_open_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "home"
    (home / "logs").mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.chdir(tmp_path)
    policy = fastapi_server.OnlyDirAccessPolicy(str(home / "logs"))

    assert policy._validate_log_dir(f"{home}/logs/a.eval")
    # the filesystem expands `~`; a reader would open `./~/logs/a.eval`
    assert not policy._validate_log_dir("~/logs/a.eval")


def test_local_scheme_readers_do_not_strip_is_not_opened(tmp_path: Path) -> None:
    log_dir = tmp_path / "logs"
    log_dir.mkdir()
    policy = fastapi_server.OnlyDirAccessPolicy(str(log_dir))

    assert policy._validate_log_dir(f"{log_dir.as_uri()}/a.eval")
    # `local://` names the same filesystem, but the readers that take a
    # `file://` URL apart would open this one as a relative path
    assert not policy._validate_log_dir(f"local://{log_dir}/a.eval")


def test_policy_allows_the_name_the_filesystem_reports_for_the_log_dir(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pytest.importorskip("s3fs")
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "key")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "secret")
    given = "s3:///bucket/logs"
    fs = filesystem(given)
    policy = fastapi_server.OnlyDirAccessPolicy(
        fs.dir_location(given), listed_as="s3://bucket/logs"
    )

    for location in [
        given,
        f"{given}/a.eval",
        "s3://bucket/logs",
        "s3://bucket/logs/a.eval",
    ]:
        assert policy._validate_log_dir(location), location
        assert policy._validate_log_dir(location, opened=False), location
    for location in ["s3://bucket/logs2/a.eval", "s3://bucket", "s3:///other/logs"]:
        assert not policy._validate_log_dir(location), location


def test_azure_dir_named_without_an_account_takes_it_from_the_environment(
    no_azure_environment: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AZURE_STORAGE_ACCOUNT_NAME", "account")
    policy = fastapi_server.OnlyDirAccessPolicy("az://container/logs")

    assert policy._validate_log_dir("abfs://container/logs/a.eval")
    assert policy._validate_log_dir(f"{_AZURE_DIR}/a.eval")
    assert not policy._validate_log_dir(
        "abfss://container@other.dfs.core.windows.net/logs/a.eval"
    )


def test_restricted_azure_viewer_lists_its_log_dir_by_the_listed_name(
    no_azure_environment: None, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    listed: list[str] = []

    async def list_files(log_dir: str, **kwargs: Any) -> LogFilesResponse:
        listed.append(log_dir)
        return LogFilesResponse(response_type="full", files=[])

    monkeypatch.setattr(fastapi_server, "get_log_files", list_files)
    app = standalone_view_app(
        # the name listings use, and the URL the viewer was started with
        log_dir="abfs://container/logs",
        access_dir=_AZURE_DIR,
        network_policy=_policy(
            bind_host="0.0.0.0",
            trusted_origins=(_PROXY_ORIGIN,),
            authorization="secret",
        ),
        fs_options={"account_name": "account"},
        dist_dir=_dist_with_policy(tmp_path, None),
    )
    headers = {"Authorization": "secret"}

    with TestClient(app, base_url=_PROXY_ORIGIN) as client:
        default = client.get("/api/log-files", headers=headers)
        log_dir = client.get("/api/log-dir", headers=headers)
        other_account = client.get(
            "/api/log-files",
            params={"log_dir": "abfss://container@other.dfs.core.windows.net/logs"},
            headers=headers,
        )

    assert (default.status_code, log_dir.status_code) == (200, 200)
    assert other_account.status_code == 403
    assert listed == ["abfs://container/logs"]


def test_restricted_viewer_starts_on_an_azure_dir_whose_url_names_the_account(
    no_azure_environment: None, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:

    class Listed(FileSystem):
        """The directory exists, and is listed without its account."""

        def exists(self, path: str) -> bool:
            return True

        def info(self, path: str, **kwargs: dict[str, Any]) -> FileInfo:
            return FileInfo(
                name="abfs://container/logs", type="directory", size=0, mtime=None
            )

    monkeypatch.setattr(
        fastapi_server, "filesystem", lambda path: Listed(filesystem(path).fs)
    )
    built: dict[str, object] = {}
    standalone = fastapi_server.standalone_view_app

    class Built(Exception):
        pass

    def build(**kwargs: Any) -> ASGIApp:
        built.update(kwargs)
        standalone(**{**kwargs, "dist_dir": _dist_with_policy(tmp_path, None)})
        raise Built()

    monkeypatch.setattr(fastapi_server, "standalone_view_app", build)

    with pytest.raises(Built):
        view_server(
            log_dir=_AZURE_DIR,
            network_policy=_policy(
                bind_host="0.0.0.0",
                trusted_origins=(_PROXY_ORIGIN,),
                authorization="secret",
            ),
        )

    # listings name the directory without its account; the access policy
    # keeps the URL that carries it
    assert built["log_dir"] == "abfs://container/logs"
    assert built["access_dir"] == _AZURE_DIR


def test_empty_authorization_does_not_lift_the_restriction() -> None:
    policy = ViewerNetworkPolicy(
        bind_host="127.0.0.1",
        port=7575,
        trusted_hosts=frozenset(),
        trusted_origins=frozenset(),
        authorization="",
        restrict_to_log_dir=False,
    )
    assert serves_only_log_dir(policy) is True


def test_new_view_parameters_follow_the_existing_ones() -> None:
    view_module = importlib.import_module("inspect_ai._view.view")
    assert list(inspect.signature(view_module.view).parameters) == [
        "log_dir",
        "recursive",
        "host",
        "port",
        "authorization",
        "log_level",
        "fs_options",
        "trusted_origins",
        "trusted_hosts",
        "unsafe_allow_unauthenticated",
        "show_shards",
        "trust_content",
        "restrict_to_log_dir",
    ]
    assert list(inspect.signature(view_server).parameters) == [
        "log_dir",
        "recursive",
        "host",
        "port",
        "authorization",
        "fs_options",
        "generate_direct_urls",
        "trusted_origins",
        "trusted_hosts",
        "unsafe_allow_unauthenticated",
        "network_policy",
        "show_shards",
        "trust_content",
        "restrict_to_log_dir",
    ]


def _served_log_dir(directory: Path) -> str:
    """The log directory as `view_server()` hands it to the app."""
    return filesystem(str(directory)).info(str(directory)).name


_AS_WRITTEN = ["plain", "with space", "percent%sign", "Über", "a+b", "a&b=c"]
# `local_path()` reads these as an escape, a fragment and a query
_REINTERPRETED = ["escape%41dir", "hash#dir", "query?dir"]


@pytest.mark.parametrize("name", _AS_WRITTEN + _REINTERPRETED)
@pytest.mark.parametrize("restricted_by", ["no authorization", "proxy"])
def test_viewer_lists_a_log_dir_whatever_its_name(
    tmp_path: Path, name: str, restricted_by: str
) -> None:
    directory = tmp_path / name / "logs"
    directory.mkdir(parents=True)
    (directory / "a.eval").write_bytes(b"inside")
    (tmp_path / "dist").mkdir()
    (tmp_path / "dist" / "index.html").write_text("viewer")
    proxied = restricted_by == "proxy"
    app = standalone_view_app(
        log_dir=_served_log_dir(directory),
        network_policy=(
            _policy(
                bind_host="0.0.0.0",
                trusted_origins=(_PROXY_ORIGIN,),
                authorization="secret",
            )
            if proxied
            else _policy()
        ),
        dist_dir=tmp_path / "dist",
    )
    headers = {"Authorization": "secret"} if proxied else {}
    base_url = _PROXY_ORIGIN if proxied else "http://localhost:7575"

    with TestClient(app, base_url=base_url) as client:
        files = client.get("/api/log-files", headers=headers)
        listing = client.get("/api/logs", headers=headers)
        log_dir = client.get("/api/log-dir", headers=headers)
        names = [entry["name"] for entry in files.json()["files"]]
        download = client.get(
            f"/api/log-download/{quote(names[0], safe='')}", headers=headers
        )

    assert (files.status_code, listing.status_code, log_dir.status_code) == (
        200,
        200,
        200,
    )
    assert names == [f"{_served_log_dir(directory)}/a.eval"]
    if name in _AS_WRITTEN:
        assert (download.status_code, download.content) == (200, b"inside")
    else:
        # as before this change: the readers would open another path
        assert download.status_code == 403


@pytest.mark.parametrize("name", _AS_WRITTEN + _REINTERPRETED)
def test_policy_allows_the_names_a_local_log_dir_is_listed_by(
    tmp_path: Path, name: str
) -> None:
    directory = tmp_path / name
    directory.mkdir()
    served = _served_log_dir(directory)
    policy = fastapi_server.OnlyDirAccessPolicy(served)

    for listed in [served, str(directory), f"{served}/sub", f"{directory}/sub"]:
        assert policy._validate_log_dir(listed, opened=False), listed
    if name in _AS_WRITTEN:
        for opened in [f"{served}/a.eval", f"{directory}/sub/a.eval"]:
            assert policy._validate_log_dir(opened), opened
    assert not policy._validate_log_dir(f"{tmp_path}/other", opened=False)
    assert not policy._validate_log_dir(f"{served}x/a.eval")


def test_policy_allows_the_names_an_s3_log_dir_is_listed_by(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pytest.importorskip("s3fs")
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "key")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "secret")
    fs = filesystem("s3://bucket/logs/")
    # the policy's directory, and the name listings give it
    policy = fastapi_server.OnlyDirAccessPolicy(fs.dir_location("s3://bucket/logs/"))
    listed = fs.dir_as_uri("s3://bucket/logs/")

    assert listed == "s3://bucket/logs"
    for location in [listed, f"{listed}/a.eval", f"{listed}/sub/a.eval"]:
        assert policy._validate_log_dir(location), location
        assert policy._validate_log_dir(location, opened=False), location
    for location in ["s3://bucket/logs2/a.eval", "s3://other/logs/a.eval"]:
        assert not policy._validate_log_dir(location), location


def test_policy_allows_a_log_dir_that_names_one_log_file(tmp_path: Path) -> None:
    log = tmp_path / "one.json"
    log.write_text("{}")
    served = _served_log_dir(log)
    policy = fastapi_server.OnlyDirAccessPolicy(served)

    assert policy._validate_log_dir(served)
    assert policy._validate_log_dir(served, opened=False)
    assert not policy._validate_log_dir(f"{tmp_path.as_uri()}/other.json")
