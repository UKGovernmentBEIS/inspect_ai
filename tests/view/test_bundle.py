import base64
import hashlib
import json
import os
import shutil
import sys
import tempfile
import threading
from html.parser import HTMLParser
from pathlib import Path
from typing import Any

import pytest
from test_helpers.utils import skip_if_link_followed, skip_if_trio, symlink_or_skip

from inspect_ai import Task, eval
from inspect_ai._util.error import PrerequisiteError
from inspect_ai._util.file import filesystem
from inspect_ai._view import _dist
from inspect_ai._view._csp import CSP_FILENAME, read_content_security_policy
from inspect_ai._view._dist import resolve_dist_directory
from inspect_ai.dataset import Sample
from inspect_ai.log._bundle import (
    _copy_viewer_to_log_dir,
    _insert_content_security_policy,
    _inside_log_dir,
    _prepare_viewer,
    bundle_log_dir,
    copy_log_files,
    embed_log_dir,
)
from inspect_ai.scorer import match


@pytest.mark.slow
@skip_if_trio
def test_s3_bundle(mock_s3) -> None:
    # run an eval to generate a log file to this directory
    s3_fs = filesystem("s3://test-bucket/")

    # target directories
    log_dir = "s3://test-bucket/test_s3_bundle/logs"
    output_dir = "s3://test-bucket/test_s3_bundle/view"

    eval(
        tasks=[
            Task(dataset=[Sample(input="Say Hello", target="Hello")], scorer=match())
            for i in range(0, 2)
        ],
        model="mockllm/model",
        log_dir=log_dir,
    )

    # bundle to the output dir
    bundle_log_dir(log_dir, output_dir)

    # ensure files are what we expect
    expected_exact = ["index.html", "assets", "logs", "logs/listing.json"]
    for exp in expected_exact:
        assert s3_fs.exists(os.path.join(output_dir, exp))

    # asset filenames
    assets = s3_fs.ls(os.path.join(output_dir, "assets"))
    asset_names = [os.path.basename(a.name) for a in assets]
    assert "index.js" in asset_names
    assert "index.css" in asset_names


def test_bundle() -> None:
    with tempfile.TemporaryDirectory() as working_dir:
        # run an eval to generate a log file to this directory
        log_dir = os.path.join(working_dir, "logs")
        output_dir = os.path.join(working_dir, "output")

        eval(
            tasks=[
                Task(
                    dataset=[Sample(input="Say Hello", target="Hello")], scorer=match()
                )
                for i in range(0, 2)
            ],
            model="mockllm/model",
            log_dir=log_dir,
        )

        # bundle to the output dir
        bundle_log_dir(log_dir, output_dir)

        # ensure files are what we expect
        expected_exact = ["index.html", "assets", "logs", "logs/listing.json"]
        for exp in expected_exact:
            assert os.path.exists(os.path.join(output_dir, exp))

        # asset filenames
        assert os.path.exists(os.path.join(output_dir, "assets", "index.js"))
        assert os.path.exists(os.path.join(output_dir, "assets", "index.css"))

        # ensure there is a non-listing.json log file present in logs
        non_manifest_logs = [
            f
            for f in os.listdir(os.path.join(output_dir, "logs"))
            if f.endswith(".eval") and f != "logs.eval"
        ]
        assert len(non_manifest_logs) == 2


@skip_if_trio
def test_s3_embed(mock_s3) -> None:
    s3_fs = filesystem("s3://test-bucket/")

    log_dir = "s3://test-bucket/test_s3_embed/logs"

    eval(
        tasks=[
            Task(dataset=[Sample(input="Say Hello", target="Hello")], scorer=match())
            for i in range(0, 2)
        ],
        model="mockllm/model",
        log_dir=log_dir,
    )

    # embed the viewer
    embed_log_dir(log_dir)

    # ensure viewer files are present directly in the log dir
    viewer_expected = ["index.html", "assets", "robots.txt", "listing.json"]
    for exp in viewer_expected:
        assert s3_fs.exists(os.path.join(log_dir, exp))

    # asset filenames
    assets = s3_fs.ls(os.path.join(log_dir, "assets"))
    asset_names = [os.path.basename(a.name) for a in assets]
    assert "index.js" in asset_names
    assert "index.css" in asset_names

    # ensure old viewer/ subdirectory was not created
    assert not s3_fs.exists(os.path.join(log_dir, "viewer"))


