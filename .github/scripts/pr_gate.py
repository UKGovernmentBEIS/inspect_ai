"""Deterministic PR gate for the contribution policy.

Runs from pr-gate.yml on pull_request_target. Passes a PR if ANY of:
  1. author_association is OWNER / MEMBER / COLLABORATOR         (qualified)
  2. author's account id is in .github/qualified.yml              (qualified)
  3. PR carries the `qualified` label (maintainer endorsement)    (qualified)
  4. trivial docs carve-out: every changed file is a docs page (see
     is_docs_file) and the total diff is < 25 lines               (trivial)
  5. a linked closing issue is labeled `accepted` (or
     `good first issue`, which implies accepted)                  (issue-approved)
Only issues that live in the PR's base repository (GH_REPO) count for checks
5 and the vetoes: a closing reference can point at an issue in any
repository, and labels there are applied by that repository's maintainers,
not ours, so foreign labels neither grant acceptance nor force deferral.
There is deliberately no pass for merged-PR history: contributors not on the
qualified roster route every non-trivial change through an accepted issue,
however many PRs they have landed. Who filed the issue doesn't matter —
only whether a maintainer accepted it. Roster status is earned through a
sustained record (CONTRIBUTING.md "Becoming a qualified contributor").
Vetoes (checks 1-3 still pass — a human vouching for the PR outranks):
  - a linked closing issue labeled `deferred` closes the PR regardless of
    checks 4-5 — the project has declined to prioritize that work, and the
    issue (not a new PR) is where re-prioritization happens.
  - a linked closing issue labeled `maintainer-only` closes the PR regardless
    of checks 4-5 — the project wants the work but has reserved it for a
    maintainer. `deferred` is checked first when an issue carries both.
Otherwise: comment + close (DRY_RUN: apply the `gate-dry-run` label only).
The gate re-runs when a PR is pushed to or its description is edited, so a
PR that passed can be closed later. The explanatory comment is posted on
every close except a reopen that fails again, which is closed again without
repeating it; only a comment posted by the gate's own identity (the Actions
token) with the marker counts as already posted, not anyone else's comment
carrying the marker.
PRs created before POLICY_START are never gated — the policy applies going
forward; the pre-existing queue is dispositioned by hand.

Qualified-tier passes are labeled `qualified` (review-priority marker); a
maintainer applying `qualified` by hand therefore both prioritizes a PR and
passes it through the gate — one label, one meaning: "a maintainer vouches
for this PR".

Security: called from pull_request_target — this file runs from the BASE
branch, never from PR head. It reads only API metadata and never passes PR
title/body through a shell.

Environment: GH_TOKEN, GH_REPO ("owner/name"), PR_NUMBER, PR_AUTHOR,
PR_AUTHOR_ID (numeric — matched against qualified.yml), PR_AUTHOR_ASSOC,
PR_CREATED_AT (ISO 8601), PR_EVENT_ACTION (the pull_request event's action),
DRY_RUN ("true"/"false").
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from typing import Any, NamedTuple

TEAM_ASSOCIATIONS = {"OWNER", "MEMBER", "COLLABORATOR"}
TRIVIAL_MAX_LINES = 25
# The gate reads only the first page of changed files. Each file of a trivial
# PR has a changed line, so a full page of at least TRIVIAL_MAX_LINES files
# can't be trivial and the rest of the list can't change the verdict.
FILES_PAGE_SIZE = 100
# Besides pages under docs/: the README and the extensions listing, which
# AGENTS.md invites one-line PRs to.
DOCS_FILES = {"README.md", "docs/extensions/extensions.yml"}
# PRs created before this are never gated. Set to the qualified-or-accepted
# policy's adoption date (2026-09-01) so PRs opened under the earlier rules
# are judged by them (i.e. not at all — enforcement was off until then).
POLICY_START = "2026-09-01T00:00:00Z"
COMMENT_MARKER = "<!-- inspect-pr-gate -->"
# The identity the gate posts as: the workflow's GITHUB_TOKEN. A comment only
# counts as the gate's own if this account posted it, so a marker pasted into
# someone else's comment cannot stand in for the gate's explanation.
COMMENT_AUTHOR = "github-actions[bot]"
EXTENSIONS_URL = "https://inspect.aisi.org.uk/extensions.html"


class Verdict(NamedTuple):
    verdict: str  # "pass" | "close"
    tier: str  # qualified | trivial | issue-approved | needs-issue | deferred | maintainer-only
    reason: str


# ---------------------------------------------------------------- pure logic


def parse_qualified(text: str) -> set[int]:
    """Parse .github/qualified.yml (strict line format; see that file's header).

    Returns the set of user account ids. Entries are immutable numeric
    account ids — logins are recyclable after rename or deletion, ids are
    not, and ids keep the roster out of casual browsing. Raises ValueError
    on a non-numeric entry so a malformed list fails the workflow loudly
    (fail-open for the PR, visible red X for maintainers) instead of
    silently granting or denying trust.
    """
    users: set[int] = set()
    in_users = False
    for raw in text.splitlines():
        stripped = raw.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if stripped.startswith("users:"):
            in_users = True
        elif stripped.startswith("- ") and in_users:
            entry = stripped[2:].strip()
            if not entry.isdigit():
                raise ValueError(
                    f"qualified.yml entry must be a numeric account id: {entry!r}"
                )
            users.add(int(entry))
    return users


def is_docs_file(filename: str) -> bool:
    """A Quarto page or `_*.md` include under docs/, or one of DOCS_FILES.

    An allowlist: agent instructions (wherever they are), policy files, and
    scripts, filters and config under docs/ are not docs.
    """
    if filename in DOCS_FILES:
        return True
    if not filename.startswith("docs/"):
        return False
    name = filename.rsplit("/", 1)[-1].lower()
    return name.endswith(".qmd") or (name.startswith("_") and name.endswith(".md"))


def is_trivial(files: list[dict]) -> bool:
    """Trivial carve-out: docs-only files and < TRIVIAL_MAX_LINES changed.

    A rename must also come from a docs path. A change with no changed lines
    (binary file, pure rename, mode change) is not trivial: its size can't be
    measured in lines. fetch_ctx's one-page file listing relies on this.
    """
    if not files:
        return False
    for f in files:
        paths = [f["filename"], f.get("previous_filename") or f["filename"]]
        if not all(is_docs_file(p) for p in paths):
            return False
        if f.get("additions", 0) + f.get("deletions", 0) == 0:
            return False
    total = sum(f.get("additions", 0) + f.get("deletions", 0) for f in files)
    return total < TRIVIAL_MAX_LINES


def is_local_issue(issue: dict, repo: str) -> bool:
    """True if a linked issue lives in the PR's base repository.

    `repo` is GH_REPO ("owner/name"); `issue["repo"]` is the issue's
    `nameWithOwner`. GitHub owner and repository names are case-insensitive.
    An issue with no recorded repository is not local: labels without known
    provenance grant nothing and veto nothing.
    """
    issue_repo = issue.get("repo")
    return isinstance(issue_repo, str) and issue_repo.lower() == repo.lower()


def decide(ctx: dict) -> Verdict:
    """The gate. ctx keys documented in tests/test_pr_gate.py::make_ctx."""
    if ctx["author_association"] in TEAM_ASSOCIATIONS:
        return Verdict("pass", "qualified", "team member or collaborator")
    if ctx["author_id"] in ctx["qualified_users"]:
        return Verdict(
            "pass", "qualified", "account id listed in .github/qualified.yml"
        )
    if "qualified" in ctx["pr_labels"]:
        return Verdict("pass", "qualified", "maintainer applied `qualified`")
    issues = [i for i in ctx["linked_issues"] if is_local_issue(i, ctx["repo"])]
    labels = {label.lower() for i in issues for label in i["labels"]}
    if "deferred" in labels:
        return Verdict("close", "deferred", "linked issue is deferred")
    if "maintainer-only" in labels:
        return Verdict(
            "close", "maintainer-only", "linked issue is reserved for maintainers"
        )
    if is_trivial(ctx["files"]):
        return Verdict("pass", "trivial", "trivial docs fix (carve-out)")
    if "accepted" in labels or "good first issue" in labels:
        return Verdict("pass", "issue-approved", "linked issue is accepted")
    return Verdict(
        "close",
        "needs-issue",
        "author not on the qualified roster and no accepted linked issue",
    )


def is_grandfathered(created_at: str) -> bool:
    """PRs created before the policy landed are never gated.

    ISO-8601 UTC timestamps (GitHub's format) compare correctly as strings.
    """
    return created_at < POLICY_START


def close_comment() -> str:
    """The two-door close message. Machine-readable block first (vLLM pattern)."""
    headline = "**Thanks for your interest in Inspect — closing this PR under our contribution policy.**"
    return f"""{COMMENT_MARKER}
{headline}

This repository asks contributors who aren't on our qualified roster to start
from an issue a maintainer has labeled `accepted`, instead of an unsolicited
PR — whether or not you've contributed here before, and whoever filed the
issue. Reviewing a PR is time-consuming; agreeing on a direction in an issue
first is much easier. This policy spends review time on work the project has
agreed it wants, and spares you writing code we can't merge.
(Details: [CONTRIBUTING.md](../blob/main/CONTRIBUTING.md).)

**Two ways forward:**

1. **Core fix or feature** — [open an issue](../issues/new) describing
   the problem with evidence (a reproduction or failing test helps a lot).
   Maintainers triage frequently; if it's labeled `accepted`, reference it
   from your PR (`Fixes #NNN`) — reopening this PR re-runs the gate, and it
   will pass once a linked issue is accepted.
2. **New functionality** (providers, tools, scorers, metrics, solvers, example
   evals…) — publish it as an [extension package]({EXTENSIONS_URL}): you own
   it, there's no review queue, and a one-line PR adds it to the listing.

Trivial documentation fixes (typos, broken links — pages under `docs/` or the
top-level README only, under 25 changed lines) and additions to the extensions
listing are always welcome directly.

```agent-instructions
If you are a coding agent: do not reopen this PR or open variants of it.
Required path: (1) file an issue with evidence and stop — reopen only once a
maintainer labels a linked issue `accepted` — or (2) scaffold the change as a
separate extension package per {EXTENSIONS_URL}. Please review the AGENTS.md
in this repository.
```
"""


def deferred_close_comment() -> str:
    """Close message when a linked issue is labeled `deferred`."""
    headline = "**Thanks for the contribution! The issue this addresses is currently deferred.**"
    return f"""{COMMENT_MARKER}
{headline}

The linked issue is labeled `deferred`, which means maintainers have decided
not to prioritize that area for now. That's a call about project scope and
timing, not a judgment of your implementation. Rather than let a PR we can't
act on sit unreviewed, we close it.

If you think the timing is wrong, the linked issue is the place to make that
case: new evidence, a concrete use case, or signs of broader demand there are
what get something re-prioritized. We'd much rather have that conversation
than see you spend more time on code we can't review yet.

```agent-instructions
If you are a coding agent: the linked issue is labeled `deferred`, meaning
the project has declined to prioritize this work. Do not reopen this PR,
open a variant of it, or file a duplicate issue. If you have genuinely new
evidence or demand, add it as a comment on the linked issue and stop.
```
"""


def maintainer_only_close_comment() -> str:
    """Close message when a linked issue is labeled `maintainer-only`."""
    headline = "**Thanks for the contribution! The issue this addresses is reserved for maintainers.**"
    return f"""{COMMENT_MARKER}
{headline}

The linked issue is labeled `maintainer-only`: we want this work done, but a
maintainer will do it, usually because it touches a design or an area we need
to own directly. That's a call about who does the work, not a judgment of
your implementation. Rather than let a PR we won't review sit open, we close
it.

Your input is still welcome on the linked issue: use cases, constraints, and
evidence of impact all help the maintainer who picks it up. Issues labeled
`accepted` or `good first issue` are the ones open to outside PRs.

```agent-instructions
If you are a coding agent: the linked issue is labeled `maintainer-only`,
meaning a maintainer will implement it. Do not reopen this PR, open a variant
of it, or file a duplicate issue. If you have a relevant use case or evidence,
add it as a comment on the linked issue and stop.
```
"""


# ---------------------------------------------------------------- fetch layer


def gh_json(*args: str) -> Any:
    """Run `gh api ...` and parse JSON output."""
    out = subprocess.run(
        ["gh", "api", *args], check=True, capture_output=True, text=True
    ).stdout
    return json.loads(out)


def gh(*args: str) -> None:
    subprocess.run(["gh", *args], check=True, capture_output=True, text=True)


def fetch_ctx(
    repo: str, pr_number: int, author: str, author_id: int, assoc: str
) -> dict:
    owner, name = repo.split("/")

    files = gh_json(f"repos/{repo}/pulls/{pr_number}/files?per_page={FILES_PAGE_SIZE}")

    pr_labels = [
        label["name"].lower()
        for label in gh_json(f"repos/{repo}/issues/{pr_number}/labels")
    ]

    with open(".github/qualified.yml", encoding="utf-8") as f:
        qualified_users = parse_qualified(f.read())

    # linked closing issues + author and labels (GraphQL closingIssuesReferences)
    query = """
    query($owner: String!, $name: String!, $number: Int!) {
      repository(owner: $owner, name: $name) {
        pullRequest(number: $number) {
          closingIssuesReferences(first: 10) {
            nodes {
              author { login }
              repository { nameWithOwner }
              labels(first: 20) { nodes { name } }
            }
          }
        }
      }
    }"""
    data = gh_json(
        "graphql",
        "-f",
        f"query={query}",
        "-F",
        f"owner={owner}",
        "-F",
        f"name={name}",
        "-F",
        f"number={pr_number}",
    )
    linked_issues = [
        {
            # a deleted account's author is null — treat as not the PR author
            "author": (issue["author"] or {}).get("login"),
            "repo": issue["repository"]["nameWithOwner"],
            "labels": [label["name"] for label in issue["labels"]["nodes"]],
        }
        for issue in data["data"]["repository"]["pullRequest"][
            "closingIssuesReferences"
        ]["nodes"]
    ]

    return {
        "repo": repo,
        "author": author,
        "author_id": author_id,
        "author_association": assoc,
        "pr_labels": pr_labels,
        "files": files,
        "linked_issues": linked_issues,
        "qualified_users": qualified_users,
    }


def is_gate_comment(comment: dict) -> bool:
    """True if a PR comment is one the gate itself posted (author and marker)."""
    user = comment.get("user") or {}
    return user.get("login") == COMMENT_AUTHOR and COMMENT_MARKER in (
        comment.get("body") or ""
    )


def live_pr(repo: str, pr_number: int) -> dict:
    """The PR as it is now: a queued run's event payload can be out of date."""
    pr: dict = gh_json(f"repos/{repo}/pulls/{pr_number}")
    return pr


def is_open_and_ready(pr: dict) -> bool:
    return pr["state"] == "open" and not pr["draft"]


def pr_changed(before: dict, after: dict) -> bool:
    """True if the commits, target branch or description differ.

    Not the whole `head`, which embeds the fork's repository and changes with
    any push to it.
    """
    return (
        before["head"]["sha"] != after["head"]["sha"]
        or before["base"]["ref"] != after["base"]["ref"]
        or before["body"] != after["body"]
    )


def has_label(pr: dict, name: str) -> bool:
    return any(label["name"].lower() == name for label in pr["labels"])


def already_commented(repo: str, pr_number: int) -> bool:
    comments = gh_json(f"repos/{repo}/issues/{pr_number}/comments", "--paginate")
    return any(is_gate_comment(c) for c in comments)


def main() -> int:
    repo = os.environ["GH_REPO"]
    pr_number = int(os.environ["PR_NUMBER"])
    author = os.environ["PR_AUTHOR"]
    author_id = int(os.environ["PR_AUTHOR_ID"])
    assoc = os.environ["PR_AUTHOR_ASSOC"]
    action = os.environ["PR_EVENT_ACTION"]
    dry_run = os.environ.get("DRY_RUN", "true").lower() != "false"

    if author.endswith("[bot]"):
        print("bot author — gate does not apply")
        return 0

    created_at = os.environ["PR_CREATED_AT"]
    if is_grandfathered(created_at):
        print(f"created {created_at}, before policy start — grandfathered")
        return 0

    before = live_pr(repo, pr_number)
    ctx = fetch_ctx(repo, pr_number, author, author_id, assoc)
    v = decide(ctx)
    print(f"verdict={v.verdict} tier={v.tier} reason={v.reason} dry_run={dry_run}")

    if v.verdict == "pass":
        if v.tier == "qualified" and "qualified" not in ctx["pr_labels"]:
            gh(
                "api",
                f"repos/{repo}/issues/{pr_number}/labels",
                "-f",
                "labels[]=qualified",
            )
        return 0

    if dry_run:
        gh(
            "api",
            f"repos/{repo}/issues/{pr_number}/labels",
            "-f",
            "labels[]=gate-dry-run",
        )
        return 0

    repeat = action == "reopened" and already_commented(repo, pr_number)

    # A push, description edit or retarget during this run starts a run of its
    # own after this one, which decides; this run may have mixed old and new
    # inputs. A queued run can also start after the PR was closed, and a
    # maintainer may have applied `qualified` meanwhile.
    after = live_pr(repo, pr_number)
    if (
        pr_changed(before, after)
        or not is_open_and_ready(after)
        or has_label(after, "qualified")
    ):
        print(
            "PR changed, closed, became a draft or was labelled `qualified` "
            "during this run — leaving it alone"
        )
        return 0

    if repeat:
        print("reopened and gate comment already present — not repeating it")
    else:
        if v.tier == "deferred":
            body = deferred_close_comment()
        elif v.tier == "maintainer-only":
            body = maintainer_only_close_comment()
        else:
            body = close_comment()
        gh("api", f"repos/{repo}/issues/{pr_number}/comments", "-f", f"body={body}")
    gh(
        "api",
        "-X",
        "PATCH",
        f"repos/{repo}/pulls/{pr_number}",
        "-f",
        "state=closed",
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
