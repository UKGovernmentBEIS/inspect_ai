from test_helpers.live_models import OPENAI_MODEL
from test_helpers.utils import skip_if_no_openai

from inspect_ai import Task, eval
from inspect_ai.dataset import Sample
from inspect_ai.solver import (
    Solver,
    chain_of_thought,
    generate,
    prompt_template,
    solver,
    system_message,
)
from inspect_ai.solver._prompt import assistant_message, user_message
from inspect_ai.solver._solver import Generate
from inspect_ai.solver._task_state import TaskState

PROMPT_TEMPLATE = """
Please answer this question.

{param}

{variable}

{prompt}

{unknown}

{{escaped}}
"""

PARAM_VALUE = "param_value"
VARIABLE_VALUE = "variable_value"
PROMPT_VALUE = "prompt_value"


def check_template_variables(template_solver: Solver, index: int = 0):
    @solver
    def set_store_var(name: str, value: str) -> Solver:
        async def solve(state: TaskState, generate: Generate):
            state.store.set(name, value)
            return state

        return solve

    task = Task(
        dataset=[
            Sample(
                input="Say hello.",
                target="Hello",
                metadata=dict(prompt=PROMPT_VALUE),
            )
        ],
        solver=[set_store_var("variable", VARIABLE_VALUE), template_solver, generate()],
    )

    log = eval(task, model="mockllm/model")[0]
    assert log.samples
    message = log.samples[0].messages[index].text

    assert VARIABLE_VALUE in message
    assert PARAM_VALUE in message
    assert "{unknown}" in message
    assert "{escaped}" in message

    return message


def test_prompt_template_variables():
    message = check_template_variables(
        prompt_template(PROMPT_TEMPLATE, param=PARAM_VALUE)
    )
    assert PROMPT_VALUE not in message


def test_system_message_variables():
    check_template_variables(system_message(PROMPT_TEMPLATE, param=PARAM_VALUE))


def test_user_message_variables():
    check_template_variables(user_message(PROMPT_TEMPLATE, param=PARAM_VALUE), index=-2)


@skip_if_no_openai
def test_user_and_assistant_message():
    ASSISTANT_MESSAGE = "Did you mean 'hello' or 'hello, world'?"
    task = Task(
        dataset=[Sample(input="Say hello.", target="hello")],
        solver=[
            assistant_message(ASSISTANT_MESSAGE),
            user_message("I meant 'hello'"),
        ],
    )
    log = eval(task, model=OPENAI_MODEL)[0]
    assert log.status == "success"
    assert log.samples
    assert log.samples[0].messages[1].text == ASSISTANT_MESSAGE


def test_chain_of_thought_template_with_extra_placeholders():
    """Unknown {name} placeholders pass through; JSON braces still use {{ }}.

    Under str.format() this template raised KeyError on `{custom_field}`;
    format_template() substitutes only the names it knows.
    """
    custom_cot = """{prompt}

Reason step-by-step. Put the value of {custom_field} in your answer.
Return output in JSON format: {{"answer": "value"}}."""

    task = Task(
        dataset=[Sample(input="Solve this problem", target="done")],
        solver=[chain_of_thought(template=custom_cot), generate()],
    )
    log = eval(task, model="mockllm/model")[0]
    assert log.samples
    message = log.samples[0].messages[0].text
    assert "Solve this problem" in message
    assert "{custom_field}" in message
    assert '{"answer": "value"}' in message


def test_chain_of_thought_resource(tmp_path):
    template_file = tmp_path / "cot.txt"
    template_file.write_text("Reason carefully:\n{prompt}\nANSWER: 42")

    task = Task(
        dataset=[Sample(input="What is 20 + 22?", target="42")],
        solver=[chain_of_thought(str(template_file)), generate()],
    )
    log = eval(task, model="mockllm/model")[0]
    assert log.samples
    assert (
        "Reason carefully:\nWhat is 20 + 22?\nANSWER: 42"
        in log.samples[0].messages[0].text
    )
