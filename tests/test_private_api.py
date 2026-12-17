import ast
import importlib.util
import io
import json
import subprocess
import sys
import tokenize
from collections.abc import Iterator
from functools import cache
from importlib.machinery import PathFinder
from pathlib import Path

REPO_ROOT = Path(__file__).parents[1]

_spec = importlib.util.spec_from_file_location(
    "check_suppressions", REPO_ROOT / ".github" / "scripts" / "check_suppressions.py"
)
assert _spec is not None and _spec.loader is not None
check_suppressions = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(check_suppressions)

# Packages whose private names src/ may use, besides src/ itself (inspect_ai and
# inspect_sandbox_tools). Only packages installed in the environment count: the
# names of one that is not installed are not read, and uses of them fail.
OWN_PACKAGES = [
    "inspect_flow",
    "inspect_harbor",
    "inspect_petri",
    "inspect_sandboxes",
    "inspect_scout",
    "inspect_sentinel",
    "inspect_swarm",
    "inspect_swe",
    "inspect_viz",
]

# fsspec documents its underscore coroutines as its async API, and
# `_strip_protocol` as a sync method that is safe to call from async code.
FSSPEC_ASYNC_METHODS = {
    "_cat_file",
    "_exists",
    "_find",
    "_get_file",
    "_info",
    "_ls",
    "_strip_protocol",
    "_walk",
}


def _is_private(name: str) -> bool:
    return name.startswith("_") and not name.endswith("__")


def _scope_names(node: ast.AST) -> Iterator[str]:
    """Names bound in a module or class body, not inside its functions or classes."""
    for child in ast.iter_child_nodes(node):
        match child:
            case ast.FunctionDef() | ast.AsyncFunctionDef() | ast.ClassDef():
                continue
            case ast.Name(ctx=ast.Store()):
                yield child.id
            case ast.alias(asname=str() as asname):
                yield asname
        yield from _scope_names(child)


def _declared_names(tree: ast.Module) -> Iterator[str]:
    """Names a module declares: functions, classes, module and class-body names, and `self.`/`cls.` attributes set in methods."""
    yield from _scope_names(tree)
    for node in ast.walk(tree):
        match node:
            case ast.FunctionDef() | ast.AsyncFunctionDef():
                yield node.name
            case ast.ClassDef():
                yield node.name
                yield from _scope_names(node)
                methods = [
                    stmt
                    for stmt in node.body
                    if isinstance(stmt, ast.FunctionDef | ast.AsyncFunctionDef)
                ]
                yield from (
                    attr.attr
                    for method in methods
                    for attr in ast.walk(method)
                    if isinstance(attr, ast.Attribute)
                    and isinstance(attr.ctx, ast.Store)
                    and isinstance(attr.value, ast.Name)
                    and attr.value.id in ("self", "cls")
                )


def _private_imports(tree: ast.Module, own: set[str]) -> Iterator[tuple[set[int], str]]:
    """`(lines, name)` for each import of another package's private module or name.

    `lines` holds the statement's first line and the imported name's line: ruff
    honors a `noqa` on either.
    """
    for node in ast.walk(tree):
        match node:
            case ast.Import(names=aliases):
                imports = [(alias, alias.name) for alias in aliases]
            case ast.ImportFrom(module=str() as module, level=0, names=aliases):
                imports = [(alias, f"{module}.{alias.name}") for alias in aliases]
            case _:
                continue
        for alias, dotted in imports:
            parts = dotted.split(".")
            if parts[0] not in own and any(map(_is_private, parts)):
                yield {node.lineno, alias.lineno}, dotted


def _script_modules(file: Path) -> set[str]:
    """Private modules beside `file`, which build scripts import by bare name."""
    return {path.stem for path in file.parent.glob("_*.py")}


@cache
def _parse(file: Path) -> tuple[str, ast.Module]:
    source = file.read_text()
    return source, ast.parse(source)


def _noqa_lines(source: str, code: str) -> set[int]:
    """Lines whose comment suppresses `code`, read as ruff and the suppression ledger read them."""
    return {
        token.start[0]
        for token in tokenize.generate_tokens(io.StringIO(source).readline)
        if token.type == tokenize.COMMENT
        and {f"noqa:{code}", "noqa"}
        & {
            record.rule
            for record in check_suppressions.scan_comment(token.string, own_line=False)
        }
    }


@cache
def _own_names() -> set[str]:
    """Names declared (as modules, functions, classes or assignments) in our code."""
    roots = [REPO_ROOT / "src"] + [
        Path(location)
        for package in OWN_PACKAGES
        if (spec := PathFinder.find_spec(package)) is not None
        for location in spec.submodule_search_locations or []
    ]
    files = [file for root in roots for file in root.rglob("*.py")]
    return {file.stem for file in files} | {
        name for file in files for name in _declared_names(_parse(file)[1])
    }