def test_embed() -> None:
    with tempfile.TemporaryDirectory() as working_dir:
        log_dir = os.path.join(working_dir, "logs")

        eval(
            tasks=[
                Task(
                    dataset=[Sample(input="Say Hello", target="Hello")], scorer=match()
                )
                for i in range(0, 2)
            ],
            model="mockllm/model",
            log_dir=log_dir,
        )

        # embed the viewer
        embed_log_dir(log_dir)

        # ensure viewer files are present directly in the log dir
        viewer_expected = ["index.html", "assets", "robots.txt", "listing.json"]
        for exp in viewer_expected:
            assert os.path.exists(os.path.join(log_dir, exp))

        # asset filenames
        assert os.path.exists(os.path.join(log_dir, "assets", "index.js"))
        assert os.path.exists(os.path.join(log_dir, "assets", "index.css"))

        # ensure old viewer/ subdirectory was not created
        assert not os.path.exists(os.path.join(log_dir, "viewer"))

        # ensure index.html has the log_dir context set to "."
        with open(os.path.join(log_dir, "index.html")) as f:
            contents = f.read()
        assert '"log_dir": "."' in contents


def test_bundle_output_dir_cannot_be_subdir_of_log_dir(tmp_path) -> None:
    log_dir = tmp_path / "logs"
    output_dir = log_dir / "output"

    log_dir.mkdir()

    with pytest.raises(PrerequisiteError, match="cannot be a subdirectory"):
        bundle_log_dir(str(log_dir), str(output_dir))


def test_bundle_hf_output_dir_allowed(monkeypatch) -> None:
    monkeypatch.setattr(
        "inspect_ai.log._bundle._check_hf_space_exists", lambda repo_id: False
    )
    monkeypatch.setattr(
        "inspect_ai.log._bundle._prepare_viewer", lambda *args, **kwargs: None
    )
    monkeypatch.setattr(
        "inspect_ai.log._bundle.copy_log_files", lambda *args, **kwargs: None
    )
    monkeypatch.setattr(
        "inspect_ai.log._bundle.write_log_listing", lambda *args, **kwargs: None
    )
    monkeypatch.setattr(
        "inspect_ai.log._bundle._push_bundle_to_hf", lambda *args, **kwargs: None
    )

    # Should not raise PrerequisiteError about subdirectory
    bundle_log_dir(log_dir=".", output_dir="hf/username/myspace")


_LOG_NAME = "2024-01-01T00-00-00+00-00_task_abc.eval"


@pytest.fixture
def memory_fs(monkeypatch: pytest.MonkeyPatch) -> Any:
    fs = filesystem("memory://").fs
    monkeypatch.setattr(type(fs), "store", {})
    monkeypatch.setattr(type(fs), "pseudo_dirs", [""])
    return fs


def test_bundle_copies_nested_log_names(memory_fs: Any, tmp_path: Path) -> None:
    memory_fs.pipe(f"/logs/sub/{_LOG_NAME}", b"log")
    memory_fs.pipe("/logs/sub/eval-set.json", b"{}")
    bundle_logs = tmp_path / "bundle" / "logs"

    copy_log_files("memory://logs", str(bundle_logs), lambda _: None)

    assert (bundle_logs / "sub" / _LOG_NAME).read_bytes() == b"log"
    assert (bundle_logs / "sub" / "eval-set.json").read_bytes() == b"{}"


