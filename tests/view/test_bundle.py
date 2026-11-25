import base64
import errno
import hashlib
import json
import os
import tempfile
from html.parser import HTMLParser
from pathlib import Path
from typing import Any

import pytest
from test_helpers.utils import skip_if_trio

from inspect_ai import Task, eval
from inspect_ai._util.error import PrerequisiteError
from inspect_ai._util.file import FileSystem, filesystem
from inspect_ai._view._csp import CSP_FILENAME, read_content_security_policy
from inspect_ai._view._dist import resolve_dist_directory
from inspect_ai.dataset import Sample
from inspect_ai.log._bundle import (
    _insert_content_security_policy,
    _prepare_viewer,
    bundle_log_dir,
    copy_log_files,
    embed_log_dir,
    move_output,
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


@pytest.mark.slow
@skip_if_trio
def test_s3_bundle_overwrite(mock_s3) -> None:
    s3_fs = filesystem("s3://test-bucket/")
    base_dir = "s3://test-bucket/test_s3_bundle_overwrite"
    log_dir = f"{base_dir}/logs"
    output_dir = f"{base_dir}/view"
    _eval_logs(log_dir)
    bundle_log_dir(log_dir, output_dir)
    s3_fs.touch(f"{output_dir}/stale.txt")

    bundle_log_dir(log_dir, output_dir, overwrite=True)

    assert not s3_fs.exists(f"{output_dir}/stale.txt")
    assert s3_fs.exists(f"{output_dir}/index.html")
    assert s3_fs.exists(f"{output_dir}/logs/listing.json")
    assert sorted(os.path.basename(f.name) for f in s3_fs.ls(base_dir)) == [
        "logs",
        "view",
    ]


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


def _eval_logs(log_dir: Path | str) -> None:
    eval(
        tasks=[
            Task(dataset=[Sample(input="Say Hello", target="Hello")], scorer=match())
        ],
        model="mockllm/model",
        log_dir=str(log_dir),
    )


def _files(root: Path) -> dict[str, bytes]:
    return {
        path.relative_to(root).as_posix(): path.read_bytes()
        for path in sorted(root.rglob("*"))
        if path.is_file()
    }


def test_bundle_overwrite_keeps_previous_bundle_when_copy_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    log_dir = tmp_path / "logs"
    output_dir = tmp_path / "output"
    _eval_logs(log_dir)
    bundle_log_dir(str(log_dir), str(output_dir))
    previous_bundle = _files(output_dir)

    put_file = FileSystem.put_file
    calls = 0

    def put_file_then_fail(self: FileSystem, lpath: str, rpath: str) -> None:
        nonlocal calls
        calls += 1
        if calls > 1:
            raise OSError("simulated copy failure")
        put_file(self, lpath, rpath)

    monkeypatch.setattr(FileSystem, "put_file", put_file_then_fail)

    with pytest.raises(OSError, match="simulated copy failure"):
        bundle_log_dir(str(log_dir), str(output_dir), overwrite=True)

    assert _files(output_dir) == previous_bundle
    assert sorted(path.name for path in tmp_path.iterdir()) == ["logs", "output"]


def test_bundle_overwrite_replaces_previous_bundle(tmp_path: Path) -> None:
    log_dir = tmp_path / "logs"
    output_dir = tmp_path / "output"
    _eval_logs(log_dir)
    bundle_log_dir(str(log_dir), str(output_dir))
    (output_dir / "stale.txt").write_text("left by the previous bundle")

    bundle_log_dir(str(log_dir), str(output_dir), overwrite=True)

    assert not (output_dir / "stale.txt").exists()
    assert (output_dir / "index.html").exists()
    assert (output_dir / "logs" / "listing.json").exists()
    assert sorted(path.name for path in tmp_path.iterdir()) == ["logs", "output"]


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


def test_move_output_replaces_remote_directory(memory_fs: Any, tmp_path: Path) -> None:
    memory_fs.pipe("/view/stale.txt", b"old")
    (tmp_path / "assets").mkdir()
    (tmp_path / "index.html").write_bytes(b"new")
    (tmp_path / "assets" / "index.js").write_bytes(b"js")

    move_output(str(tmp_path), "memory://view", lambda _: None)

    assert memory_fs.cat("/view/index.html") == b"new"
    assert memory_fs.cat("/view/assets/index.js") == b"js"
    assert not memory_fs.exists("/view/stale.txt")
    assert memory_fs.ls("/", detail=False) == ["/view"]


def test_move_output_keeps_remote_files_when_copy_fails(
    memory_fs: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    memory_fs.pipe("/view/old.txt", b"old")
    (tmp_path / "index.html").write_bytes(b"new")

    def fail(self: FileSystem, lpath: str, rpath: str) -> None:
        raise OSError("simulated copy failure")

    monkeypatch.setattr(FileSystem, "put_file", fail)

    with pytest.raises(OSError, match="simulated copy failure"):
        move_output(str(tmp_path), "memory://view", lambda _: None)

    assert memory_fs.cat("/view/old.txt") == b"old"


def test_move_output_restores_previous_directory_when_rename_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = tmp_path / "source"
    output_dir = tmp_path / "output"
    source.mkdir()
    output_dir.mkdir()
    (source / "index.html").write_bytes(b"new")
    (output_dir / "index.html").write_bytes(b"old")
    replace = os.replace

    def fail_for_staging(src: str, dst: str) -> None:
        if src.endswith(".tmp"):
            raise OSError("simulated rename failure")
        replace(src, dst)

    monkeypatch.setattr(os, "replace", fail_for_staging)

    with pytest.raises(OSError, match="simulated rename failure"):
        move_output(str(source), str(output_dir), lambda _: None)

    assert _files(output_dir) == {"index.html": b"old"}
    assert sorted(path.name for path in tmp_path.iterdir()) == ["output", "source"]


def test_move_output_refuses_current_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = tmp_path / "source"
    output_dir = tmp_path / "output"
    source.mkdir()
    output_dir.mkdir()
    (source / "index.html").write_bytes(b"new")
    (output_dir / "index.html").write_bytes(b"old")
    monkeypatch.chdir(output_dir)

    with pytest.raises(PrerequisiteError, match="current working directory"):
        move_output(str(source), ".", lambda _: None)

    assert _files(output_dir) == {"index.html": b"old"}
    assert sorted(path.name for path in tmp_path.iterdir()) == ["output", "source"]


def test_move_output_replaces_directory_that_cannot_be_renamed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = tmp_path / "source"
    output_dir = tmp_path / "output"
    source.mkdir()
    output_dir.mkdir()
    (source / "index.html").write_bytes(b"new")
    (output_dir / "index.html").write_bytes(b"old")

    replace = os.replace

    def fail_for_backup(src: str, dst: str) -> None:
        # what overlayfs does for a directory that comes from an image layer
        if dst.endswith(".old"):
            raise OSError(errno.EXDEV, "Invalid cross-device link")
        replace(src, dst)

    monkeypatch.setattr(os, "replace", fail_for_backup)

    move_output(str(source), str(output_dir), lambda _: None)

    assert _files(output_dir) == {"index.html": b"new"}
    assert sorted(path.name for path in tmp_path.iterdir()) == ["output", "source"]


@pytest.mark.parametrize("scheme", ["file://", "local://"])
def test_move_output_writes_to_the_path_fsspec_resolves(
    scheme: str, tmp_path: Path
) -> None:
    source = tmp_path / "source"
    other_dir = tmp_path / "my site"
    source.mkdir()
    other_dir.mkdir()
    (source / "index.html").write_bytes(b"new")
    (other_dir / "keep.txt").write_bytes(b"keep")
    output_dir = f"{scheme}{tmp_path.as_posix()}/my%20site"

    move_output(str(source), output_dir, lambda _: None)

    assert _files(other_dir) == {"keep.txt": b"keep"}
    assert _files(tmp_path / "my%20site") == {"index.html": b"new"}
    assert sorted(path.name for path in tmp_path.iterdir()) == [
        "my site",
        "my%20site",
        "source",
    ]


def test_move_output_refuses_symbolic_link(tmp_path: Path) -> None:
    source = tmp_path / "source"
    linked_dir = tmp_path / "linked"
    output_dir = tmp_path / "output"
    source.mkdir()
    linked_dir.mkdir()
    (source / "index.html").write_bytes(b"new")
    (linked_dir / "index.html").write_bytes(b"old")
    output_dir.symlink_to(linked_dir, target_is_directory=True)

    with pytest.raises(PrerequisiteError, match="symbolic link"):
        move_output(str(source), str(output_dir), lambda _: None)

    assert output_dir.is_symlink()
    assert _files(linked_dir) == {"index.html": b"old"}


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
