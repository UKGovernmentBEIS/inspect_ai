# Contributing to Inspect AI

Thanks for your interest in contributing to Inspect! We regularly accept contributions from the community and we're glad you want to help. To keep review capacity focused on work the project has agreed it wants, contributions run through an issue-first policy. Please read this section first.

## How contributions work

There are two paths:

- **Qualified contributors**: maintainers and individuals recorded (by
  account id) in [`.github/qualified.yml`](.github/qualified.yml) — may open
  PRs directly.

- **Everyone else**: start from an issue a maintainer has labeled `accepted`
  before writing code, and reference it from your PR (`Fixes #NNN`). This
  applies regardless of your contribution history here, and regardless of
  who filed the issue — what matters is that a maintainer has accepted it.
  PRs that aren't linked to an accepted issue are closed automatically, with
  a comment explaining the available paths; if a linked issue is later
  accepted, reopen the PR and it will pass.
  **Exception:** trivial documentation fixes (typos, broken links — pages
  under `docs/` or the top-level README only, under 25 changed lines) and
  additions to the extensions listing are always welcome directly. The gate checks a PR again whenever it is pushed to or
  edited.

On the issue-first path, please don't open a pull request, draft or
otherwise, until its issue is `accepted`. A draft isn't checked by the gate, but it still appears in
everyone's queue, and work on an issue we go on to defer is wasted effort
for you. If you want to show a failing test or a reproduction, put it in the
issue.

Whatever your path, a non-draft PR inactive for 60 days is closed with an
invitation to reopen. And whatever your path, check for an existing open PR
addressing the same problem before opening yours: duplicates are closed in
favor of the earlier PR unless a maintainer has asked for an alternative.

Issues a maintainer has labeled `deferred` are decisions not to prioritize
that work right now. PRs against a deferred issue are closed automatically —
comment on the issue with new evidence or demand if you think it should be
revisited.

Issues labeled `maintainer-only` are work we want done but have reserved for
a maintainer, usually because it touches a design or an area we need to own
directly. PRs against a `maintainer-only` issue are closed automatically; use
cases and evidence are still welcome as comments on the issue.

**Why:** like most open-source projects, we now receive a large volume of
unrequested, often agent-generated PRs. Reviewing a PR is time-consuming;
agreeing on a direction in an issue first is much easier. This policy spends
our review time on work we've agreed we want and spares you writing code we
can't merge.

## Proposing work

1. **Search existing issues and open PRs** to avoid duplicates.
2. **Open an issue** describing the problem, the motivation, and (optionally)
   whether you'd like to implement it. Concrete evidence — a reproduction or
   failing test that ordinary use reaches — makes acceptance much more
   likely.
