<!-- Title: a Conventional Commits type and the user-facing outcome, e.g.
"fix: eval hang when resuming with S3 logs" or "feat(anthropic): ...". The
title is the changelog line; don't edit CHANGELOG.md. For a breaking change,
use "feat!:" and add a paragraph starting "BREAKING CHANGE:" to this
description. See CONTRIBUTING.md. -->

### Problem or current behavior
<!-- What does a user encounter or need? Link the relevant issue or give a reproduction when applicable. -->

### Result or new behavior
<!-- Lead with what users can now do or observe. Add implementation detail where it helps review. -->

### Compatibility and migration
<!-- Start with who must change what, or "No migration required." Then list
material changes to existing behavior, APIs, configuration, integrations, or
persisted data by affected user or integration. Include behavior changes even
without signature changes. Keep user-relevant limitations here; summarize
unchanged behavior briefly. Put implementation details, test names, and
unrelated project sequencing elsewhere. -->

### Validation
<!-- State that you ran the tests that cover your change, including any opt-in
suites (slow, API-key, Docker) that cover it, name them, and give their
results. Lead with evidence CI cannot provide: a before/after reproduction,
another SDK or platform, or live tests. Give commands and results for
non-gated local runs. Omit routine green CI, which is visible on the PR; report
failures and discrepancies. If you fill in "Slow tests," use one bullet per run
with command, environment, and counts; give only the conclusion here. Do not
repeat job lists or test-case inventories. -->

### Slow tests
<!-- Required for changes to model providers, sandbox or tool code, agents, or async plumbing. See "Gated tests" in AGENTS.md. Give one bullet per run with the test class or provider, version when relevant, command, and passed, failed, and skipped counts. Delete this section for other changes. -->

### Agent review
<!-- If an agent worked on this PR, give the authoring tool, reviewer model/tool,
fresh-context pass count, and findings fixed or dismissed with brief reasons.
For multiple passes, a short bullet per round works well: focus, findings,
disposition. Link detailed notes instead of repeating test results. If no
review ran, say so. Human-only PRs may omit this section. -->
