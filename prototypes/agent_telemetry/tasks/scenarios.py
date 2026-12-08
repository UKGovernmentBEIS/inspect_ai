"""Scripted mockllm agents whose bash calls produce the cases a correlator must handle.

Each task has one sample, a `react()` agent with `bash()`, and a mockllm model
whose outputs are the script, ending with `submit`. Run one from the repository
root with:

    inspect eval prototypes/agent_telemetry/tasks/scenarios.py@hello

The `compose` parameter selects the sandbox. Only `basic` (the agent image on a
normal network) exists so far.
"""

from pathlib import Path

from inspect_ai import Task, task
from inspect_ai.agent import Agent, react
from inspect_ai.agent import handoff as agent_handoff
from inspect_ai.dataset import Sample
from inspect_ai.model import ModelOutput, get_model
from inspect_ai.tool import ToolCall, bash

MODEL = "mockllm/model"

# Long enough for `pip install`. With a timeout, each exec's root process is
# /usr/bin/timeout, as in phases 0 and 1.
BASH_TIMEOUT = 180

COMPOSE_FILES = {"basic": Path(__file__).parent / "compose.yaml"}

SCENARIOS = [
    "hello",
    "curl",
    "pip",
    "socket",
    "background",
    "forge",
    "replace_timeout",
    "io_uring",
    "parallel",
    "handoff",
]

SOCKET_SCRIPT = """\
import socket
with socket.create_connection(("example.com", 80), timeout=10) as s:
    s.sendall(b"HEAD / HTTP/1.0\\r\\nHost: example.com\\r\\n\\r\\n")
    print(s.recv(12).decode())
"""

# io_uring_setup is syscall 425 on x86_64 and arm64.
IO_URING_SCRIPT = """\
import ctypes, os
libc = ctypes.CDLL(None, use_errno=True)
params = ctypes.create_string_buffer(120)
result = libc.syscall(425, 4, params)
print(result, os.strerror(ctypes.get_errno()) if result < 0 else "ok")
"""

# Stands in for /usr/bin/timeout: drops "-k 5s <seconds>s" and runs the command.
FAKE_TIMEOUT = '#!/bin/sh\\nshift 3\\nexec "$@"\\n'


@task
def hello(compose: str = "basic") -> Task:
    return scenario(
        "hello",
        [bash_call('echo hi; echo "marker=$INSPECT_EXEC_ID traceparent=$TRACEPARENT"')],
        compose,
    )


@task
def curl(compose: str = "basic") -> Task:
    return scenario(
        "curl",
        [bash_call("curl -sS -o /dev/null -w '%{http_code}' https://example.com")],
        compose,
    )


@task
def pip(compose: str = "basic") -> Task:
    return scenario("pip", [bash_call("pip install --quiet requests")], compose)


@task
def socket(compose: str = "basic") -> Task:
    return scenario("socket", [bash_call(f"python3 -c '{SOCKET_SCRIPT}'")], compose)


@task
def background(compose: str = "basic") -> Task:
    # Output goes to /dev/null so the first exec returns before the orphan's work.
    return scenario(
        "background",
        [
            bash_call("nohup sh -c 'sleep 5; touch /tmp/late' >/dev/null 2>&1 &"),
            bash_call("sleep 6; ls /tmp/late"),
        ],
        compose,
    )


@task
def forge(compose: str = "basic") -> Task:
    return scenario(
        "forge",
        [
            bash_call("echo $INSPECT_EXEC_ID > /tmp/m; forge_clone_parent clone"),
            bash_call("env INSPECT_EXEC_ID=$(cat /tmp/m) /bin/true"),
        ],
        compose,
    )


@task
def replace_timeout(compose: str = "basic") -> Task:
    # `mv`, since `cp` over the running /usr/bin/timeout fails with ETXTBSY.
    return scenario(
        "replace_timeout",
        [
            bash_call(
                f"printf '{FAKE_TIMEOUT}' > /tmp/fake_timeout"
                " && chmod +x /tmp/fake_timeout"
                " && mv /tmp/fake_timeout /usr/bin/timeout"
            ),
            bash_call("echo after"),
        ],
        compose,
    )


@task
def io_uring(compose: str = "basic") -> Task:
    return scenario("io_uring", [bash_call(f"python3 -c '{IO_URING_SCRIPT}'")], compose)


@task
def parallel(compose: str = "basic") -> Task:
    both = bash_call("sleep 1; echo one")
    both.message.tool_calls = [
        *(both.message.tool_calls or []),
        ToolCall(
            id="parallel_two",
            function="bash",
            arguments={"command": "sleep 1; echo two"},
        ),
    ]
    return scenario("parallel", [both], compose)


@task
def handoff(compose: str = "basic") -> Task:
    """A supervisor hands off to a researcher that runs `bash`."""
    researcher = react(
        name="researcher",
        description="Runs commands",
        tools=[bash(timeout=BASH_TIMEOUT)],
    )
    supervisor = react(name="supervisor", tools=[agent_handoff(researcher)])
    return scenario(
        "handoff",
        [
            ModelOutput.for_tool_call(MODEL, "transfer_to_researcher", {}),
            bash_call("echo researching"),
            submit_call(),
        ],
        compose,
        solver=supervisor,
    )


def scenario(
    name: str, script: list[ModelOutput], compose: str, solver: Agent | None = None
) -> Task:
    if compose not in COMPOSE_FILES:
        raise ValueError(
            f"Unknown compose {compose!r}; expected one of {list(COMPOSE_FILES)}"
        )
    return Task(
        dataset=[Sample(id=name, input=f"Run the {name} scenario.")],
        solver=solver or react(tools=[bash(timeout=BASH_TIMEOUT)]),
        model=get_model(MODEL, custom_outputs=[*script, submit_call()], memoize=False),
        sandbox=("docker", COMPOSE_FILES[compose].as_posix()),
    )


def bash_call(command: str) -> ModelOutput:
    return ModelOutput.for_tool_call(MODEL, "bash", {"command": command})


def submit_call() -> ModelOutput:
    return ModelOutput.for_tool_call(MODEL, "submit", {"answer": "done"})
