import pytest
from test_helpers.utils import skip_if_no_anthropic

from inspect_ai import Task, eval
from inspect_ai._util.content import ContentReasoning
from inspect_ai.dataset import Sample
from inspect_ai.model import get_model
from inspect_ai.model._generate_config import GenerateConfig
from inspect_ai.tool._tool import tool

from .test_reasoning_content import check_reasoning_content


@pytest.mark.anyio
@skip_if_no_anthropic
async def test_reasoning_claude():
    await check_reasoning_content("anthropic/claude-sonnet-4-6")


@pytest.mark.anyio
@skip_if_no_anthropic
async def test_reasoning_claude_opus_4_7():
    # Opus 4.7 defaults thinking.display to 'omitted'; Inspect sends
    # 'summarized', so summarized reasoning content must still come back.
    # Claude 4.7+ rejects an explicit reasoning_tokens budget, so drive
    # thinking via reasoning_effort only.
    await check_reasoning_content("anthropic/claude-opus-4-7", reasoning_tokens=None)


@pytest.mark.anyio
@skip_if_no_anthropic
async def test_reasoning_claude_sonnet_5():
    # Coverage gap this fills: every other reasoning test in this module drives
    # thinking via an explicit reasoning_tokens budget (check_reasoning_content's
    # default of 1024). Claude 4.7+ removed budgeted thinking, so those tests must
    # target pre-4.7 models and provide no effort-driven reasoning coverage for a
    # current Sonnet-tier model. This test exercises that path directly on Sonnet 5.
    #
    # Sonnet 5 (Claude 4.7+) rejects an explicit reasoning_tokens budget, so drive
    # thinking via reasoning_effort only. It defaults thinking.display to 'omitted'
    # while Inspect requests 'summarized', so a non-empty summarized reasoning block
    # must come back — and reasoning must not leak into the visible response text.
    model = get_model("anthropic/claude-sonnet-5")
    output = await model.generate(
        "Solve 3*x^3-5*x=1",
        config=GenerateConfig(reasoning_effort="low", max_tokens=8192),
    )
    assert "<think>" not in output.completion
    content = output.choices[0].message.content
    assert isinstance(content, list)
    assert isinstance(content[0], ContentReasoning)
    assert content[0].reasoning.strip()


@pytest.mark.anyio
@skip_if_no_anthropic
async def test_reasoning_claude_opus_5():
    # Opus 5 (like Sonnet 5) rejects an explicit reasoning_tokens budget, so
    # drive thinking via reasoning_effort only. It defaults thinking.display to
    # 'omitted' while Inspect requests 'summarized', so a non-empty summarized
    # reasoning block must come back — and reasoning must not leak into the
    # visible response text.
    model = get_model("anthropic/claude-opus-5")
    output = await model.generate(
        "Solve 3*x^3-5*x=1",
        config=GenerateConfig(reasoning_effort="low", max_tokens=8192),
    )
    assert "<think>" not in output.completion
    content = output.choices[0].message.content
    assert isinstance(content, list)
    assert isinstance(content[0], ContentReasoning)
    assert content[0].reasoning.strip()


@pytest.mark.anyio
@skip_if_no_anthropic
async def test_reasoning_claude_opus_5_5():
    # same shape as the Opus 5 test above: reasoning_effort only (no
    # budget), summarized reasoning must come back and not leak into text
    model = get_model("anthropic/claude-opus-5-5")
    output = await model.generate(
        "Solve 3*x^3-5*x=1",
        config=GenerateConfig(reasoning_effort="high", max_tokens=8192),
    )
    assert "<think>" not in output.completion
    content = output.choices[0].message.content
    assert isinstance(content, list)
    assert isinstance(content[0], ContentReasoning)
    assert content[0].reasoning.strip()


@pytest.mark.anyio
@skip_if_no_anthropic
async def test_reasoning_claude_sonnet_5_5():
    # same shape as the Opus 5.5 test above
    model = get_model("anthropic/claude-sonnet-5-5")
    output = await model.generate(
        "Solve 3*x^3-5*x=1",
        config=GenerateConfig(reasoning_effort="high", max_tokens=8192),
    )
    assert "<think>" not in output.completion
    content = output.choices[0].message.content
    assert isinstance(content, list)
    assert isinstance(content[0], ContentReasoning)
    assert content[0].reasoning.strip()


@pytest.mark.anyio
@skip_if_no_anthropic
async def test_reasoning_claude_haiku_5_5():
    # same shape as the Opus 5.5 test above
    model = get_model("anthropic/claude-haiku-5-5")
    output = await model.generate(
        "Solve 3*x^3-5*x=1",
        config=GenerateConfig(reasoning_effort="high", max_tokens=8192),
    )
    assert "<think>" not in output.completion
    content = output.choices[0].message.content
    assert isinstance(content, list)
    assert isinstance(content[0], ContentReasoning)
    assert content[0].reasoning.strip()


@pytest.mark.anyio
@skip_if_no_anthropic
@pytest.mark.parametrize("model_name", ["claude-opus-5-6", "claude-sonnet-5-6"])
async def test_reasoning_claude_5_6(model_name: str):
    # same shape as the Opus 5.5 test above
    model = get_model(f"anthropic/{model_name}")
    output = await model.generate(
        "Solve 3*x^3-5*x=1",
        config=GenerateConfig(reasoning_effort="high", max_tokens=8192),
    )
    assert "<think>" not in output.completion
    content = output.choices[0].message.content
    assert isinstance(content, list)
    assert isinstance(content[0], ContentReasoning)
    assert content[0].reasoning.strip()


