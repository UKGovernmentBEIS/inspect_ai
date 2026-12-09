"""Command line: `python -m inspect_ai._telemetry.correlator offline ...`."""

import argparse
import sys
from contextlib import nullcontext
from typing import Sequence, TextIO

from inspect_ai._util.file import file

from ._attribute import DEFAULT_CLOCK_TOLERANCE
from ._offline import run_offline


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
    args = parser.parse_args(argv)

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


if __name__ == "__main__":
    sys.exit(main())
