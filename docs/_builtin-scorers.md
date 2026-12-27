Inspect includes both text matching scorers as well as model graded scorers. Below is a summary of these scorers. See the [`inspect_ai.scorer`](reference/inspect_ai.scorer.qmd) reference for complete function signatures and options.

::: {.builtin-scorers}

`includes()`
:   Check whether the `target` appears anywhere in the model output (a substring match). Case sensitive or insensitive (defaults to insensitive).

`match()`
:   Check whether the `target` appears at a known position: `begin`, `end` (the default), or `any`. With `location="exact"` the whole output must equal the target. Ignores case and white-space by default. Pass `numeric=True` to compare numbers rather than text; currency symbols (`$`, `€`, `£`), thousands separators (`,`), and formatting markers (`*`, `_`) are stripped first.

`pattern()`
:   Extract an answer using a regular expression and compare it with the target. Uses the captured values when capture groups are present, or the full match otherwise. For example, `pattern(r"\d+")` extracts `42` from `The answer is 42`. With multiple groups, set `match_all=True` to require every captured value to match the target (the default matches any one group). Returns `INCORRECT` (with `reason="invalid_response_format"`) when the pattern does not match, or `reason="no_response"` when the completion was empty.

`answer()`
:   For prompts that instruct the model to end with `ANSWER: X`. Extracts the letter, word, or remainder of the line that follows.

`model_graded_qa()`
:   Have another model assess whether the output is a correct answer, based on grading guidance in `target`. Use it for open-ended answers. The built-in template can be customised; see [Model Grading](model-graded.qmd).

`model_graded_fact()`
:   Like `model_graded_qa()` but narrower: have another model assess whether the output contains the fact set out in `target`. Use it when the output is too complex to assess with `match()` or `pattern()`. See [Model Grading](model-graded.qmd).

`exact()`
:   Normalize the answer and target(s) and require the whole output to match one or more targets exactly, returning `CORRECT` on a match. Reports `mean` and `stderr` metrics.

`f1()`
:   Compute the F1 score (the harmonic mean of precision and recall) over token overlap, for short free-text answers such as extractive QA. Accepts an `answer_fn` to extract the answer from the completion and a `stop_words` list to exclude from tokenization. Reports `mean` and `stderr` metrics.

`choice()`
:   Score multiple-choice questions produced by the `multiple_choice()` solver. Unshuffles any choices the solver shuffled before scoring, and supports multiple correct answers via a comma-separated `target` (e.g. `"A,B"`). Raises a scoring error if the sample has no choices.

`math()`
:   Compare answers for mathematical equivalence rather than as text. Extracts answers (supporting both `\boxed{}` LaTeX notation and plain text), normalizes expressions, and uses a non-evaluating mathematical grammar with bounded SymPy comparison across LaTeX, fractions, roots, percentages, sets, matrices, and algebra. Mathematical answers are treated as data: parsing and comparison run in a time-bounded worker thread and never evaluate answer text as Python. Output with no readable answer at all, or an answer that trips a parsing limit, is `INCORRECT` with `reason="invalid_response_format"`; prose that simply fails to match is `INCORRECT` with no reason; an answer that exceeds the scoring time limit is `INCORRECT` with `reason="timeout"`. A sample with no usable reference answer raises a scoring error. Requires the optional math dependencies (install with `pip install inspect-ai[math]`). Its prose fallback is intentionally lenient — see [Prose fallback in math()](#prose-fallback-in-math) below.

`perplexity()`
:   Compute per-token negative log-likelihood (NLL) from prompt log probabilities, for full-text perplexity benchmarks (WikiText, C4). Requires `prompt_logprobs` in `GenerateConfig`. See [Perplexity](perplexity.qmd).

`target_perplexity()`
:   Compute NLL of target-completion tokens only, given a prompt context, for benchmarks like ARC-C, MMLU, and HumanEval where only trailing target tokens are scored. See [Perplexity](perplexity.qmd).

:::

### Prose fallback in math() {#prose-fallback-in-math}

When the primary extracted answer from `math()` is prose that does not match the target, `math()` tries other expression-valued candidates from the completion, including the last non-empty line and the last number anywhere in the output. This makes answers like `42 because geometry proves it` score correctly, but it also means a target number mentioned later in prose can be scored `CORRECT` even when the stated answer is different — or is given in words, such as `\boxed{no solution exists}`.

For example, with target `42`, the completion `Answer: 41 (the other candidate, 42, fails the check).` scores `CORRECT` and records `Score.answer` as `42`, not `41`.

For strict evals, recommend boxing the final answer as a number or parseable expression in `\boxed{...}`. A bare final line alone can be ambiguous: for example, with target `42`, `I tried $42$ first.` followed by `41` alone on the last line scores `CORRECT` and records `42`, while ending with `\boxed{41}` scores `INCORRECT` and records `41`. Earlier inline math can therefore take precedence over a bare final line. An answer in words, such as `\boxed{no solution exists}`, can still fall back to a number mentioned elsewhere.

## When the output doesn't match

`includes()`, `match()`, and `exact()` return `INCORRECT` for a non-matching response. `pattern()` and `answer()` return `INCORRECT` when the extracted answer is wrong or the required pattern is absent. An absent pattern also sets `reason="invalid_response_format"`. An empty or whitespace-only completion sets `reason="no_response"` on all six, since there was no output to violate a format.

These incorrect scores contribute `0.0` to the default metrics. See [Scoring Policy](scoring-policy.qmd) for how scores, unscored results, and errors affect metrics and coverage.

## Metrics

Each scorer provides one or more built-in metrics. Most report `accuracy` and `stderr`; `exact()` and `f1()` report `mean` and `stderr`; and the perplexity scorers report `perplexity_per_token` and `perplexity_per_seq`. You can override these by passing your own `metrics` to the `Task`:

``` python
Task(
    dataset=dataset,
    solver=generate(),
    scorer=match(),
    metrics=[custom_metric()],
)
```

See [Scoring Metrics](metrics.qmd) for the built-in metrics, metric grouping, clustered standard errors, and writing your own.
