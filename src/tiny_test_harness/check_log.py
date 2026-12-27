"""Check a saved log against a log contract, without a test.

    python -m tiny_test_harness.check_log log-events.toml device.log
    picocom -b 115200 /dev/ttyUSB0 | python -m tiny_test_harness.check_log log-events.toml

Prints each problem with its line, and exits with code 1 if there were any,
or 2 if the contract itself, a log or the decoder can't be read. If the
contract says which field numbers the events (`sequence`), it also prints where
lines are missing. That breaks no contract, so it doesn't change the exit code.
"""

from __future__ import annotations

import argparse
import sys
from collections.abc import Iterable
from pathlib import Path

from .contract import LogContract, SequenceCheck
from .device import load_decoder
from .journal import HarnessError
from .logs import Decoder, decode, json_event


def check(contract: LogContract, name: str, lines: Iterable[bytes], decoder: Decoder, plain_lines: bool) -> list[int]:
    """Print the problems in one log. Returns how many events it has, how
    many of them break the contract, how many lines aren't events, and how
    many lines are missing."""
    events = broken = other = lost = 0
    sequence = SequenceCheck(contract._sequence) if contract._sequence else None
    for number, raw in enumerate(lines, 1):
        line = raw.rstrip(b"\r\n")
        if not line:
            continue
        event, error = decode(decoder, line)
        if event is None:
            other += 1
            if not plain_lines:
                why = f" (the decoder failed: {error})" if error else ""
                print(f"{name}:{number}: not an event: {line.decode(errors='replace')[:200]}{why}")
            continue
        events += 1
        missing = sequence.missing(event) if sequence else 0
        if missing:
            lost += missing
            print(f"{name}:{number}: {missing} missing before this line")
        problems = contract.problems(event)
        if problems:
            broken += 1
            print(f"{name}:{number}: {event['event']}: {'; '.join(problems)}")
    return [events, broken, other, lost]


def main() -> int:
    parser = argparse.ArgumentParser(
        prog="python -m tiny_test_harness.check_log", description=(__doc__ or "").split("\n")[0]
    )
    parser.add_argument("contract", type=Path, help="the log contract, a TOML file")
    parser.add_argument("logs", nargs="*", type=Path, help="saved logs (default: standard input)")
    parser.add_argument("--decoder", help="for a log that isn't JSON: file.py:function or package.module:function")
    parser.add_argument("--plain-lines", action="store_true", help="allow lines that aren't events")
    args = parser.parse_args()
    totals = [0, 0, 0, 0]
    try:
        contract = LogContract.load(args.contract)
        decoder = load_decoder(args.decoder) if args.decoder else json_event
        for path in args.logs or [None]:
            if path is None:
                counts = check(contract, "stdin", sys.stdin.buffer, decoder, args.plain_lines)
            else:
                with path.open("rb") as log:
                    counts = check(contract, str(path), log, decoder, args.plain_lines)
            totals = [a + b for a, b in zip(totals, counts, strict=True)]
    except (HarnessError, OSError) as error:
        print(error, file=sys.stderr)
        return 2
    events, broken, other, lost = totals
    summary = f"{contract}: {events} events, {broken} that break the contract, {other} lines that aren't events"
    print(summary + (f", {lost} lines missing" if contract._sequence else ""))
    return 1 if broken or (other and not args.plain_lines) else 0


if __name__ == "__main__":
    sys.exit(main())
