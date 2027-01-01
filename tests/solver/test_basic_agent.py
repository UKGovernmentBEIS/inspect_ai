import pytest

from inspect_ai import Task, eval, eval_async
from inspect_ai.agent import handoff, react
from inspect_ai.dataset import Sample
from inspect_ai.event import ModelEvent, ScoreEvent
from inspect_ai.log import EvalLog
from inspect_ai.model import (
    ChatMessageAssistant,
    ChatMessageTool,
    ChatMessageUser,
    ModelOutput,
    get_model,
)
from inspect_ai.model._model_output import ModelUsage
from inspect_ai.scorer import (
    CORRECT,
    INCORRECT,
    Score,
    Scorer,
    Target,
    accuracy,
    includes,
    match,
    scorer,
)
from inspect_ai.solver import Solver, TaskState, basic_agent, solver, system_message
from inspect_ai.solver._solver import Generate
from inspect_ai.tool import Tool, ToolCall, tool
from inspect_ai.util import time_limit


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


AGENT_SYSTEM_MESSAGE = """
You are a helpful assistant attempting to submit the correct answer. When you have completed the task and have a result, call the agent_submit() function to communicate it.
"""


AGENT_INCORRECT_MESSAGE = "Your submission was incorrect."

AGENT_CONTINUE_MESSAGE = "Please proceed."

AGENT_SUBMIT_TOOL_NAME = "agent_submit"
AGENT_SUBMIT_TOOL_DESCRIPTION = "Submit an answer."


@pytest.mark.parametrize(
    ("message_limit", "parallel", "answer", "attempts", "expected_limit"),
    [
        pytest.param(5, False, "42", 1, "message", id="single-submit"),
        pytest.param(6, True, "42", 1, "message", id="parallel-submit"),
        pytest.param(5, False, "41", 2, "message", id="incorrect-with-attempts"),
        pytest.param(6, False, "42", 1, None, id="within-limit"),
        pytest.param(5, False, None, 1, "message", id="no-submit"),
    ],
)
async def test_basic_agent_submit_at_message_limit(
    message_limit: int,
    parallel: bool,
    answer: str | None,
    attempts: int,
    expected_limit: str | None,
) -> None:
    model_name = "mockllm/model"
    arguments = {"x": 6, "y": 36}
    first = ModelOutput.for_tool_call(model_name, "addition", arguments, content="")
    last = (
        ModelOutput.for_tool_call(model_name, "addition", arguments, content="working")
        if answer is None
        else ModelOutput.for_tool_call(
            model_name, "submit", {"answer": answer}, content=""
        )
    )
    if parallel:
        assert last.message.tool_calls is not None
        last.message.tool_calls.insert(
            0, ToolCall(id="extra", function="addition", arguments=arguments)
        )
    task = Task(
        dataset=[Sample(input="What is 6 + 36?", target="42")],
        solver=basic_agent(tools=[addition()], max_attempts=attempts),
        scorer=match(),
        message_limit=message_limit,
    )
    model = get_model(model_name, custom_outputs=[first, last])
    log = (await eval_async(task, model=model))[0]
    assert log.status == "success"
    assert log.samples
    sample = log.samples[0]
    assert (sample.limit.type if sample.limit else None) == expected_limit
    assert sample.output.completion == (answer if answer is not None else "working")
    assert sample.scores
    assert sample.scores["match"].value == (CORRECT if answer == "42" else INCORRECT)
    assert sum(isinstance(event, ScoreEvent) for event in sample.events) == 1


def run_basic_agent(
    tools: list[Tool] | Solver, message_limit: int | None = 30
) -> EvalLog:
    task = Task(
        dataset=[Sample(input="What is 1 + 1?", target=["2", "2.0", "Two"])],
        solver=basic_agent(
            init=system_message(AGENT_SYSTEM_MESSAGE),
            tools=tools,
            submit_name=AGENT_SUBMIT_TOOL_NAME,
            submit_description=AGENT_SUBMIT_TOOL_DESCRIPTION,
        ),
        scorer=includes(),
        message_limit=message_limit,
    )

    model = get_model(
        "mockllm/model",
        custom_outputs=[
            ModelOutput.for_tool_call(
                model="mockllm/model",
                tool_name=AGENT_SUBMIT_TOOL_NAME,
                tool_arguments={"answer": "2"},
            )
        ],
    )

    return eval(task, model=model)[0]


