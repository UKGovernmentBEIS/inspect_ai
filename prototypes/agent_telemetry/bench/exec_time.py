"""Per-exec time of the Docker provider's CLI and Engine API exec paths.

Runs a trivial command N times through `DockerSandboxEnvironment.exec` on each
path, one at a time and then with several execs in flight, against the daemon
the docker CLI selects (`DOCKER_HOST`, `DOCKER_CONTEXT`). Run from the
repository root:

    uv run python prototypes/agent_telemetry/bench/exec_time.py --execs 200
"""

import argparse
import os
import statistics
import time
from collections.abc import Awaitable, Callable
from functools import partial

import anyio

from inspect_ai._util._async import tg_collect
from inspect_ai.util._sandbox.docker.docker import DockerSandboxEnvironment
from inspect_ai.util._sandbox.environment import SandboxEnvironment

TASK_NAME = "agent_telemetry_exec_bench"
COMMAND = ["true"]


async def timed_exec(env: SandboxEnvironment, timeout: int | None) -> float:
    start = time.perf_counter()
    result = await env.exec(COMMAND, timeout=timeout)
    elapsed = time.perf_counter() - start
    if not result.success:
        raise RuntimeError(f"exec failed: {result}")
    return elapsed


async def run_sequential(
    env: SandboxEnvironment, execs: int, timeout: int | None
) -> list[float]:
    return [await timed_exec(env, timeout) for _ in range(execs)]


async def run_concurrent(
    env: SandboxEnvironment, execs: int, timeout: int | None, concurrency: int
) -> tuple[list[float], float]:
    async def worker(count: int) -> list[float]:
        return [await timed_exec(env, timeout) for _ in range(count)]

    counts = [execs // concurrency] * concurrency
    start = time.perf_counter()
    tasks: list[Callable[[], Awaitable[list[float]]]] = [
        partial(worker, count) for count in counts
    ]
    results = await tg_collect(tasks)
    wall = time.perf_counter() - start
    return [t for times in results for t in times], wall


def summarize(label: str, times: list[float], wall: float | None = None) -> None:
    ms = sorted(t * 1000 for t in times)
    p95 = ms[int(len(ms) * 0.95) - 1]
    line = (
        f"{label:<32} n={len(ms):<4} mean={statistics.mean(ms):7.1f} ms  "
        f"median={statistics.median(ms):7.1f} ms  p95={p95:7.1f} ms"
    )
    if wall is not None:
        line += f"  throughput={len(ms) / wall:6.1f}/s"
    print(line)


async def main(execs: int, concurrency: int, timeout: int | None) -> None:
    await DockerSandboxEnvironment.task_init(task_name=TASK_NAME, config=None)
    envs = await DockerSandboxEnvironment.sample_init(
        task_name=TASK_NAME, config=None, metadata={}
    )
    try:
        env = envs["default"]
        for path in ("cli", "api"):
            os.environ["INSPECT_DOCKER_EXEC"] = path
            # warm up: endpoint lookup, container lookup, image page cache
            await run_sequential(env, 5, timeout)
            summarize(f"{path} sequential", await run_sequential(env, execs, timeout))
            times, wall = await run_concurrent(env, execs, timeout, concurrency)
            summarize(f"{path} concurrent ({concurrency} in flight)", times, wall)
    finally:
        await DockerSandboxEnvironment.sample_cleanup(
            task_name=TASK_NAME, config=None, environments=envs, interrupted=False
        )
        await DockerSandboxEnvironment.task_cleanup(
            task_name=TASK_NAME, config=None, cleanup=True
        )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--execs", type=int, default=200)
    parser.add_argument("--concurrency", type=int, default=8)
    parser.add_argument(
        "--timeout",
        type=int,
        default=None,
        help="exec timeout in seconds, which adds the in-container timeout wrapper",
    )
    parser.add_argument("--backend", choices=["asyncio", "trio"], default="asyncio")
    args = parser.parse_args()
    anyio.run(main, args.execs, args.concurrency, args.timeout, backend=args.backend)
