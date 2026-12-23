"""A DUT's log, line by line, whatever carries it: a process's stderr or a
serial port (LOG-1).

Each line is classified the same way for every source:
- A JSON object with an "event" field is a `log.event` record.
- With a decoder, the decoder turns the line into such an object first,
  for logs that aren't JSON, such as a compact binary-to-text format
  (LOG-8). It returns None for a line that isn't an event.
- Other lines are `log.invalid` records, which fail the test when the
  channel is closed; or, with `plain_lines=True`, `log.text` records, which
  wait_for_line() and log_lines() check, without failing the test.

With a `contract` (contract.py), each event is also checked against it
(LOG-5). An event that breaks it is recorded all the same, so waits find it,
and a `log.violation` record that says what is wrong follows, related to it.
Violations fail the test when the channel is closed, apart from
`log.invalid` lines; with `violations="record"` they are only recorded. A
wait or a check that names an event or a field that the contract doesn't
have raises HarnessError at once.
"""

from __future__ import annotations

import json
import warnings
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .channel import DEFAULT_TIMEOUT, Channel
from .contract import LogContract
from .journal import HarnessError, Journal, Record

_MAX_LISTED = 20  # lines or events that a failure shows
_PLAIN_LINES_RENAMED = "log_contract=False is now plain_lines=True; the old name goes in 1.0"

Decoder = Callable[[bytes], "dict[str, Any] | None"]
"""Turns one log line, without its line ending, into an event: a dict with
an "event" field. Returns None for a line that isn't an event."""


@dataclass(frozen=True)
class LogEvent:
    """One line of the DUT's structured log. `record` is its journal entry."""

    record: Record

    @property
    def event(self) -> str:
        return self.record.attributes["event"]

    @property
    def fields(self) -> dict[str, Any]:
        return self.record.attributes

    def __getitem__(self, key: str) -> Any:
        return self.record.attributes[key]

    def get(self, key: str, default: Any = None) -> Any:
        return self.record.attributes.get(key, default)


def json_event(line: bytes) -> dict[str, Any] | None:
    """The default decoder: a line that is a JSON object with an "event" field."""
    try:
        event = json.loads(line)
    except ValueError:
        return None
    return event if isinstance(event, dict) and isinstance(event.get("event"), str) else None