def mockllm_model(answers: list[str]):
    return get_model(
        "mockllm/model",
        custom_outputs=[
            ModelOutput.for_tool_call(
                model="mockllm/model",
                tool_name="submit",
                tool_arguments={"answer": answer},
            )
            for answer in answers
        ],
    )


def test_basic_agent_solver():
    @solver
    def addition_tool() -> Solver:
        async def solve(state, generate):
            state.tools = [addition()]
            return state

        return solve

    log = run_basic_agent(addition_tool())
    assert log.status == "success"
    assert log.results.scores[0].metrics["accuracy"].value == 1


def test_basic_agent_custom_text():
    log = run_basic_agent([addition()])
    assert log.status == "success"
    assert log.samples[0].messages[0].content == AGENT_SYSTEM_MESSAGE
    tool_event = next(
        (event for event in log.samples[0].transcript.events if event.event == "tool")
    )
    assert tool_event
    assert tool_event.function == AGENT_SUBMIT_TOOL_NAME
    model_event = next(
        (event for event in log.samples[0].transcript.events if event.event == "model")
    )
    assert model_event
    assert model_event.tools[1].name == AGENT_SUBMIT_TOOL_NAME
    assert model_event.tools[1].description == AGENT_SUBMIT_TOOL_DESCRIPTION


async def test_basic_agent_handoff_shares_user_message() -> None:
    numbers = "The numbers are 3 and 4."
    question = "What is double their sum?"
    doubler = react(name="doubler", description="Double a number.")
    task = Task(
        dataset=[
            Sample(
                input=[
                    ChatMessageUser(content=numbers),
                    ChatMessageUser(content=question),
                ],
                target="14",
            )
        ],
        # Bound the child's wait for user input without timing eval startup.
        solver=basic_agent(
            tools=[addition(), handoff(doubler, limits=[time_limit(10)])]
        ),
        scorer=match(),
    )
    model_name = "mockllm/model"
    add = ModelOutput.for_tool_call(model_name, "addition", {"x": 3, "y": 4})
    model = get_model(
        model_name,
        custom_outputs=[
            add,
            ModelOutput.for_tool_call(model_name, "transfer_to_doubler", {}),
            ModelOutput.for_tool_call(model_name, "submit", {"answer": "14"}),
            ModelOutput.for_tool_call(model_name, "submit", {"answer": "14"}),
        ],
    )

    log = (await eval_async(task, model=model))[0]
    assert log.status == "success"
    assert log.samples
    sample = log.samples[0]
    turns = [event for event in sample.events if isinstance(event, ModelEvent)]
    assert len(turns) == 4
    # the helper sees the user's messages, then the earlier tool call and result
    received = [m for m in turns[2].input if m.role != "system"]
    assert [(m.role, m.text) for m in received[:4]] == [
        ("user", numbers),
        ("user", question),
        ("assistant", add.message.text),
        ("tool", "7"),
    ]
    assert isinstance(received[2], ChatMessageAssistant)
    assert received[2].tool_calls == add.message.tool_calls
    assert sample.output.completion == "14"
    assert sample.scores and sample.scores["match"].value == CORRECT


def test_basic_agent_empty_string_submit():
    # an empty-string submission must be treated as a submission (and end the
    # loop) rather than being ignored as falsy and looping to message_limit
    task = Task(
        dataset=[Sample(input="What is ''.strip()?", target="")],
        solver=basic_agent(tools=[addition()], message_limit=20),
        scorer=includes(),
    )
    log = eval(task, mockllm_model([""]))[0]
    assert log.status == "success"
    assert log.samples
    model_events = sum(
        1 for event in log.samples[0].transcript.events if event.event == "model"
    )
    assert model_events == 1


def test_basic_agent_retries():
    def addition_task(max_attempts):
        return Task(
            dataset=[Sample(input="What is 1 + 1?", target=["2", "2.0", "Two"])],
            solver=basic_agent(
                tools=[addition()], max_attempts=max_attempts, message_limit=30
            ),
            scorer=includes(),
        )

    # incorrect answer with no retries
    log = eval(addition_task(1), mockllm_model(["5"]))[0]
    assert log.results.scores[0].metrics["accuracy"].value == 0

    # correct answer on the third try
    log = eval(addition_task(3), mockllm_model(["5", "4", "2"]))[0]
    assert log.results.scores[0].metrics["accuracy"].value == 1
    model_events = sum(
        1 for event in log.samples[0].transcript.events if event.event == "model"
    )
    assert model_events == 3


@scorer(metrics=[accuracy()])
def abstain() -> Scorer:
    async def score(state: TaskState, target: Target) -> Score | None:
        return None

    return score


