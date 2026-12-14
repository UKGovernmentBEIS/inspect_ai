# Release process

`inspect_ai` releases are cut by [Release Please](https://github.com/googleapis/release-please)
and published to PyPI and npm by GitHub Actions with trusted publishing.

## Normal release

1. **PR titles set the version.** PRs are squash-merged and their titles follow
   Conventional Commits (enforced by `pr-title-lint.yml`). Since the last
   release, any `fix`, `feat`, `perf`, `revert` or `security`, or any breaking change (`!`
   on any type, including `chore!:`), makes the next release a patch (0.3.x).
   Other types make no release on their own, except a commit whose message ends
   with a `Release-As: X.Y.Z` footer, which makes a release of that version. A
   breaking change is listed under "Breaking Changes" but still makes a
   patch: the config sets `"versioning": "always-bump-patch"`, which ignores
   breaking changes when choosing the version (see [Minor or major
   release](#minor-or-major-release)). Config: `.release-please-config.json`;
   the last released version: `.release-please-manifest.json`.
2. **Release PR.** On every push to `main`, `release.yml` runs Release Please,
   which opens or updates the release PR (branch
   `release-please--branches--main`, title `chore(main): release X.Y.Z`). The
   PR bumps the manifest and `fallback_version` in `pyproject.toml`, and adds
   the version's section to `CHANGELOG.md` (see [Changelog](#changelog)).
   setuptools-scm uses `fallback_version` only in a checkout with no release
   tags, such as Dependabot's, so that it still satisfies the co-released
   packages' `inspect-ai` floors. `release.yml` then renames the breaking changes
   heading (see [Changelog](#changelog)) and dispatches `build.yml`,
   `changelog-lint.yml` and `release-pr-checks.yml` on the branch. `build.yml`
   and `changelog-lint.yml` provide `main`'s required status checks, which
   every release PR needs.
3. **Checks.** `release-pr-checks.yml` fails the release PR if the version is
   not newer than PyPI's latest or is already tagged, if any sandbox-tools
   artifact pinned in `SHA256SUMS` is not on S3 with its digest, or if the PR
   head fails the [viewer bundle check](#viewer-bundle-check) or the build
   gates (`build-dist`). `publish-parity.yml`, which
   rebuilds PyPI's latest version and compares it with PyPI, runs on PRs that
   change the build or publish files, not on the release PR, whose only
   build-file change is `fallback_version`, which tagged builds don't read.
4. **Merge on Monday** by default; merge sooner for an urgent fix. To refresh
   the changelog date first, run the Release workflow from the Actions tab. The
   release PR changes `.release-please-manifest.json`, which
   `.github/CODEOWNERS` assigns to @jjallaire, @dragonstyle and @epatey; with
   code-owner review required on `main`, one of them must approve it.
5. **Release.** Merging tags `X.Y.Z` and creates the GitHub Release, whose
   notes are the version's changelog section. In the same `release.yml` run,
   `viewer` checks the viewer bundle, `build` then builds and gates the
   distributions, and `publish-pypi` (environment
   `pypi`) and `publish-npm` (environment `npm`, via `npm-publish.yml`) each
   wait for an environment reviewer's approval. Once `publish-pypi` succeeds,
   `announce` posts the release to Slack (see [Slack
   announcement](#slack-announcement)), and `docs` renders the docs site at
   the tag and deploys it to GitHub Pages (`inspect.aisi.org.uk`), using
   meridianlabs-ai/actions' `publish-docs.yml`. It deploys only when the tag
   is the latest GitHub Release, so a recovery run for an older release never
   rolls the site back.

## Slack announcement

The `announce` job in `release.yml` posts ":rocket: inspect-ai X.Y.Z
released" with the GitHub Release notes and a link to the release, using the
shared `meridianlabs-ai/actions/slack-release-announce` action. It runs only
after `publish-pypi` succeeds, so a rejected or failed PyPI publish is never
announced; it does not wait for npm. It reads the notes and URL with `gh
release view` for the tag the run resolved, because Release Please reports
the release only in the run that creates it, not in a re-run or recovery run.

The webhook is the `SLACK_WEBHOOK_URL` repository secret, a Slack incoming
webhook for the announcement channel; only `announce` reads it. While the
secret is unset, the job succeeds without posting anything.

Every run whose `publish-pypi` job succeeds announces, as in `inspect_flow`
and `inspect_swarm`, even when PyPI already had every file. So re-running
all jobs, or a recovery dispatch, after PyPI already has the release may post
a duplicate announcement. If only the announcement failed, re-run the failed
jobs: that re-runs only `announce`. The break-glass paths do not announce.

## Changelog

Release Please writes `CHANGELOG.md` and the GitHub Release notes from the
squash-merged PR titles since the last release, as in `inspect_scout`. Each
release adds a `## [X.Y.Z](compare link) (YYYY-MM-DD)` section below the
`# Changelog` title, with an entry per commit (linking its PR and commit)
grouped by type: `security` under Security, `feat` under Features, `fix` under
Bug Fixes, `perf` under Performance Improvements, `revert` under Reverts. Other types are hidden
(`changelog-sections` in `.release-please-config.json`). Sections before
0.3.279 were curated by hand and keep their format.

Release Please also reads the commit body. The repository's squash merge
default commit message must be "Pull request title and description"
(`squash_merge_commit_title=PR_TITLE`, `squash_merge_commit_message=PR_BODY`,
as in `inspect_scout`), so the commit title is the linted PR title and the
body is the PR description. With GitHub's default, a single-commit PR squashes
to its commit message instead. With the setting:

- a `BREAKING CHANGE:` paragraph is listed under "Breaking Changes"; it
  runs to the next blank line, so it needs a blank line after it;
- a line that starts with a Conventional Commits header (`fix: ...`) right
  after a blank line adds an entry of its own. The parser splits on a blank
  line followed by a header and does not track Markdown fences, so indenting
  the line prevents the entry and a fence does not when a blank line comes
  before the line inside it;
- `BEGIN_COMMIT_OVERRIDE` ... `END_COMMIT_OVERRIDE` in a merged PR's
  description replaces that commit's message, which is how an entry is
  reworded before the release. Release Please reads it when it next updates
  the release PR. It matches the bare word anywhere in the description and
  takes the text after it, so a description that only mentions it loses its
  entry.

PRs do not edit `CHANGELOG.md`: `changelog-lint.yml` (check
`no-changelog-edits`) runs on every PR and fails one that changes the file,
except the release PR (head branch `release-please--branches--main` in this
repository, or a dispatched run on that branch). Its check is required on
`main`. Edits made to the release
PR's `CHANGELOG.md` are lost the next time Release Please updates the PR.

Release Please's template titles breaking changes "### ⚠ BREAKING CHANGES",
and no config option changes it. After each Release Please run, `release.yml`
renames that heading to "### Breaking Changes" in the release PR's body and
in the newest section of `CHANGELOG.md` on its branch
(`release_workflow.py breaking-changes-heading`); Release Please takes the
GitHub Release notes from the merged PR's body. Once the body is edited,
Release Please no longer finds the PR unchanged, so while the release has a
breaking change every push to `main` rewrites the release PR and its checks
run again. The step continues on error so it never blocks a publish; the next
run renames what it missed.

## Why everything runs in `release.yml`

The workflow uses the built-in `GITHUB_TOKEN`. Pushes, tags and releases made
with it trigger no other workflows, so:

- the release PR's checks would never run; `release.yml` dispatches them
  (`workflow_dispatch` is exempt);
- the GitHub Release does not trigger `publish.yml` or `npm-publish.yml`;
  `release.yml` publishes itself, with the same composite actions
  (`.github/actions/build-dist`, `.github/actions/publish-dist`) and
  `npm-publish.yml` as a called workflow, so the two paths cannot drift.

`publish-dist` verifies the downloaded files and drops those PyPI already
has; the upload itself, `pypa/gh-action-pypi-publish`, is a step of each
publish job rather than of the composite. It runs its upload in a Docker
image named from `github.action_repository`, which is empty inside a nested
composite action (actions/runner#2473), so the name fell back to the calling
repository (`ghcr.io/UKGovernmentBEIS/...`, which Docker rejects as
uppercase); that is how the 0.3.279 publish failed.
`release.yml`'s publish job runs `publish-dist` from the run's own commit
(a second checkout into `.ci/`), not from the tag, so a recovery dispatch on
`main` publishes an older tag with the current publish steps. Its viewer and
build jobs run `check-viewer-dist` and `build-dist` from the tag, so the tag
is checked, built and verified with its own rules.

Both registries build in a job without `id-token`, so the dependencies and
build tools never run where they could publish. The PyPI `build` job builds
and uploads the sdist and wheel, and runs no npm code: the viewer build that
the [viewer bundle check](#viewer-bundle-check) needs runs in the `viewer`
job. `npm-publish.yml`'s `build` job installs the ts-mono
workspace, runs the viewer's checks and `prepublishOnly`, and uploads the
packed tarball. Each publish job only checks the downloaded files against the
release tag and uploads them (npm repacks the checked files first); neither
builds anything or installs the project's dependencies. The npm publish runs
no lifecycle scripts (`--ignore-scripts`).
The npm publish job extracts the tarball with npm's own tar module into a new
directory, checks what was extracted, and publishes that directory, so npm
packs and uploads only the checked files. The extraction refuses any entry
that npm's tar parser presents (after applying archive metadata such as long
names) that is not a regular file or a directory, including one it skips; any
entry not under `package/`, or that makes `package` anything but a directory;
and any archive npm's tar module cannot extract cleanly.

The check then accepts only what the viewer package uses, reading the
extracted files on disk rather than the archive's spelling. Every path
component must match `[A-Za-z0-9._@+-]+`, and the package's top level may hold
only `package.json`, `README.md` and `lib`. The character rule keeps out names
npm's repack may not write back unchanged. The top-level list keeps Git
metadata, lockfiles and `node_modules` out of the package root, where npm
reads them when it repacks. The manifest may use only the top-level keys of
the viewer's own manifest, and its `main`, `types` and `files` entries must be
plain relative paths (no globs, no `!`, no `..`), since npm reads those paths
when it repacks. New files with plain names under `lib` pass; a release that
adds a manifest key, a package-root name or a filename character outside these
rules needs the lists widened in a reviewed PR. The check also refuses a
missing manifest, a wrong name, and a version that is not exactly the release
tag (or, for a prerelease, `X.Y.Z-beta.N`) in canonical form, since npm
publishes the version as it normalizes it. The version must also fit npm's
limits: at most 256 characters, and `X.Y.Z` parts that are safe integers. The
manifest must be valid UTF-8 JSON with no numbers and no unpaired surrogates
at any depth, and the check writes `package.json` back from the object it
validated, so the `package.json` in the uploaded tarball is that manifest
whatever the artifact's bytes held (a repeated key, for example). npm also
sends registry metadata it derives from the package, such as the README. Refusing `publishConfig` and `tag` keeps the registry and the
dist-tag out of the package's hands. The check guards what the registry
receives (the files and the manifest), not how an installer's filesystem
resolves their names. The publish step passes
`--registry` itself, and `--tag beta` for a prerelease. A normal release takes
npm's default `latest` tag, so npm still refuses to give `latest` to a
prerelease version, or to a version below the highest stable, non-deprecated
release it can read from the registry. The uploaded tarball is npm's pack of
the checked directory, not the build job's tarball.

Trusted publishers: PyPI matches the workflow file that runs the publishing
job, so `release.yml` and `publish.yml` each need a PyPI publisher. npm matches
the calling workflow, so `release.yml` and `npm-publish.yml` each need an npm
publisher. The `pypi` and `npm` environments must allow deployments from
`main` (release.yml) and from version tags (break-glass). The `github-pages`
environment must allow `main`, and the Pages source must be "GitHub Actions".
`publish-docs.yml` refuses any tag that is not a published release's.

## Viewer bundle check

The wheel ships the committed viewer bundle (`src/inspect_ai/_view/dist`); no
release job rebuilds it. So before the sdist and wheel are built, a `viewer`
job builds the viewer from the ts-mono commit that the built tree pins and
fails unless the committed bundle is that build
(`.github/actions/check-viewer-dist`). A `dist` that differs, is missing, or
is not a directory in the commit (a symlink, for example) fails the job. Every
job that builds the distributions needs a `viewer` job: `build` in
`release.yml` and `publish.yml`, `checks` in `release-pr-checks.yml` on the
release PR head, and `parity` in `publish-parity.yml` on the tag it rebuilds.

The viewer build runs the viewer's npm dependencies, so it has a job, and a
runner, of its own: no npm code runs where the distributions are built. The
`viewer` job has read-only contents permission, no secrets and no cache, and
uploads nothing. The job that builds the distributions runs only if it
succeeded, checks out the same ref itself, and takes one value from it: the
`commit` output, which `check-viewer-dist` writes before it installs the
viewer's dependencies. The comparison names that commit, so a build that
leaves the checkout at another commit is still compared with the one the job
reports. `build-dist` fails unless its checkout is at that commit
(`viewer-dist.sh packaged <commit>`), so a tag that moved between the two
checkouts stops the build. In `publish-parity.yml` a `version` job resolves
the version for both jobs.

`release.yml` checks a tag out by name in both jobs, and builds with the
`build-dist` at the tag, which at a commit from before the check does not
compare commits. So its `viewer` job also records the commit it read the tag
at, in a step of the workflow, and `build`'s `Check release tag` step fails
unless its checkout is at that commit. `publish.yml` and
`release-pr-checks.yml` need no such step: their checkouts are of the run's
own commit, which `actions/checkout` pins, and their workflow and `build-dist`
come from that commit too.

The `viewer` job still relies on the viewer's locked dependencies for its own
verdict: code that runs in the build can write to that job's checkout, scripts
and runner. It cannot reach the checkout, scripts or files of the job that
builds the distributions.

The distributions package the bundle's files from the checkout, not from the
commit. So `build-dist` also fails unless the checkout's `dist` directory
holds exactly the committed files: an added file, even an ignored one such as
a source map, or changed content stops the build. That comparison reads the
files without line-ending conversion and fails if git attributes apply to the
bundle. The sandbox tools are downloaded and digest-gated directly before the
build, so they are packaged right after they are verified.

The comparison is the one `dist-validation` (`log_viewer.yml`) makes on pull
requests and pushes to `main`; both call `scripts/build-dist/viewer-dist.sh
check`. It hashes the build output, without source maps, as a git tree and
compares it with the `dist` tree in the commit. `dist-validation` builds in
the submodule. `check-viewer-dist` builds a copy of the pinned commit's files
outside the checkout (`viewer-dist.sh export`), so the build does not depend
on the submodule's working tree. It reads pnpm's version from that copy,
removes any build output the pinned commit holds, and fails if the build
selects no package. These jobs restore no cache and set
`cache-mode: none`, so the viewer's dependencies come from ts-mono's lockfile
and the npm registry, which a release therefore needs.

The release PR's checks show a mismatch before the merge. A tag whose bundle
does not match cannot be built by `release.yml` or `publish.yml`: merge a PR
that rebuilds `dist` and release the next version. A dispatched
`publish-parity.yml` run for an older version fails the same way if that tag's
bundle does not match its pin. `release.yml` and `publish.yml` check and build
with the `check-viewer-dist` and `build-dist` at the tag, so a recovery or
break-glass build of a tag older than the check runs that tag's build steps,
without the check: `release.yml`'s `viewer` job skips the check for a tag
that has no `check-viewer-dist` and says so in a notice. A tag that has the
check cannot be built without it, because its `build-dist` fails without the
checked commit.

## Sandbox tools S3 publishing

The `inspect-sandbox-tools` injectable binaries are published to S3 by
`.github/workflows/sandbox-tools-publish.yml`, not by a maintainer's machine.
That workflow is the only path that holds AWS credentials. It assumes an IAM
role through GitHub's OIDC provider, in its last step, behind the
`sandbox-tools-release` environment. The release flow is in
`src/inspect_sandbox_tools/design/RELEASING.md`; the AWS and GitHub setup is
recorded here, like the PyPI and npm trusted publishers above.

An admin does this setup once. Replace `<ACCOUNT_ID>` in the trust policy with
the id of the account that holds the bucket.

Create the `sandbox-tools-release` environment, with its required reviewers and
its `main`-only branch rule (admin bypass off), before you create the role, and
set `SANDBOX_TOOLS_AWS_ROLE_ARN` after. GitHub creates a missing environment,
unprotected, when a job names it, so while the role exists without the
protected environment, anyone with write access could run a branch workflow
that names it and assume the role with no approval.

### OIDC provider

Add the GitHub Actions OIDC provider to the account if it is not there:
`token.actions.githubusercontent.com`, audience `sts.amazonaws.com`.

### Role

`inspect-ai-sandbox-tools-release`, max session duration 1 hour. Its trust
policy allows `sts:AssumeRoleWithWebIdentity` only from this repo's
`sandbox-tools-release` environment (`StringEquals` on `sub`, not
`StringLike`, so no wildcard):

```json
{
  "Version": "2012-10-17",
  "Statement": [
    {
      "Effect": "Allow",
      "Principal": {
        "Federated": "arn:aws:iam::<ACCOUNT_ID>:oidc-provider/token.actions.githubusercontent.com"
      },
      "Action": "sts:AssumeRoleWithWebIdentity",
      "Condition": {
        "StringEquals": {
          "token.actions.githubusercontent.com:aud": "sts.amazonaws.com",
          "token.actions.githubusercontent.com:sub": "repo:UKGovernmentBEIS/inspect_ai:environment:sandbox-tools-release"
        }
      }
    }
  ]
}
```

### Permission policy

The role may only put objects, and only when the put carries an
`If-None-Match` header. The `Null` condition requires that header, so the role
cannot overwrite an object. No Get, List, Delete, or `s3:PutObjectAcl`: the
upload sets no object ACL.

```json
{
  "Version": "2012-10-17",
  "Statement": [
    {
      "Effect": "Allow",
      "Action": "s3:PutObject",
      "Resource": "arn:aws:s3:::inspect-sandbox-tools/*",
      "Condition": {
        "Null": {
          "s3:if-none-match": "false"
        }
      }
    }
  ]
}
```

IAM accepts an unknown condition key when you save a policy. So each publish
run proves the condition before it uploads: `upload_to_s3.py
--check-no-overwrite` puts the private probe object
`inspect-sandbox-tools-no-overwrite-probe` three times. The first put seeds it.
A put without `If-None-Match` must get 403, and a put with it must get 412. Any
other result fails the run before a release object is put.

### Bucket policy

Public read comes from the bucket policy, not from object ACLs. Its statement
`PublicReadSandboxToolsReleases` allows anonymous `s3:GetObject` on release
objects only, so the no-overwrite probe stays private:

```json
{
  "Sid": "PublicReadSandboxToolsReleases",
  "Effect": "Allow",
  "Principal": "*",
  "Action": "s3:GetObject",
  "Resource": "arn:aws:s3:::inspect-sandbox-tools/inspect-sandbox-tools-*-v*"
}
```

### GitHub environment

`sandbox-tools-release`, with required reviewers jjallaire, dragonstyle,
epatey and ransomr (any one approves alone), "Prevent self-review" off, "Allow
administrators to bypass configured protection rules" off, and the deployment
branch rule limited to `main`. Set the environment variable
`SANDBOX_TOOLS_AWS_ROLE_ARN` to the role's ARN; the workflow reads it as
`vars.SANDBOX_TOOLS_AWS_ROLE_ARN`. Only the workflow's `publish` job uses the
environment. It waits for one of those reviewers to approve it, and it starts
only after the `check` job, which has no environment and no AWS access, has
verified the build. The person who starts a run may approve it. Before
approving, the reviewer reads the `check` job's summary, which shows the built
commit, the open PRs containing it with their heads, and the verified digests,
and checks that the built commit is the approved release PR's head (the
summary omits PRs from forks; compare with the head on the PR page). See
`src/inspect_sandbox_tools/design/RELEASING.md`.

## Minor or major release

`"versioning": "always-bump-patch"` makes every release a patch, including
releases with breaking changes, so a minor or major release must be set
explicitly. Merge a PR that adds `"release-as": "X.Y.0"` to the `"."` package
in `.release-please-config.json`; the release PR then proposes that version.
`release-as` sets the version but does not create a release: if nothing that
makes a release (step 1) has merged since the last release, there is no release
PR until something does. After it is released, merge a PR that removes
`release-as`; otherwise every later release PR proposes the same version again.
(Temporarily switching `versioning` back to `default` makes a minor release
only if a breaking change has merged since the last release.)

## Retries and recovery

Re-running the Release workflow is safe at any point.

- **Release PR checks missing** (a dispatch failed): re-run the failed Release
  job, or run the Release workflow on `main` with no `tag`. It dispatches each
  check workflow that has no run yet on the release PR's head commit. Closing
  and reopening the release PR also runs them, as the person who reopened it.
- **Release created, then a later job failed or was cancelled** (build,
  either publish, or docs). In order of preference:
  1. *Re-run failed jobs.* This keeps the original run's tag, and when only a
     publish job failed, it publishes from the build job's original artifact.
     The npm publish job extracts and checks that artifact again and, if the
     version is not yet on npm, has npm repack and upload the checked
     directory.
  2. *Re-run all jobs*, or re-run a run that failed inside Release Please
     after it created the release. This is supported only when the release
     was created on that run's own commit, which is the normal case: the run
     triggered by merging the release PR. Release Please reports a release
     only once, so the run resumes the release whose tag is on its own commit,
     provided it is a published, non-pre-release GitHub Release and the
     manifest at the tag names it. If a GitHub lookup fails (network, rate
     limit, auth, server error), the job fails rather than finishing green
     without publishing; re-run it.
  3. *Recovery dispatch:* Actions → Release → Run workflow on `main` with `tag`
     set to the release. This skips Release Please and the release PR
     entirely and finishes only that release. The same checks apply, plus the
     tag must be on `main`; a failed check or lookup fails the run. Use this
     whenever the release is not on the re-run's commit.
- **A run that finds no release to finish fails closed.** When nothing is
  resolved, the job's last step checks the latest Release Please release on
  `main`: PyPI must have its wheel and sdist, and npm its version. If either
  is missing and no other Release run is active (one may be waiting for
  publish approval), the job fails with `Release X.Y.Z exists but is not fully
  published (missing ...); re-run the Release workflow with tag=X.Y.Z`. It
  never resumes or picks a release itself. A lookup failure fails the job too.
  Other active runs are found by status on the server, so a run waiting for
  approval counts however many runs came after it. Only the latest release is checked: an older
  release left incomplete behind a newer one has to be found and dispatched
  by hand.
- **A resumed release** rebuilds from the tag (except when only a publish job
  is re-run) and publishes behind the same environment approvals. Its GitHub
  Release notes are the ones Release Please wrote when it created the
  release. It is announced in Slack again once its PyPI job succeeds, even
  if PyPI already had the release (see [Slack
  announcement](#slack-announcement)); to retry only a failed announcement,
  re-run the failed jobs.
- **Files PyPI already has** are skipped when they match: the same SHA256, or,
  for a rebuild (archive metadata such as timestamps differs between builds),
  the same members with the same contents under the parity rules
  (`compare_archives`, which ignores only the sdist's recorded checkout
  branch and the wheel's build tool: the `Generator` line in WHEEL and
  WHEEL's hash and size in RECORD). A same-named file with different contents fails the job, since
  PyPI never replaces a file. npm skips a version it already has.
- **A queued Release run can be replaced by a newer push**, so the run that
  creates a release may be on a later commit than the release PR merge. If
  that run fails after creating the release, *Re-run all jobs* cannot find
  it; the re-run fails with the message above, and the `tag` dispatch is the
  recovery. *Re-run failed jobs* still works, because it keeps the tag.

## Break-glass

- **Publish a GitHub Release by hand** (`gh release create X.Y.Z --verify-tag`)
  on a version tag: `publish.yml` and `npm-publish.yml` run on the release
  event.
- **Dispatch `publish.yml`** on the tag, typing the tag to confirm; this may
  publish a tag that is not on `main`. It runs the workflow and actions as
  they are at the tag, so it cannot publish a tag whose publish steps are
  broken (such as 0.3.279); use the recovery dispatch of `release.yml`. Dispatch `npm-publish.yml` on the tag
  with dry-run unchecked. A dry run applies npm's publish checks to the build
  tarball only; the extraction, manifest checks and repack run in the publish
  job, which a dry run skips.

None of these deploy the docs; the next release's deploy includes their
changes.

After any release made outside the release PR, open a PR that sets
`.release-please-manifest.json` and `fallback_version` in `pyproject.toml` to
the released version (`tests/test_dependency_cooldown.py` checks that they
match); otherwise the next
release PR proposes the same version and its checks fail. `CHANGELOG.md` gets
no section for that version: its notes are only in the GitHub Release, and
the next release's section lists the commits since its tag.

## Bootstrap

0.3.278 was released by hand through `publish.yml`, with a GitHub Release on
its tag; earlier versions have tags but no GitHub Releases. Release Please
finds the 0.3.278 release and reads commits from there, so the manifest must
equal 0.3.278 when this flow is enabled. A release PR opens on the first push
to `main` with a `fix`, `feat`, `perf` or `revert` commit after 0.3.278.
Commits without a Conventional Commits type do not open one and are left out
of the changelog.