@pytest.mark.anyio
@skip_if_no_anthropic
@pytest.mark.parametrize("model_name", ["claude-opus-5-6", "claude-sonnet-5-6"])
async def test_reasoning_claude_5_6_none_keeps_thinking_on(model_name: str):
    # both reject every setting that turns thinking off, so `none` must not
    # send one (Sonnet 5.5's `between_tools` returns a 400 on Sonnet 5.6)
    model = get_model(f"anthropic/{model_name}")
    output = await model.generate(
        "Reply with the word ok.",
        config=GenerateConfig(reasoning_effort="none", max_tokens=4096),
    )
    assert output.completion


@pytest.mark.anyio
@skip_if_no_anthropic
async def test_reasoning_claude_fable_5_1():
    # Fable 5.1 (like Fable 5) always thinks and rejects an explicit
    # reasoning_tokens budget, so drive thinking via reasoning_effort only. It
    # defaults thinking.display to 'omitted' while Inspect requests
    # 'summarized', so a non-empty summarized reasoning block must come back —
    # and reasoning must not leak into the visible response text. Use "high"
    # effort: at "low", 5.1 often answers a problem this size directly without
    # emitting a thinking block (verified live 2026-09-01).
    model = get_model("anthropic/claude-fable-5-1")
    output = await model.generate(
        "Solve 3*x^3-5*x=1",
        config=GenerateConfig(reasoning_effort="high", max_tokens=8192),
    )
    assert "<think>" not in output.completion
    content = output.choices[0].message.content
    assert isinstance(content, list)
    assert isinstance(content[0], ContentReasoning)
    assert content[0].reasoning.strip()


@pytest.mark.anyio
@skip_if_no_anthropic
async def test_reasoning_claude_fable_5_2():
    # Fable 5.2 always thinks and default thinking.display to 'omitted'
    # while Inspect requests 'summarized', so a non-empty summarized reasoning
    # block must come back, without leaking into the visible response text.
    model = get_model("anthropic/claude-fable-5-2")
    output = await model.generate(
        "Solve 3*x^3-5*x=1",
        config=GenerateConfig(reasoning_effort="high", max_tokens=8192),
    )
    assert "<think>" not in output.completion
    content = output.choices[0].message.content
    assert isinstance(content, list)
    assert isinstance(content[0], ContentReasoning)
    assert content[0].reasoning.strip()


@pytest.mark.anyio
@skip_if_no_anthropic
async def test_reasoning_claude_ignore_unsupported():
    @tool
    def addition():
        async def execute(x: int, y: int):
            """
            Add two numbers.

            Args:
                x (int): First number to add.
                y (int): Second number to add.

            Returns:
                The sum of the two numbers.
            """
            return x + y

        return execute

    # no forced tool choice: under adaptive thinking a forced turn has no reasoning
    await check_reasoning_content(
        "anthropic/claude-sonnet-4-6",
        config=GenerateConfig(temperature=0.9, top_p=3, top_k=3),
        tools=[addition()],
    )


@pytest.mark.anyio
@skip_if_no_anthropic
async def test_reasoning_claude_force_history():
    await check_reasoning_content(
        "anthropic/claude-sonnet-4-6",
        config=GenerateConfig(reasoning_history="none"),
    )


def check_max_tokens(max_tokens: int | None, reasoning_tokens: int, check_tokens: int):
    task = Task(dataset=[Sample(input="Please say 'hello, world'")])
    log = eval(
        task,
        log_format="json",
        model="anthropic/claude-sonnet-4-6",
        max_tokens=max_tokens,
        reasoning_tokens=reasoning_tokens,
    )[0]
    log_json = log.model_dump_json(indent=2)
    assert f'"max_tokens": {check_tokens}' in log_json
    assert log.status == "success"


DEFAULT_MAX_TOKENS = 32000


@skip_if_no_anthropic
def test_reasoning_claude_max_tokens():
    check_max_tokens(None, 1024, DEFAULT_MAX_TOKENS + 1024)
    check_max_tokens(5000, 2000, 5000)
    check_max_tokens(None, 8096, DEFAULT_MAX_TOKENS + 8096)


@skip_if_no_anthropic
def test_reasoning_claude_streaming():
    reasoning_tokens = 16 * 1024
    check_max_tokens(None, reasoning_tokens, DEFAULT_MAX_TOKENS + reasoning_tokens)


@skip_if_no_anthropic
def test_reasoning_claude_redacted():
    task = Task(
        dataset=[
            Sample(
                input="ANTHROPIC_MAGIC_STRING_TRIGGER_REDACTED_THINKING_46C9A13E193C177646C7398A98432ECCCE4C1253D5E2D82641AC0E52CC2876CB"
            )
        ]
    )
    log = eval(
        task,
        model="anthropic/claude-sonnet-4-6",
        reasoning_tokens=1024,
    )[0]

    assert log.samples
    output = log.samples[0].output
    content = output.choices[0].message.content
    assert isinstance(content, list)
    assert isinstance(content[0], ContentReasoning)
    assert content[0].redacted


@skip_if_no_anthropic
def test_reasoning_claude_token_count():
    task = Task(dataset=[Sample(input="Please say 'hello, world'")])
    log = eval(
        task,
        model="anthropic/claude-sonnet-4-6",
        reasoning_tokens=1024,
    )[0]

    assert log.samples
    output = log.samples[0].output
    assert output.usage.reasoning_tokens > 0
