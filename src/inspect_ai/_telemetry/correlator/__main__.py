"""Command line: `python -m inspect_ai._telemetry.correlator offline|live ...`."""

import argparse
import logging
import sys
from contextlib import ExitStack, nullcontext
from typing import Sequence, TextIO

from inspect_ai._util.file import file

from ._attribute import DEFAULT_CLOCK_TOLERANCE
from ._live import (
    DEFAULT_HOLD,
    DEFAULT_MAX_SAMPLE_AGE,
    DEFAULT_ROOT_GRACE,
    DEFAULT_SAMPLE_GRACE,
    LiveCorrelator,
    RecordSink,
)
from ._offline import run_offline
from ._source import events_command, tetragon_source


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m inspect_ai._telemetry.correlator",
        description="Attribute Tetragon process events to Inspect samples and tool calls.",
    )
    commands = parser.add_subparsers(dest="command", required=True)
    offline = commands.add_parser(
        "offline",
        help="Correlate a Tetragon export with an exec registrations file.",
        description=(
            "Write one JSON record per Tetragon event, with its attribution, then one "
            "per registered exec without a root. A summary goes to stderr."
        ),
    )
    offline.add_argument("--tetragon", required=True, help="Tetragon JSON export")
    offline.add_argument(
        "--registrations", required=True, help="INSPECT_EXEC_REGISTRATIONS file"
    )
    offline.add_argument(
        "--labels", help="`docker inspect` output for the sample containers"
    )
    offline.add_argument("--output", help="Output file (default: stdout)")
    offline.add_argument(
        "--clock-offset",
        type=float,
        default=0.0,
        help="Seconds to add to registration times to get Tetragon's clock",
    )
    offline.add_argument(
        "--clock-tolerance",
        type=float,
        default=DEFAULT_CLOCK_TOLERANCE / 1e9,
        help="Seconds allowed around an exec's registered window (CLI path only)",
    )
    live = commands.add_parser(
        "live",
        help="Correlate Tetragon's event stream as Inspect runs (started by Inspect).",
        description=(
            "Read messages from Inspect on stdin and Tetragon's events from the "
            "source, and answer on stdout. Logs go to stderr."
        ),
    )
    live.add_argument(
        "--source",
        default=None,
        help="docker-exec:<container> or grpc:<host>:<port> "
        "(default: INSPECT_TETRAGON_SOURCE or docker-exec:tetragon)",
    )
    live.add_argument("--records", help="Also write the records to this JSONL file")
    live.add_argument(
        "--otlp",
        action="store_true",
        help="Send process spans and records over OTLP/HTTP (needs the telemetry extra)",
    )
    live.add_argument("--hold", type=float, default=DEFAULT_HOLD)
    live.add_argument("--root-grace", type=float, default=DEFAULT_ROOT_GRACE)
    live.add_argument("--sample-grace", type=float, default=DEFAULT_SAMPLE_GRACE)
    live.add_argument("--max-sample-age", type=float, default=DEFAULT_MAX_SAMPLE_AGE)
    args = parser.parse_args(argv)

    if args.command == "live":
        return _live(args)

    output: TextIO
    with file(args.output, "w") if args.output else nullcontext(sys.stdout) as output:
        try:
            run_offline(
                tetragon=args.tetragon,
                registrations=args.registrations,
                labels=args.labels,
                output=output,
                summary=sys.stderr,
                clock_offset=round(args.clock_offset * 1e9),
                clock_tolerance=round(args.clock_tolerance * 1e9),
            )
        except ValueError as ex:
            parser.error(str(ex))
    return 0


def _live(args: argparse.Namespace) -> int:
    from ._child import JsonlSink, MultiSink, run_child

    logging.basicConfig(
        stream=sys.stderr, level=logging.INFO, format="%(levelname)s %(message)s"
    )
    with ExitStack() as stack:
        sinks: list[RecordSink] = []
        if args.records:
            sinks.append(JsonlSink(stack.enter_context(open(args.records, "a"))))
        if args.otlp:
            from ._export import OTelSink

            sinks.append(OTelSink())
        sink = MultiSink(sinks)
        correlator = LiveCorrelator(
            sink,
            hold=args.hold,
            root_grace=args.root_grace,
            sample_grace=args.sample_grace,
            max_sample_age=args.max_sample_age,
        )
        return run_child(
            events_command(args.source or tetragon_source()),
            sink,
            stdin=sys.stdin,
            stdout=sys.stdout,
            correlator=correlator,
        )


if __name__ == "__main__":
    sys.exit(main())