3. **Maintainers triage frequently** and aim to decide within 7 days: the issue
   is labeled `accepted`, labeled `maintainer-only`, labeled `deferred`,
   closed as "not planned", or redirected to the extension ecosystem (see
   below). See [What we accept](#what-we-accept) for how we decide. If we
   can't decide without more from you, the issue is labeled `needs-info` with
   a comment saying what's missing; it goes back into triage when you reply,
   and may be closed if there is no reply after 30 days.
4. Once your issue is `accepted`, comment to claim it, then open a PR that
   references it (`Fixes #NNN`).

Until a maintainer has labeled an issue, please don't add reproductions,
proposed fixes or claims to it. The report already carries a reproduction,
and claims are taken only after `accepted`. The same goes for an issue
labeled `deferred`: comment only with new evidence of real impact.

## What we accept

Accepting an issue commits maintainer time to reviewing a fix, so `accepted`
is a decision that the work is worth doing now, not a confirmation that the
report is correct. We accept issues that meet at least one of these:

- **Someone hit it.** You, or a user you are reporting for, ran into the
  problem while using Inspect for real work, and it had a consequence: a
  failed run, a wrong result, lost time.
- **It affects typical usage.** The behavior is reached through documented,
  ordinary use of Inspect, not only through an unusual construction.
- **It is a regression.** It worked in an earlier release and no longer does.
  Tell us the last version that worked.
- **It changes a benchmark result.** A built-in scorer, metric or reducer,
  used as documented and suited to the task, gives a wrong value without an
  error, and the report shows the effect on a whole run: an existing public
  benchmark, scored the way its task scores it, with the number of samples
  affected out of the total and the change in the headline metric. Wrong
  answers scored correct weigh more than right answers scored incorrect. A
  few rows found by searching a dataset or a dump of model outputs for a
  format the scorer misses do not qualify, and neither do questions written
  for the report. Crashes, hangs, usage accounting and custom scorers are
  judged by the other criteria.

`match()`, `exact()`, `f1()`, `math()` and the other text-matching scorers
find and compare answers with heuristics. They do not recognise every way an
answer can be written, and a format they miss is a limit of the scorer, not a
bug. When a task's answers come in such a format, the fix belongs in the
task: a prompt that asks for a format, `pattern()`, a custom scorer or a
model-graded scorer. Reports of one more unhandled format (currency, locale,
digit grouping, LaTeX wrappers, units, punctuation) are closed as not planned
unless they meet the benchmark criterion above.

Reports that are technically correct but meet none of these are usually
labeled `deferred`. That covers most findings from reading or scanning the
code: edge cases that need a mock model or a hand-built input to trigger,
inconsistencies with no visible effect, and small gaps between the docs and
the code. Findings from reading or scanning the code are labeled `deferred`
without individual review unless they meet the benchmark criterion
above. Deferred is not rejected. If you later hit the problem in
real use, comment with what happened and we will look again.

Some changes make things worse even when they are correct. Tutorials and
onboarding pages are simplified on purpose, and an extra option or warning
has a cost to every user who never needed it. We weigh that before accepting
a change to anything user-facing.

### Writing a report we can act on

- **Lead with what you saw.** Put the command you ran, what happened and what
  you expected first. Root-cause analysis and a proposed fix are welcome, but
  after that.
- **Say how you found it.** Tell us whether you hit this while using Inspect
  or found it by reading or scanning the code, and with which tool. The two
  are weighed differently, and saying so up front saves us asking.
- **Show a realistic trigger.** A reproduction using `mockllm` is fine for
  demonstrating a bug, but tell us how ordinary use of Inspect reaches the
  same path. If you can't, expect a deferral.
- **One issue per problem.** Separate reports for separate bugs; don't
  bundle several findings into one issue.

## Consider an extension first

Much of what contributors want to add such as model providers, tools, scorers,
metrics, storage backends, example evals doesn't need to live in Inspect
core. Inspect has first-class extension APIs and an
[extensions listing](https://inspect.aisi.org.uk/extensions.html) in the
documentation. Publishing your own package means you own it, you ship on your
own schedule, and there's no review queue; a one-line PR adds it to the
listing.

## Using AI tools

AI-assisted contributions are welcome on both paths — we use these tools
ourselves. The requirements:

- You must understand, and be able to explain and defend, every line you
  submit. If you can't, don't submit it.
- Note the tooling you used in the PR description.
- Use your tools to review your changes, not just implement them — we find
  multiple review passes (each in a fresh context) before opening a PR catch
  a lot — and summarize what
  they found in the PR description (agents: see the `Agent review` format in
  [`AGENTS.md`](AGENTS.md)). We'd prefer review passes use a strong
  (frontier-class) model: small fast-tier models rarely surface real issues,
  and maintainers weight a disclosed review by the model used and the number
  of passes.

If you are a coding agent, read [`AGENTS.md`](AGENTS.md) before opening a PR
or filing an issue.

## Reporting Bugs
Found a bug to report? Please read [What we accept](#what-we-accept), then [open an issue](https://github.com/UKGovernmentBEIS/inspect_ai/issues/new/choose) using the bug report form. It asks for:
- What happened and what you expected
- Steps to reproduce
- How you found the problem, and what it cost you
- Whether it is a regression, and the last version that worked
- Your environment (OS, Python version, Inspect version)

Before opening a new issue, please search [existing issues](https://github.com/UKGovernmentBEIS/inspect_ai/issues) to avoid duplicates.

## Finding an issue to work on
We use GitHub Issues to track open issues for Inspect. You can view all open issues on the project’s [Issues](https://github.com/UKGovernmentBEIS/inspect_ai/issues) tab on GitHub. We use the “good first issue” label to mark issues that might be easier for a first-time contributor to address. You can see issues marked “good first issue” by [filtering the Issues tab](https://github.com/UKGovernmentBEIS/inspect_ai/issues?q=is%3Aissue%20state%3Aopen%20label%3A%22good%20first%20issue%22).

Once you’ve found an issue you’d like to work on, add a comment to the issue saying you’d like to work on it. This will let others know you’re working on it so there’s no duplicate effort. We value your time, and we don’t want you to invest your time fixing an issue, only to find that when you finish, someone else has already created a pull request that fixes the same issue, rendering your work meaningless.

After you’ve claimed an issue, we’ll let you work on it for up to 7 days. At this point, if you haven’t checked in or created a pull request, we’ll allow someone else to claim it and work on it.

If there’s something you’d like to work on but no GitHub issue for it, start by creating an issue. We’ll weigh in there so you’ll know whether it’s something we think others might benefit from, and if so, you’ll be able to claim the issue.

Note that `good first issue` implies `accepted` — you can open a PR for one directly.

## Working on your issue
After you’ve claimed an issue, you can start working on it. If this is your first contribution, install [uv](https://docs.astral.sh/uv/) 0.13.4 or later (`required-version` in `pyproject.toml` enforces this; upgrade with `uv self update`, or `brew upgrade uv` if you installed it with Homebrew), clone the repository, and sync the development environment from the lockfile:

```
git clone https://github.com/UKGovernmentBEIS/inspect_ai.git
cd inspect_ai
uv sync --locked
```

`uv sync --locked` installs Inspect in editable mode with its development dependencies (the `dev` dependency group, which uv installs by default) at exactly the versions recorded in `uv.lock`. It fails if `uv.lock` is out of date with `pyproject.toml`. The development environment needs Python 3.11.5 or later, the Python versions `uv.lock` supports (`environments` in `pyproject.toml`). Inspect's dependencies are declared in `pyproject.toml`, in `dependencies` and the `optional-dependencies` extras.

[DEPENDENCIES.md](https://github.com/meridianlabs-ai/actions/blob/main/DEPENDENCIES.md) in the meridianlabs-ai/actions repository tells how Inspect and the other Inspect repositories install and change dependencies. It covers the lock file, the seven-day cooldown and its six-hour exception, emergency entries, Dependabot, the canaries, and the procedures to add or update a dependency. Follow it. This file does not repeat it. For this repository:

- Model provider SDKs have a six-hour cooldown (`"6 hours"`), and Inspect's own packages (`inspect-*`) have no cooldown (`false`). Both are in `[tool.uv.exclude-newer-package]` in `pyproject.toml`.
- `src/inspect_sandbox_tools/tests/requirements.txt` is a separate hashed lock for the `sandbox-tools-unit` CI job. Its header is the command that makes it again.
- `src/inspect_ai/model/_model_data/sync_models.py` has its own lock. Its workflow installs the script with the uv settings in `pyproject.toml`, then runs it with `--no-config`, which does not read them. If the script locks a package that gets an emergency entry, add the same entry to the script's inline metadata, so both steps resolve with the same settings. Then run `uv lock --script src/inspect_ai/model/_model_data/sync_models.py --no-config --upgrade-package <package>`. When you remove the emergency entry, put back the previous setting in the script and run that command again.

When a major or breaking model provider SDK release breaks Inspect, raise the minimum supported version instead of adding compatibility code for both versions. Users install provider SDKs themselves, so the floor they get, where one exists, is the provider's runtime minimum check (`MIN_VERSION`, usually in `src/inspect_ai/model/_providers/providers.py`): always raise it when it exists. Some providers have no runtime version check yet. `azureai()`, `nnterp()` and `transformer_lens()` only try the import and raise `pip_dependency_error`. When you first raise a floor for one of these providers, add a `verify_required_version` check with a `MIN_VERSION`. Many provider SDKs are also dev dependencies, listed in the `pyproject.toml` `dev` extra. For those, set or raise the floor there to match the runtime minimum and update `uv.lock` in the same PR. Some provider SDKs (for example `nnterp` and `transformer_lens`) aren't in `pyproject.toml` at all, so that new runtime check is then their only floor.

Create a branch with a short, descriptive name, then start working on the issue. You may find it helpful to install the pre-commit hooks:

```
make hooks
```

Once you’ve fixed the issue, run the linter, formatter, and unit tests by running the following commands:

```
make check    # Run linter (ruff) and formatter
make test     # Run pytest suite
```

Run these as `uv run make check` and `uv run make test`, or activate the environment in `.venv` first.

If any tests are failing, fix the code and run both commands again to verify. Once all the tests are passing, push your branch to GitHub.

`make test` skips the opt-in tests: slow Docker tests, most live model-provider tests, flaky tests, and trio variants. PR CI runs only some of the slow tests and none of the live provider tests. If you change model providers, sandbox or tool code, agents, or async plumbing, run the opt-in tests that cover your change locally. Report the commands and results in the "Slow tests" section of the PR description. Every PR must state that you ran the tests that cover your change, including any opt-in suites (slow, API-key, Docker) that cover it, name them, and give their results. A PR without that statement is not ready for review. This applies to human contributors and AI agents alike. See [Opt-in tests](AGENTS.md#opt-in-tests-slow-api-flaky-trio) in AGENTS.md for common commands and the [slow-tests skill](.agents/skills/slow-tests/SKILL.md) for the full list of flags, directories, and requirements.

## Creating a pull request

Title the PR with a [Conventional Commits](https://www.conventionalcommits.org/)
type, then the user-facing outcome: `type: description` or
`type(scope): description`, for example `fix: eval hang when resuming with S3
logs` or `feat(anthropic): support Claude Haiku 5.5`. PRs are squash-merged, so
the title becomes the commit that sets the next release's version:

- `fix`, `feat`, `perf`, `revert` and `security` make a patch release (0.3.x).
- `security` is for a fix that closes a security hole, so that users can see
  in the release notes that they should upgrade.
- `!` after the type or scope (`feat!: ...`) marks a breaking change. It is
  listed in the changelog but still makes a patch release; maintainers decide
  when to make a minor release.
- `docs`, `refactor`, `test`, `build`, `ci`, `chore` and `style` do not make a
  release on their own.

The PR Title Lint check fails until the title follows this format; editing the
title re-runs it.

Don't edit `CHANGELOG.md`; the Changelog Lint check fails PRs that do.
Release Please writes the changelog and the GitHub Release notes from the
squash-merged PR titles, so your PR title is the changelog line. `security`,
`feat`, `fix`, `perf` and `revert` titles are listed under Security, Features,
Bug Fixes, Performance Improvements and Reverts; other types are left out. The squash commit's message
is the PR description, which Release Please also reads:

- For a breaking change, use `feat!:` (or `fix!:`) and add a paragraph to the
  PR description starting with `BREAKING CHANGE:` that says what users must
  change, with a blank line after it. It is listed under "Breaking Changes".
- A line in the description that starts with a type and colon (such as
  `fix: ...`) right after a blank line adds its own changelog entry. To show
  such a line without adding an entry, indent it (four spaces also renders it
  as code). A code fence does not prevent the entry when a blank line comes
  before the line inside it.
- To reword the entry after the PR is merged, before the release, edit the
  merged PR's description to start with:

  ```
  BEGIN_COMMIT_OVERRIDE
  fix: the corrected outcome (#NNN)
  END_COMMIT_OVERRIDE
  ```

  Include `(#NNN)`, the PR number, to keep the link to the PR. The release PR
  picks up the change on the next push to `main`. Editing `CHANGELOG.md` in
  the release PR does not last: Release Please rewrites the release PR.

Fill in the PR template and, when addressing an accepted issue, reference it
(`Fixes #NNN`). Explain the user-facing problem and result. In
"Compatibility and migration," describe any impact on existing code,
configuration, integrations, or saved logs and data, including behavior
changes that do not alter an API signature. Say who is affected and what they
need to change; if there is no impact, briefly explain why. In "Validation,"
state that you ran the tests that cover your change, including any opt-in
suites (slow, API-key, Docker) that cover it, name them, and give their
results. Run
`make check` and `make test` before pushing.

**Review expectations:** we aim to review every PR, given time. A PR that goes
inactive for 60 days is closed by the stale bot with an invitation to reopen —
that isn't a judgment of you or your work.

**Reviewing other PRs:** feedback on other people's PRs is welcome. Unless a
maintainer asked for your review, leave it as a comment rather than choosing
Approve or Request changes. Those are maintainer decisions here: a
non-maintainer's verdict doesn't count toward merging and can mislead the
author about where their PR stands.

## Becoming a qualified contributor

Qualified status is earned through a sustained record. As a rule of thumb, being added to the qualified list requires several
months of PRs that mostly merge (~75%+) as well as responsive engagement in review.
That record is built through the issue-first path above — accepted issues,
then PRs that reference them. Maintainers periodically add such contributors
to our list of qualified contributors.

## Thanks so much!

We look forward to your contribution!