@pytest.mark.parametrize("abstain_only", [True, False])
def test_basic_agent_attempts_when_first_scorer_abstains(abstain_only: bool) -> None:
    task = Task(
        dataset=[Sample(input="What is 1 + 1?", target=["2", "2.0", "Two"])],
        solver=basic_agent(tools=[addition()], max_attempts=3, message_limit=30),
        scorer=abstain() if abstain_only else [abstain(), includes()],
    )
    log = eval(task, mockllm_model(["5", "4", "2"]))[0]
    assert log.status == "success"
    assert log.samples
    model_events = [e for e in log.samples[0].events if e.event == "model"]
    # with no score the first submission is final; otherwise includes() drives retries
    assert len(model_events) == (1 if abstain_only else 3)


def test_basic_agent_retries_with_custom_incorrect_message():
    @scorer(metrics=[accuracy()])
    def compare_quantities():
        async def score(state: TaskState, target: Target) -> Score:
            answer = float(state.output.completion)
            target_value = float(target.text)
            if answer == target_value:
                return Score(value=1.0, answer=state.output.completion)
            elif answer > target_value:
                return Score(
                    value=0.0,
                    answer=state.output.completion,
                    explanation="Answer is too high",
                )
            else:
                return Score(
                    value=0.0,
                    answer=state.output.completion,
                    explanation="Answer is too low",
                )

        return score

    def custom_incorrect_message(state: TaskState, scores: list[Score]):
        return f"Your response to the input '{state.input}' was incorrect: {scores[0].explanation}"

    async def async_custom_incorrect_message(state: TaskState, scores: list[Score]):
        return f"Your response to the input '{state.input}' was incorrect: {scores[0].explanation}"

    def check_task(incorrect_message):
        addition_task = Task(
            dataset=[Sample(input="What is 1 + 1?", target="2")],
            solver=basic_agent(
                tools=[addition()],
                max_attempts=3,
                message_limit=30,
                incorrect_message=incorrect_message,
            ),
            scorer=compare_quantities(),
        )
        log = eval(addition_task, mockllm_model(["5", "1", "2"]), display="plain")[0]
        assert log.results.scores[0].metrics["accuracy"].value == 1
        user_msgs = [
            m.content for m in log.samples[0].messages if isinstance(m, ChatMessageUser)
        ]
        assert user_msgs == [
            "What is 1 + 1?",
            "Your response to the input 'What is 1 + 1?' was incorrect: Answer is too high",
            "Your response to the input 'What is 1 + 1?' was incorrect: Answer is too low",
        ]

    check_task(custom_incorrect_message)
    check_task(async_custom_incorrect_message)


def test_basic_agent_provide_answer():
    @solver
    def validate_answer() -> Solver:
        async def execute(state: TaskState, generate: Generate) -> TaskState:
            if state.output.completion == "2":
                raise RuntimeError("Submitted answer not properly concatenated")
            return state

        return execute

    task = Task(
        dataset=[Sample(input="What is 1 + 1?", target=["2", "2.0", "Two"])],
        solver=[
            basic_agent(
                tools=[addition()],
                max_attempts=1,
                message_limit=30,
                submit_append=True,
            ),
            validate_answer(),
        ],
        scorer=includes(),
    )
    log = eval(task, mockllm_model(["2"]))[0]
    assert log.results.scores[0].metrics["accuracy"].value == 1


def test_basic_agent_respects_token_limit():
    task = Task(
        dataset=[Sample(input="What is 1 + 1?", target=["2", "2.0", "Two"])],
        solver=basic_agent(token_limit=10),
        scorer=includes(),
    )
    model_output = ModelOutput.from_content(model="mockllm", content="hello")
    model_output.usage = ModelUsage(total_tokens=7)
    model = get_model("mockllm/model", custom_outputs=[model_output] * 5)

    log = eval(task, model)[0]

    assert log.status == "success"
    assert sum(usage.total_tokens for usage in log.stats.model_usage.values()) == 14


def test_basic_agent_accepts_string_token_limit():
    task = Task(
        dataset=[Sample(input="What is 1 + 1?", target=["2", "2.0", "Two"])],
        solver=basic_agent(token_limit="output:5"),
        scorer=includes(),
    )
    model_output = ModelOutput.from_content(model="mockllm", content="hello")
    model_output.usage = ModelUsage(input_tokens=10, output_tokens=3, total_tokens=13)
    model = get_model("mockllm/model", custom_outputs=[model_output] * 5)

    log = eval(task, model)[0]

    # the limit (5 output tokens) trips on the 2nd generation (6 output tokens)
    assert log.status == "success"
    assert sum(usage.output_tokens for usage in log.stats.model_usage.values()) == 6