class LogChannel(Channel):
    """A channel that records a DUT's log lines, and the checks on them."""

    def __init__(
        self,
        journal: Journal,
        name: str,
        *,
        log_contract: bool = True,
        decoder: Decoder | None = None,
        plain_lines: bool = False,
        contract: LogContract | str | Path | None = None,
        violations: str = "fail",
    ):
        super().__init__(journal, name)
        if not log_contract:
            warnings.warn(_PLAIN_LINES_RENAMED, DeprecationWarning, stacklevel=3)
        if violations not in ("fail", "record"):
            raise HarnessError(f"{name}: violations must be 'fail' or 'record', not {violations!r}")
        self.plain_lines = plain_lines or not log_contract
        self.log_contract = not self.plain_lines  # its name until 0.17.0
        self.decoder = decoder or json_event
        self.contract = LogContract.load(contract) if isinstance(contract, (str, Path)) else contract
        self.violations = violations
        if self.contract is not None:
            used = {**journal.metadata.get("log_contracts", {}), self.contract.name: self.contract.version}
            if used != journal.metadata.get("log_contracts"):
                journal.set_metadata(log_contracts=used)

    def wait_for_log(self, event: str | None = None, timeout: float = DEFAULT_TIMEOUT, **fields: Any) -> LogEvent:
        """Return the next log event with this name and these field values.

        Like other waits, this skips events that do not match.
        """
        self._check_expected(event, fields)
        described = " ".join(f"{k}={v!r}" for k, v in fields.items())
        what = f"log event {event or '(any)'}" + (f" with {described}" if fields else "")
        record = self._next(
            "log",
            what,
            lambda r: (
                r.type == "log.event"
                and event in (None, r.attributes["event"])
                and all(r.attributes.get(k) == v for k, v in fields.items())
            ),
            timeout,
        )
        self._result(True, what, record)
        return LogEvent(record)

    def wait_for_line(self, containing: str, timeout: float = DEFAULT_TIMEOUT) -> Record:
        """Return the next plain-text log line that contains this text.

        Plain-text lines are recorded only with plain_lines=True. Like other
        waits, this skips lines that do not match.
        """
        what = f"log line containing {containing!r}"
        record = self._next(
            "line",
            what,
            lambda r: r.type == "log.text" and containing in r.attributes["line"],
            timeout,
        )
        self._result(True, what, record)
        return record

    def log_lines(self, containing: str = "") -> list[Record]:
        """Return the plain-text log lines so far that contain this text, without waiting."""
        return [
            r
            for r in self.journal.records(self._start)
            if r.channel == self.name and r.type == "log.text" and containing in r.attributes["line"]
        ]

    def log_events(self, event: str | None = None) -> list[LogEvent]:
        """Return all log events with this name so far, without waiting."""
        self._check_expected(event)
        return [
            LogEvent(r)
            for r in self.journal.records(self._start)
            if r.channel == self.name and r.type == "log.event" and event in (None, r.attributes["event"])
        ]

    def expect_no_log(self, event: str, duration: float) -> None:
        """Fail if this event is logged before `duration` seconds have passed.

        Events that are already logged and not yet returned by wait_for_log()
        also count.
        """
        self._check_expected(event)
        self._absent(
            "log",
            f"no log event {event}",
            lambda r: r.type == "log.event" and r.attributes["event"] == event,
            duration,
        )

    def _record_line(self, line: bytes, **extra: Any) -> Record:
        """Record one log line, without its line ending. `extra` attributes
        describe the line itself, such as `partial` for a line cut short."""
        event = self.decoder(line)
        if event is not None:
            record = self.journal.append(
                "message", "log.event", channel=self.name, direction="inbound", attributes={**event, **extra}
            )
            problems = self.contract.problems(event) if self.contract else []
            if problems:
                self.journal.append(
                    "result", "log.violation", channel=self.name, related_to=record.seq,
                    attributes={"event": event["event"], "expected": f"log contract {self.contract}",
                                "problem": "; ".join(problems)},
                )  # fmt: skip
            return record
        if self.plain_lines:
            return self.journal.append(
                "message", "log.text", channel=self.name, direction="inbound",
                attributes={"line": line.decode(errors="replace"), **extra},
            )  # fmt: skip
        return self.journal.append(
            "message", "log.invalid", channel=self.name, direction="inbound", body=line, attributes=extra
        )

    def _check_expected(self, event: str | None, fields: Mapping[str, Any] | None = None) -> None:
        if self.contract is not None:
            self.contract.check_expected(event, fields or {})

    def _contract_problem(self) -> str | None:
        """What fails the test in the log so far, or None: lines that aren't
        events, and events that break the contract."""
        records = [r for r in self.journal.records(self._start) if r.channel == self.name]
        problems = []
        invalid = [(r.body or b"").decode(errors="replace") for r in records if r.type == "log.invalid"]
        if invalid:
            problems.append(f"wrote {len(invalid)} log lines that are not events:\n{_listed(invalid)}")
        broken = [
            f"#{r.related_to} {r.attributes['event']}: {r.attributes['problem']}"
            for r in records
            if r.type == "log.violation"
        ]
        if broken and self.violations == "fail":
            problems.append(f"logged {len(broken)} events that break the contract {self.contract}:\n{_listed(broken)}")
        return "\n".join(problems) or None


def _listed(lines: list[str]) -> str:
    more = [f"... and {len(lines) - _MAX_LISTED} more"] if len(lines) > _MAX_LISTED else []
    return "\n".join(f"    {line}" for line in lines[:_MAX_LISTED] + more)
