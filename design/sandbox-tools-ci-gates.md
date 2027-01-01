# Sandbox Tools CI Gates

Design for the CI jobs that protect the sandbox-tools injection pipeline on pull requests. See issue #3704 for background.

## Problem

The sandbox-tools binary (`inspect-sandbox-tools`) is injected into user containers at runtime. There are two artifact flavors:

- **Published `-v{N}`**: built by maintainers and uploaded to S3. The PyPI publish flow downloads the S3 artifact and bundles it into the wheel (under `src/inspect_ai/binaries/`), so PyPI users resolve it via the local-file path with no runtime S3 access. The sdist has no binaries; an install built from the sdist (e.g. conda-forge) downloads them from S3 at first use, verified against `SHA256SUMS`. Editable installs whose sandbox-tools source matches `main` fall through to an S3 download at first use and cache the result locally.
- **`-v{N}-dev`**: built locally via Docker. Used by contributors iterating on the injectable source; never published to S3.

Selection happens in `sandbox.py::_get_install_state()`, which classifies an editable install as `clean` or `edited` by diffing `sandbox_tools_version.txt` and the injectable inputs against `main`. Those inputs are the git pathspecs in `src/inspect_ai/tool/_sandbox_tools_utils/injectable_paths.txt`: the source under `src/inspect_sandbox_tools/` (minus `*.md`, `design/`, `tests/`, which don't ship in the binary) plus the build files that feed it (the Dockerfiles, conda locks, `requirements.txt`, and the build scripts). The CI `injectable_src` detection reads the same file, so the two can't drift. CI skips the `-dev` build for excluded-only changes, so classifying them `edited` would resolve a `-dev` binary that was never built. `edited` forces the `-dev` name; `clean` uses the published name. Index installs (no `direct_url.json`) are classified `pypi` and use the published non-dev binary: bundled in the wheel, or downloaded from S3 when built from the sdist.

The CI gates exist to prevent two failure modes:

1. **Regression in sandbox-related tool behavior.** The end-to-end tests under `tests/tools/` that exercise real sandboxes are too slow to run in the normal test gate, so they're excluded there and run in a dedicated slow-test gate instead. That gate only triggers when a PR touches code that could plausibly regress them — the host-side tool code, the injectable, or the tests themselves. PRs touching those paths pay the cost of the slower tests; PRs that don't, don't.
2. **Merging injectable changes that haven't been published.** If any injectable input changes (the source, or a build file such as `requirements.txt` or a Dockerfile; see `injectable_paths.txt`) but `sandbox_tools_version.txt` isn't bumped (and the new `v{N}` isn't uploaded to S3), the next PyPI wheel build will either fail or bundle the wrong binary, and editable installs on `main` will S3-download a binary that doesn't match the source tree. The gates force the bump and verify the S3 upload before the PR can land. So a build-file-only change — including a security re-lock of `requirements.txt` — is released like any other content change: bump, publish, and commit the digests in the same PR (see `src/inspect_sandbox_tools/design/RELEASING.md`).

## Package test gate

Separate from the slow integration gates below, the **`sandbox-tools-unit`** job runs the package's complete test suite (`src/inspect_sandbox_tools/tests/`) on any change under `src/inspect_sandbox_tools/**` — including test-only changes. The root `test` job neither collects these tests (`testpaths` is limited to `tests/`) nor installs the `inspect_sandbox_tools` package. The dedicated job installs the package with its test dependencies, including `pytest-asyncio`, into its own venv from a hashed lock (`src/inspect_sandbox_tools/tests/requirements.txt`, whose header is the command that regenerates it); targeting the nested test path makes pytest load the package's config (`asyncio_mode=auto`). It needs no Docker or built binary, so it gives earlier feedback than the Docker-based integration gates.

## Gates

Five jobs run on PRs. The two slow test jobs run in parallel:

```
detect-slow ──► check-version-bump ──┬──► slow-tool-tests-dev ──────┬──► slow-tool-tests-gate
                                     └──► slow-tool-tests-release ──┘
```

- **`detect-slow`** — detects whether the PR touches tool-related paths relative to the PR base branch. Emits `tools_changed` and `injectable_src_changed`. `injectable_src_changed` is computed by diffing the pathspecs in `injectable_paths.txt` (the injectable source plus the build files that feed the binary) against the base ref. Documentation under the injectable tree (`*.md`, `design/`) doesn't ship in the built binary, so it counts toward `tools_changed` but not `injectable_src_changed`.
- **`check-version-bump`** — fast, cheap. Reads `sandbox_tools_version.txt` on the PR and on the base branch. Enforces the invariant "injectable source and version move together": fails when the injectable source changed without a version above the base (normally `N+1`; any bump above `N` is accepted so a burned version can be skipped; see `src/inspect_sandbox_tools/design/RELEASING.md`), and also when the version was bumped without an injectable change.
- **`slow-tool-tests-dev`** — runs `pytest --runslow -m slow tests/tools/`. Green = "your code works from a developer perspective." Conditionally builds a `-dev` binary in CI when the PR changed the injected code; otherwise uses the published `v{N}` via the runtime's normal S3 download path.
- **`slow-tool-tests-release`** — runs only when a version bump is present. Prechecks S3 for the bumped version's artifacts; on 404 fails fast with a message telling the maintainer to run `scripts/release-sandbox-tools.sh`. On success, downloads the published artifacts, checks each was attested by a successful `sandbox-tools-build.yml` run on `main` whose built commit has the same build inputs as the PR (see RELEASING.md step 3), and re-runs the slow tests against them. Maintainer reruns this job manually from the Actions UI after publishing.
- **`slow-tool-tests-gate`** — always runs, and fails if any of the four jobs above failed or was cancelled. This is the check to require for merging (see [Merge blocking](#merge-blocking)).

## Behavior matrix

When `detect-slow` returns false, none of the downstream gates execute and `slow-tool-tests-gate` passes. The table describes the four possibilities when `detect-slow` returns true. `N` = version on the PR base branch.

| Scenario | injectable src | `...version.txt` | check-version-bump | slow-tool-tests-dev | slow-tool-tests-release |
|---|---|---|---|---|---|
| Tool changes unrelated&nbsp;to&nbsp;the&nbsp;injectable | unchanged | unchanged | pass | **run** — no build; pytest resolves `v{N}` via normal S3 download path | skip |
| Same as above with mistaken&nbsp;version.txt&nbsp;change | unchanged | any change | **fail** — "unexpected version bump" | skip | skip |
| Injectable change with&nbsp;correct&nbsp;bump | changed | bumped above N (normally N+1) | pass | **run** — conditional build; pytest uses the freshly-built `-dev` binary | **run** — precheck the bumped version; download; pytest with `INSTALL_STATE = clean` |
| Injectable change, bump&nbsp;missing&nbsp;or&nbsp;wrong | changed | not bumped above N | **fail** — "missing or incorrect version bump" | skip | skip |

## Gate conditions

- `check-version-bump`: `needs: detect-slow`; `if: tools_changed == 'true'`. Enforces that injectable source and version move together — passes when both changed (injectable edit + a bump above N) or neither changed; fails otherwise. Emits `version_correctly_bumped` for downstream jobs.
- `slow-tool-tests-dev`: `needs: [detect-slow, check-version-bump]`; `if: tools_changed == 'true'`; build step conditional on `injectable_src_changed || version_correctly_bumped`.
- `slow-tool-tests-release`: `needs: [detect-slow, check-version-bump]`; `if: tools_changed == 'true' && version_correctly_bumped == 'true'`.
- `slow-tool-tests-gate`: `needs` all four jobs; `if: always()`. Passes only if every result is `success` or `skipped`.

## Merge blocking

`main` is protected by a repository ruleset, and auto-merge waits only for the status checks that ruleset requires. `slow-tool-tests-gate` is the check to require for this chain. A repository admin adds it to the ruleset; the workflow can't do that itself.

Don't require the individual jobs. GitHub treats a skipped required check as passing, and a job is skipped when a job it needs fails. With `slow-tool-tests-release` required directly, an injectable change without a version bump would fail `check-version-bump`, skip `slow-tool-tests-release`, and be allowed to merge. The gate sees the failure.

With the gate required:

- A PR that doesn't touch tool code isn't held up: the chain is skipped and the gate passes.
- A PR that bumps the version can't merge until its binaries are published and `slow-tool-tests-release` passes. Rerunning that job also reruns the gate.
- The release PR isn't held up. It gets its checks from a dispatched `build.yml` run, where the chain is skipped and the gate passes. For the same reason, don't dispatch `build.yml` on the branch of a PR that changes tool code: it reports a passing gate without testing anything.
- A PR whose last CI run predates the gate has no `slow-tool-tests-gate` check and waits until a new run reports one. Updating its branch starts one.

## `INSPECT_SANDBOX_TOOLS_INSTALL_STATE` escape hatch

`slow-tool-tests-release` tests against the downloaded non-dev bumped version, but the runtime's install-state check would return `edited` on a release PR (because `sandbox_tools_version.txt` differs from main) and resolve the `-dev` name. To avoid duplicating the divergence logic, the release gate sets `INSPECT_SANDBOX_TOOLS_INSTALL_STATE=clean`, forcing the non-dev resolution. The dev gate does not set it — the host-side-change case relies on the natural `clean` classification to exercise the real S3 download path.
