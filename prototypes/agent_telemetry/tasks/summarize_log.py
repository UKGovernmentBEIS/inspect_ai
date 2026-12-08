"""Write a JSON summary of a scenario log: IDs, the span tree, tool calls and sandbox execs.

The summary has what a correlator test needs from the log, without the eval
spec's paths and environment details. Usage:

    python summarize_log.py LOG_FILE > summary.json
"""

import json
import sys
from typing import Any

from inspect_ai.event import SandboxEvent, SpanBeginEvent, ToolEvent
from inspect_ai.log import read_eval_log


def summarize(log_file: str) -> dict[str, Any]:
    log = read_eval_log(log_file)
    samples = []
    for sample in log.samples or []:
        events: list[dict[str, Any]] = []
        for event in sample.events:
            if isinstance(event, SpanBeginEvent):
                events.append(
                    {
                        "event": "span_begin",
                        "id": event.id,
                        "parent_id": event.parent_id,
                        "name": event.name,
                        "type": event.type,
                    }
                )
            elif isinstance(event, ToolEvent):
                events.append(
                    {
                        "event": "tool",
                        "span_id": event.span_id,
                        "function": event.function,
                        "arguments": event.arguments,
                        "result": str(event.result)[:500],
                        "agent": event.agent,
                    }
                )
            elif isinstance(event, SandboxEvent) and event.action == "exec":
                events.append(
                    {
                        "event": "sandbox_exec",
                        "span_id": event.span_id,
                        "timestamp": event.timestamp.isoformat(),
                        "completed": event.completed.isoformat()
                        if event.completed
                        else None,
                        "cmd": event.cmd,
                        "result": event.result,
                        "metadata": event.metadata,
                    }
                )
        samples.append(
            {
                "id": sample.id,
                "epoch": sample.epoch,
                "uuid": sample.uuid,
                "events": events,
            }
        )
    return {
        "eval_set_id": log.eval.eval_set_id,
        "run_id": log.eval.run_id,
        "eval_id": log.eval.eval_id,
        "task": log.eval.task,
        "status": log.status,
        "samples": samples,
    }


if __name__ == "__main__":
    json.dump(summarize(sys.argv[1]), sys.stdout, indent=2)
    sys.stdout.write("\n")
