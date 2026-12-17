import ast
import json
import subprocess
import sys
from collections.abc import Iterator
from importlib.machinery import PathFinder
from pathlib import Path

REPO_ROOT = Path(__file__).parents[1]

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

# fsspec documents its underscore coroutines as its async API.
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


def _declared_names(tree: ast.AST) -> Iterator[str]:
    for node in ast.walk(tree):
        match node:
            case ast.FunctionDef() | ast.AsyncFunctionDef() | ast.ClassDef():
                yield node.name
            case ast.Attribute(ctx=ast.Store()):
                yield node.attr
            case ast.Name(ctx=ast.Store()):
                yield node.id
            case ast.alias(asname=str() as asname):
                yield asname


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
        name for file in files for name in _declared_names(ast.parse(file.read_bytes()))
    }


def test_no_new_third_party_private_api_use() -> None:
    """src/ must not reach into another package's private API.

    This is a test rather than SLF001 in the ruff config because SLF001
    flags every `obj._name` access and cannot tell whose name it is. On src/
    it flags about 670 accesses to our own names (tests/ adds about 3,400).
    A `noqa` on each would bury the third-party uses, and
    `extend-ignore-names` would need about 237 of our names and would also
    hide the third-party uses that share one (at least 19 today).

    So this runs SLF001 and drops the names our own packages declare. A
    third-party use that is allowed takes `# noqa: SLF001  # <reason>` and an
    entry in suppressions.json, like any other suppression. A third-party
    name that one of our packages also declares is not caught.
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