def test_no_new_third_party_private_api_use() -> None:
    """src/ must not reach into another package's private API.

    This is a test rather than SLF001 in the ruff config because SLF001
    flags every `obj._name` access and cannot tell whose name it is. On src/
    it flags about 680 accesses to our own names (tests/ adds about 3,400).
    A `noqa` on each would bury the third-party uses, and
    `extend-ignore-names` would need 232 of our names and would also hide
    the third-party uses that share one.

    So this runs SLF001 and drops the names our own packages declare. A
    third-party use that is allowed takes `# noqa: SLF001  # <reason>` and an
    entry in suppressions.json, like any other suppression.

    Not caught:
    - a third-party name that our code also declares (15 uses in src/ today,
      such as `client._client` on the SDK clients; a common name such as
      `_client` or `_lock` is almost always declared somewhere in our code);
    - `getattr(obj, "_name")` (9 third-party uses today);
    - `self._name` inherited from a third-party base class.
    """
    result = subprocess.run(
        [sys.executable, "-m", "ruff", "check", "--select", "SLF001"]
        + ["--output-format", "json", "--exit-zero", "src"],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        check=True,
    )
    allowed = _own_names() | FSSPEC_ASYNC_METHODS
    offenders = [
        f"{Path(hit['filename']).relative_to(REPO_ROOT)}:{hit['location']['row']}: {name}"
        for hit in json.loads(result.stdout)
        if (name := hit["message"].split("`")[1]) not in allowed
    ]
    assert not offenders, (
        "src/ uses another package's private API. Use its public API instead. "
        "If there is none, add `# noqa: SLF001  # <reason>` to the line and run "
        "`make suppressions-update`; a maintainer must approve the suppression:\n"
        + "\n".join(offenders)
    )


def test_no_new_third_party_private_import() -> None:
    """src/ must not import another package's private module or name.

    An import is private when a part of its dotted name starts with `_` (not
    a dunder), and third-party when its top-level package is not in src/ or
    OWN_PACKAGES. ruff's rule for this, PLC2701, is a preview rule, so the
    check is done here; an allowed import takes its `noqa` code.
    """
    own = {"inspect_ai", "inspect_sandbox_tools", *OWN_PACKAGES}
    offenders = [
        f"{file.relative_to(REPO_ROOT)}:{line}: {name}"
        for file in (REPO_ROOT / "src").rglob("*.py")
        for source, tree in [_parse(file)]
        for lines, name in _private_imports(tree, own | _script_modules(file))
        if not lines & _noqa_lines(source, "PLC2701")
        for line in [min(lines)]
    ]
    assert not offenders, (
        "src/ imports another package's private API. Use its public API instead. "
        "If there is none, add `# noqa: PLC2701  # <reason>` to the line and run "
        "`make suppressions-update`; a maintainer must approve the suppression:\n"
        + "\n".join(offenders)
    )


def test_write_to_foreign_object_does_not_declare_name() -> None:
    tree = ast.parse(
        "class A:\n"
        "    _x = 1\n"
        "    def __init__(self):\n"
        "        self._y = 2\n"
        "        _local = 3\n"
        "        console._z = 4\n"
        "def patched(self, lock):\n"
        "    self._v = lock\n"
        "_w = 5\n"
    )
    assert set(_declared_names(tree)) == {"A", "_x", "__init__", "_y", "patched", "_w"}


def test_private_imports() -> None:
    tree = ast.parse(
        "import openai._base_client\n"
        "from rich.console import _is_jupyter\n"
        "from inspect_ai._util import file\n"
        "from . import _local\n"
        "from __future__ import annotations\n"
        "import typing\n"
        "from openai._types import (\n"
        "    NOT_GIVEN,\n"
        ")\n"
    )
    assert list(_private_imports(tree, {"inspect_ai"})) == [
        ({1}, "openai._base_client"),
        ({2}, "rich.console._is_jupyter"),
        ({7, 8}, "openai._types.NOT_GIVEN"),
    ]


def test_noqa_lines_read_codes_not_prose() -> None:
    source = (
        "import a._b  # noqa: PLC2701  # reason\n"
        "import a._c  # noqa: F401 - keep this visible to the PLC2701 test\n"
        "import a._d  # noqa: F401, PLC2701  # reason\n"
        "import a._e  # PLC2701\n"
    )
    assert _noqa_lines(source, "PLC2701") == {1, 3}