def test_bundle_leaves_out_logs_in_excluded_dirs(
    memory_fs: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    memory_fs.pipe(f"/logs/{_LOG_NAME}", b"log")
    memory_fs.pipe(f"/logs/artifacts/sample/{_LOG_NAME}", b"other")
    bundle_logs = tmp_path / "bundle" / "logs"
    monkeypatch.setenv("INSPECT_LOG_EXCLUDE_DIRS", "artifacts")

    copy_log_files("memory://logs", str(bundle_logs), lambda _: None)

    assert [path.name for path in bundle_logs.iterdir()] == [_LOG_NAME]


@pytest.mark.parametrize("name", [f"sub/../../escaped/{_LOG_NAME}", f"./{_LOG_NAME}"])
def test_bundle_refuses_dot_components_in_log_names(
    memory_fs: Any, tmp_path: Path, name: str
) -> None:
    memory_fs.pipe(f"/logs/{name}", b"log")
    bundle_logs = tmp_path / "bundle" / "logs"

    with pytest.raises(ValueError, match="has an invalid path"):
        copy_log_files("memory://logs", str(bundle_logs), lambda _: None)

    assert not (tmp_path / "bundle" / "escaped").exists()


@pytest.mark.parametrize(
    "name,target,error",
    [
        ("s3://b/logs/../x.eval", "s3://b/out", "has an invalid path"),
        ("s3://b/logs/a/./x.eval", "s3://b/out", "has an invalid path"),
        ("s3://b/logs//etc/x.eval", "s3://b/out", "has an invalid path"),
        ("s3://b/logs/a::b/x.eval", "s3://b/out", "has an invalid path"),
        ("s3://b/other/x.eval", "s3://b/out", "is not inside"),
        # file:// targets are percent-decoded when written locally
        ("s3://b/logs/%2e%2e/x.eval", "file:///tmp/out", "would be written outside"),
    ],
)
def test_contained_log_destination_refuses(name: str, target: str, error: str) -> None:
    from inspect_ai.log._file import contained_log_destination

    with pytest.raises(ValueError, match=error):
        contained_log_destination(name, "s3://b/logs", target)


def test_contained_log_destination_nested(tmp_path: Path) -> None:
    from inspect_ai.log._file import LogDestination, contained_log_destination

    assert contained_log_destination(
        "s3://b/logs/a/b/x.eval", "s3://b/logs/", str(tmp_path / "out")
    ) == LogDestination(
        relative="a/b/x.eval",
        destination=str(tmp_path.resolve() / "out" / "a" / "b" / "x.eval"),
    )
    assert contained_log_destination(
        "s3://b/logs/a/b/x.eval", "s3://b/logs/", "s3://c/out"
    ) == LogDestination(relative="a/b/x.eval", destination="s3://c/out/a/b/x.eval")


_FIXTURE_INDEX_HTML = """<!doctype html>
<html lang="en">
  <head>
    <meta charset="utf-8" />
    <script>document.documentElement.dataset.theme = "light";</script>
    <script type="module" src="./assets/index.js"></script>
  </head>
  <body><div id="app"></div></body>
</html>
"""


def _fixture_dist(tmp_path: Path, directives: dict[str, list[str]] | None) -> Path:
    dist_dir = tmp_path / "dist"
    (dist_dir / "assets").mkdir(parents=True)
    (dist_dir / "index.html").write_text(_FIXTURE_INDEX_HTML, encoding="utf-8")
    (dist_dir / "assets" / "index.js").write_text("", encoding="utf-8")
    if directives is not None:
        (dist_dir / CSP_FILENAME).write_text(
            json.dumps({"version": 1, "directives": directives}), encoding="utf-8"
        )
    return dist_dir


class _HeadChildren(HTMLParser):
    """Collect the start tags (with decoded attributes) directly inside <head>."""

    def __init__(self) -> None:
        super().__init__()
        self.children: list[tuple[str, dict[str, str | None]]] = []
        self._depth: int | None = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag == "head":
            self._depth = 0
        elif self._depth is not None:
            if self._depth == 0:
                self.children.append((tag, dict(attrs)))
            if tag not in ("meta", "link"):
                self._depth += 1

    def handle_endtag(self, tag: str) -> None:
        if tag == "head":
            self._depth = None
        elif self._depth:
            self._depth -= 1


def _prepare(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, dist_dir: Path) -> str:
    monkeypatch.setattr("inspect_ai.log._bundle._dist_dir", lambda: dist_dir.as_posix())
    working_dir = tmp_path / "bundle"
    working_dir.mkdir()
    _prepare_viewer(str(working_dir), log_dir="logs", abs_log_dir="/abs/logs")
    return (working_dir / "index.html").read_text(encoding="utf-8")


def test_bundle_inserts_viewer_csp_meta_first_in_head(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    dist_dir = _fixture_dist(
        tmp_path,
        {
            "default-src": ["'none'"],
            "script-src": ["'self'", "'sha256-abc+/='"],
            "img-src": ['https://cdn.example/a?b&c<"d">'],
        },
    )
    index_html = _prepare(tmp_path, monkeypatch, dist_dir)

    parser = _HeadChildren()
    parser.feed(index_html)
    first_tag, first_attrs = parser.children[0]
    assert first_tag == "meta"
    assert first_attrs == {
        "http-equiv": "Content-Security-Policy",
        "content": (
            "default-src 'none'; script-src 'self' 'sha256-abc+/='; "
            'img-src https://cdn.example/a?b&c<"d">'
        ),
    }
    assert "frame-ancestors" not in index_html
    assert "&amp;c&lt;&quot;d&quot;&gt;" in index_html
    assert "default-src 'none'; script-src 'self'" in index_html

    # the log_dir_context data block is still injected, after the inline scripts
    tags = [tag for tag, _ in parser.children]
    assert tags == ["meta", "meta", "script", "script", "script"]
    assert parser.children[-1][1] == {
        "id": "log_dir_context",
        "type": "application/json",
    }
    assert '{"log_dir": "logs", "abs_log_dir": "/abs/logs"}' in index_html


def test_bundle_without_viewer_csp_is_unchanged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    index_html = _prepare(tmp_path, monkeypatch, _fixture_dist(tmp_path, None))

    context = '{"log_dir": "logs", "abs_log_dir": "/abs/logs"}'
    assert index_html == _FIXTURE_INDEX_HTML.replace(
        "</head>",
        f'  <script id="log_dir_context" type="application/json">{context}</script>\n  </head>',
    )


def test_bundle_viewer_csp_requires_head(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    dist_dir = _fixture_dist(tmp_path, {"default-src": ["'none'"]})
    (dist_dir / "index.html").write_text("<html><body></body></html>")
    with pytest.raises(RuntimeError, match="no <head> element"):
        _prepare(tmp_path, monkeypatch, dist_dir)


# Script types the browser executes (and so CSP governs); anything else, like
# `application/json`, is an inert data block.
_EXECUTABLE_SCRIPT_TYPES = frozenset({"", "module", "text/javascript"})


class _InlineScripts(HTMLParser):
    """Collect the exact text of each executable inline <script>."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=False)
        self.scripts: list[str] = []
        self._current: list[str] | None = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag != "script":
            return
        attributes = dict(attrs)
        script_type = (attributes.get("type") or "").strip().lower()
        if "src" not in attributes and script_type in _EXECUTABLE_SCRIPT_TYPES:
            self._current = []

    def handle_data(self, data: str) -> None:
        if self._current is not None:
            self._current.append(data)

    def handle_endtag(self, tag: str) -> None:
        if tag == "script" and self._current is not None:
            self.scripts.append("".join(self._current))
            self._current = None


def test_resolve_dist_directory_returns_shipped_viewer() -> None:
    dist_dir = resolve_dist_directory()
    assert dist_dir == Path(_dist.__file__).parent / "dist"
    assert (dist_dir / "index.html").is_file()


def test_resolve_dist_directory_without_built_viewer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(_dist, "_DIST_DIR", tmp_path)
    with pytest.raises(RuntimeError, match="log viewer is not built") as excinfo:
        resolve_dist_directory()
    assert "git submodule update --init src/inspect_ai/_view/ts-mono" in str(
        excinfo.value
    )


def test_shipped_viewer_csp_matches_its_index_html() -> None:
    dist_dir = resolve_dist_directory()
    policy = read_content_security_policy(dist_dir)
    if policy is None:
        pytest.skip(f"viewer dist has no {CSP_FILENAME}")
    index_html = (dist_dir / "index.html").read_text(encoding="utf-8")

    script_src = next(
        directive.split()[1:]
        for directive in policy.split("; ")
        if directive.split()[0] == "script-src"
    )
    parser = _InlineScripts()
    parser.feed(index_html)
    assert parser.scripts, "expected the viewer's inline theme bootstrap script"
    for script in parser.scripts:
        digest = base64.b64encode(hashlib.sha256(script.encode("utf-8")).digest())
        assert f"'sha256-{digest.decode('ascii')}'" in script_src, script[:80]

    bundled = _insert_content_security_policy(index_html, policy).encode("utf-8")
    charset = bundled.find(b"<meta charset")
    assert charset != -1
    assert bundled.index(b">", charset) < 1024


def _symlink(link: Path, target: Path) -> None:
    try:
        link.symlink_to(target, target_is_directory=target.is_dir())
    except (OSError, NotImplementedError):
        pytest.skip("symlinks are not available")


def test_bundle_leaves_out_eval_set_file_linked_outside_log_dir(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    log_dir = tmp_path / "logs"
    log_dir.mkdir()
    (log_dir / _LOG_NAME).write_bytes(b"log")
    outside = tmp_path / "outside.txt"
    outside.write_text("secret")
    _symlink(log_dir / "eval-set.json", outside)
    bundle_logs = tmp_path / "bundle" / "logs"

    copy_log_files(str(log_dir), str(bundle_logs), lambda _: None)

    assert [path.name for path in bundle_logs.iterdir()] == [_LOG_NAME]
    assert "eval-set.json" in caplog.text
    assert "outside the log directory" in caplog.text


def test_bundle_leaves_out_logs_linked_outside_log_dir(tmp_path: Path) -> None:
    log_dir = tmp_path / "logs"
    log_dir.mkdir()
    (log_dir / _LOG_NAME).write_bytes(b"log")
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / _LOG_NAME).write_bytes(b"secret")
    (outside / "eval-set.json").write_text("secret")
    _symlink(log_dir / "linked", outside)
    _symlink(log_dir / f"linked-{_LOG_NAME}", outside / _LOG_NAME)
    bundle_logs = tmp_path / "bundle" / "logs"

    copy_log_files(str(log_dir), str(bundle_logs), lambda _: None)

    assert [path.name for path in bundle_logs.iterdir()] == [_LOG_NAME]


def test_bundle_copies_eval_set_file_linked_inside_log_dir(tmp_path: Path) -> None:
    log_dir = tmp_path / "logs"
    log_dir.mkdir()
    (log_dir / _LOG_NAME).write_bytes(b"log")
    (log_dir / "eval-set-v2.json").write_text("{}")
    _symlink(log_dir / "eval-set.json", log_dir / "eval-set-v2.json")
    bundle_logs = tmp_path / "bundle" / "logs"

    copy_log_files(str(log_dir), str(bundle_logs), lambda _: None)

    assert (bundle_logs / "eval-set.json").read_text() == "{}"


def test_bundle_copies_from_log_dir_that_is_a_link(tmp_path: Path) -> None:
    real_dir = tmp_path / "real"
    real_dir.mkdir()
    (real_dir / _LOG_NAME).write_bytes(b"log")
    (real_dir / "eval-set.json").write_text("{}")
    _symlink(tmp_path / "logs", real_dir)
    bundle_logs = tmp_path / "bundle" / "logs"

    copy_log_files(str(tmp_path / "logs"), str(bundle_logs), lambda _: None)

    assert sorted(path.name for path in bundle_logs.iterdir()) == sorted(
        [_LOG_NAME, "eval-set.json"]
    )


def test_inside_log_dir_resolves_links_in_parent_directories(tmp_path: Path) -> None:
    # a linked or junctioned directory that a listing walks into
    log_dir = tmp_path / "logs"
    log_dir.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / _LOG_NAME).write_bytes(b"secret")
    _symlink(log_dir / "linked", outside)
    fs = filesystem(str(log_dir))

    assert not _inside_log_dir(str(log_dir / "linked" / _LOG_NAME), str(log_dir), fs)
    assert _inside_log_dir(str(log_dir / "sub" / _LOG_NAME), str(log_dir), fs)
    assert _inside_log_dir((log_dir / _LOG_NAME).as_uri(), str(log_dir), fs)


def test_inside_log_dir_does_not_apply_to_remote_stores(memory_fs: Any) -> None:
    fs = filesystem("memory://logs")
    assert _inside_log_dir(f"memory://logs/{_LOG_NAME}", "memory://logs", fs)


@skip_if_link_followed
@pytest.mark.parametrize("referent_exists", [True, False])
@pytest.mark.parametrize(
    "name",
    ["index.html", "robots.txt", "listing.json", CSP_FILENAME, "assets/index.js"],
)
def test_embed_refuses_a_linked_viewer_file(
    tmp_path: Path, name: str, referent_exists: bool
) -> None:
    log_dir = tmp_path / "logs"
    outside = tmp_path / "outside"
    outside.mkdir()
    referent = outside / "referent"
    if referent_exists:
        referent.write_text("original")
    (log_dir / name).parent.mkdir(parents=True)
    symlink_or_skip((log_dir / name), referent)

    with pytest.raises(OSError, match="symbolic link"):
        embed_log_dir(str(log_dir))

    assert (log_dir / name).is_symlink()
    if referent_exists:
        assert referent.read_text() == "original"
    assert [path.name for path in outside.iterdir()] == (
        ["referent"] if referent_exists else []
    )


@pytest.mark.skipif(sys.platform == "win32", reason="no `:` in a Windows file name")
def test_embed_in_a_log_dir_that_fsspec_reads_as_a_chain(tmp_path: Path) -> None:
    # `file()` reads `::` as a chain of filesystems; the viewer copy does not
    log_dir = tmp_path / "a::b"
    log_dir.mkdir()

    embed_log_dir(str(log_dir))

    assert (log_dir / "index.html").is_file()
    assert (log_dir / "assets" / "index.js").is_file()
    assert not (tmp_path / "a").exists()


def test_viewer_copy_keeps_a_file_whose_source_cannot_be_read(tmp_path: Path) -> None:
    staged = tmp_path / "staged"
    staged.mkdir()
    symlink_or_skip(staged / "index.html", staged / "missing")
    log_dir = tmp_path / "logs"
    log_dir.mkdir()
    (log_dir / "index.html").write_text("previous")

    with pytest.raises(OSError):
        _copy_viewer_to_log_dir(str(staged), str(log_dir), filesystem(str(log_dir)))

    assert (log_dir / "index.html").read_text() == "previous"


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="no named pipes here")
def test_viewer_copy_refuses_a_named_pipe_without_waiting(tmp_path: Path) -> None:
    staged = tmp_path / "staged"
    staged.mkdir()
    (staged / "index.html").write_text("new")
    log_dir = tmp_path / "logs"
    log_dir.mkdir()
    pipe = log_dir / "index.html"
    os.mkfifo(pipe)

    # the pipe has no reader; the copy runs in a thread so that a copy that
    # waits on it fails this test and does not hang it
    raised: list[Exception] = []

    def copy() -> None:
        try:
            _copy_viewer_to_log_dir(str(staged), str(log_dir), filesystem(str(log_dir)))
        except Exception as ex:
            raised.append(ex)

    thread = threading.Thread(target=copy, daemon=True)
    thread.start()
    thread.join(timeout=30)
    waited = thread.is_alive()
    if waited:
        # a reader lets the open return, which ends the thread
        reader = os.open(pipe, os.O_RDONLY | os.O_NONBLOCK)
        thread.join(timeout=30)
        os.close(reader)

    assert not waited
    assert len(raised) == 1 and isinstance(raised[0], shutil.SpecialFileError)


def test_embed_writes_through_a_linked_log_dir(tmp_path: Path) -> None:
    real = tmp_path / "real"
    real.mkdir()
    log_dir = tmp_path / "logs"
    symlink_or_skip(log_dir, real, directory=True)

    embed_log_dir(str(log_dir))

    assert log_dir.is_symlink()
    assert (real / "index.html").is_file() and (real / "assets" / "index.js").is_file()


@pytest.mark.parametrize(
    "dir_name", ["logs #1", "logs%20archive", "logs?x=1", "logs with space"]
)
@pytest.mark.parametrize("as_uri", [False, True])
def test_bundle_reads_a_log_dir_name_as_written(
    tmp_path: Path, dir_name: str, as_uri: bool, caplog: pytest.LogCaptureFixture
) -> None:
    # `#`, `?` and `%` in a local log directory's name are part of the name
    log_dir = tmp_path / dir_name
    (log_dir / "sub").mkdir(parents=True)
    (log_dir / "sub" / _LOG_NAME).write_bytes(b"log")
    (log_dir / "sub" / "eval-set.json").write_bytes(b"{}")
    bundle_logs = tmp_path / "bundle" / "logs"

    copy_log_files(
        f"file://{log_dir.as_posix()}" if as_uri else str(log_dir),
        str(bundle_logs),
        lambda _: None,
    )

    assert (bundle_logs / "sub" / _LOG_NAME).read_bytes() == b"log"
    assert (bundle_logs / "sub" / "eval-set.json").read_bytes() == b"{}"
    assert "outside the log directory" not in caplog.text


def test_bundle_checks_listed_files_before_any_log_is_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # finding the logs reads the header of a log whose name does not carry
    # its task, so the check has to run on the listing first
    import inspect_ai.log._bundle as bundle
    import inspect_ai.log._file as log_file

    log_dir = tmp_path / "logs"
    log_dir.mkdir()
    (log_dir / _LOG_NAME).write_bytes(b"log")
    (log_dir / "custom.eval").write_bytes(b"log")
    (log_dir / "kept.eval").write_bytes(b"log")

    real_inside = bundle._inside_log_dir
    monkeypatch.setattr(
        bundle,
        "_inside_log_dir",
        lambda file_path, log_dir, log_fs: (
            not file_path.endswith("custom.eval")
            and real_inside(file_path, log_dir, log_fs)
        ),
    )
    header_reads: list[str] = []
    real_try_read = log_file._try_read_header

    def recording_try_read(name: str) -> Any:
        header_reads.append(name)
        return real_try_read(name)

    monkeypatch.setattr(log_file, "_try_read_header", recording_try_read)
    bundle_logs = tmp_path / "bundle" / "logs"

    copy_log_files(str(log_dir), str(bundle_logs), lambda _: None)

    # the header reader is reached for an accepted entry, never a rejected one
    assert any(name.endswith("kept.eval") for name in header_reads)
    assert not any(name.endswith("custom.eval") for name in header_reads)
    assert not (bundle_logs / "custom.eval").exists()
    assert (bundle_logs / _LOG_NAME).exists()


def test_inside_log_dir_resolves_with_the_filesystem_it_is_given(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # the caller's filesystem carries its `fs_options`; building another one
    # to resolve a path would lose them
    import inspect_ai.log._bundle as bundle

    log_dir = tmp_path / "logs"
    log_dir.mkdir()
    fs = filesystem(str(log_dir))

    def no_new_filesystem(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("a second filesystem was built")

    monkeypatch.setattr(bundle, "filesystem", no_new_filesystem)
    monkeypatch.setattr("inspect_ai.log._file.filesystem", no_new_filesystem)

    assert _inside_log_dir(str(log_dir / _LOG_NAME), str(log_dir), fs)
    assert not _inside_log_dir(str(tmp_path / "other" / _LOG_NAME), str(log_dir), fs)