def test_basic_agent_rejects_invalid_string_token_limit():
    with pytest.raises(ValueError):
        basic_agent(token_limit="xyz")


def test_basic_agent_respects_message_limit():
    task = Task(
        dataset=[Sample(input="What is 1 + 1?", target=["2", "2.0", "Two"])],
        solver=basic_agent(message_limit=3),
        scorer=includes(),
    )
    model = get_model("mockllm/model")

    log = eval(task, model)[0]

    assert log.status == "success"
    assert len(log.samples[0].messages) == 3


def test_basic_agent_uses_task_message_limit():
    task = Task(
        dataset=[Sample(input="What is 1 + 1?", target=["2", "2.0", "Two"])],
        solver=basic_agent(),
        scorer=includes(),
        message_limit=3,
    )
    model = get_model("mockllm/model")

    log = eval(task, model)[0]

    assert log.status == "success"
    assert len(log.samples[0].messages) == 3


def test_basic_agent_defaults_to_50_message_limit():
    task = Task(
        dataset=[Sample(input="What is 1 + 1?", target=["2", "2.0", "Two"])],
        solver=basic_agent(),
        scorer=includes(),
    )
    model = get_model("mockllm/model")

    log = eval(task, model)[0]

    assert log.status == "success"
    assert len(log.samples[0].messages) == 50


def test_basic_agent_accepts_tuple_init():
    task = Task(
        dataset=[Sample(input="What is 1 + 1?", target=["2", "2.0", "Two"])],
        solver=basic_agent(
            init=(
                system_message("You are a helpful assistant."),
                system_message(AGENT_SYSTEM_MESSAGE),
            )
        ),
        scorer=includes(),
        message_limit=3,
    )
    model = get_model("mockllm/model")

    log = eval(task, model)[0]

    assert log.status == "success"


@pytest.mark.parametrize(
    "same_turn",
    [pytest.param(False, id="next-turn"), pytest.param(True, id="same-turn")],
)
async def test_basic_agent_accepts_valid_submit_after_failed_submit(
    same_turn: bool,
) -> None:
    model_name = "mockllm/model"
    invalid = ModelOutput.for_tool_call(model_name, "submit", {})
    valid = ModelOutput.for_tool_call(model_name, "submit", {"answer": "Paris"})
    if same_turn:
        assert invalid.message.tool_calls and valid.message.tool_calls
        invalid.message.tool_calls.extend(valid.message.tool_calls)
        outputs = [invalid]
    else:
        outputs = [invalid, valid]

    task = Task(
        dataset=[Sample(input="What is the capital of France?", target="Paris")],
        solver=basic_agent(),
        scorer=match(),
    )
    model = get_model(model_name, custom_outputs=outputs)
    log = (await eval_async(task, model=model))[0]
    assert log.status == "success"
    assert log.samples
    sample = log.samples[0]
    assert sample.scores
    assert sample.scores["match"].value == CORRECT
    assert sample.output.completion == "Paris"
    tool_messages = [m for m in sample.messages if isinstance(m, ChatMessageTool)]
    assert [m.error.type if m.error else None for m in tool_messages] == [
        "parsing",
        None,
    ]
    assert sum(event.event == "model" for event in sample.events) == len(outputs)


async def test_basic_agent_failed_submit_does_not_consume_attempt() -> None:
    task = Task(
        dataset=[Sample(input="What is the capital of France?", target="Paris")],
        solver=basic_agent(max_attempts=2),
        scorer=match(),
    )
    model_name = "mockllm/model"
    model = get_model(
        model_name,
        custom_outputs=[
            ModelOutput.for_tool_call(model_name, "submit", arguments)
            for arguments in ({}, {"answer": "London"}, {"answer": "Paris"})
        ],
    )
    log = (await eval_async(task, model=model))[0]
    assert log.status == "success"
    assert log.samples
    sample = log.samples[0]
    assert sample.scores
    assert sample.scores["match"].value == CORRECT
    assert sample.output.completion == "Paris"
    assert [
        event.score.value for event in sample.events if isinstance(event, ScoreEvent)
    ] == [INCORRECT, CORRECT]


if __name__ == "__main__":
    test_basic_agent_retries_with_custom_incorrect_message()
