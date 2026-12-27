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
- A line that the decoder raises an error for, as a corrupt one may make it,
  is one of those other lines. Its record says what the `error` was, and the
  next line is read as usual (LOG-6).

The original line is kept as the record's body (CH-3) wherever the attributes
don't hold all of it: for `log.invalid`, for an event from a decoder, and for
plain text with bytes that aren't UTF-8.

With a `contract` (contract.py), each event is also checked against it
(LOG-5). An event that breaks it is recorded all the same, so waits find it,
and a `log.violation` record that says what is wrong follows, related to it.
Violations fail the test when the channel is closed, apart from
`log.invalid` lines; with `violations="record"` they are only recorded. A
wait or a check that names an event or a field that the contract doesn't
have raises HarnessError at once.

A log can have gaps (LOG-7): the serial port was lost for a while, or the
contract says which field numbers the events (`sequence`), and numbers are
missing. Those are `log.gap` records, related to the event after the gap. A gap
alone changes nothing, but expect_no_log() over one is Inconclusive, as the
event may have been in it. A gap shows only at the next line, so close() looks
again at the checks that have passed.
"""

from __future__ import annotations

import json
import warnings
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .channel import DEFAULT_TIMEOUT, Channel, Differences, compare_line, differences, similar
from .contract import LogContract, SequenceCheck
from .journal import HarnessError, Inconclusive, Journal, Record

__all__ = ["Decoder", "LogChannel", "LogEvent", "json_event"]

_MAX_LISTED = 20  # lines or events that a failure shows
_PLAIN_LINES_RENAMED = "log_contract=False is now plain_lines=True; the old name goes in 1.0"

Decoder = Callable[[bytes], "dict[str, Any] | None"]
"""Turns one log line, without its line ending, into an event: a dict with
an "event" field. Returns None for a line that isn't an event. An error that it
raises counts as that too, and is recorded."""


@dataclass(frozen=True)
class LogEvent:
    """One line of the DUT's structured log. `record` is its journal entry."""

    record: Record

    @property
    def event(self) -> str:
        """The event's name, such as "net.up"."""
        return self.record.attributes["event"]

    @property
    def fields(self) -> dict[str, Any]:
        """All of the event's fields, with its name as `event`."""
        return self.record.attributes

    def __getitem__(self, key: str) -> Any:
        return self.record.attributes[key]

    def get(self, key: str, default: Any = None) -> Any:
        """Return the field `key`, or `default` if the event has none."""
        return self.record.attributes.get(key, default)


def json_event(line: bytes) -> dict[str, Any] | None:
    """The default decoder: a line that is a JSON object with an "event" field."""
    try:
        event = json.loads(line)
    except ValueError:
        return None
    return event if isinstance(event, dict) and isinstance(event.get("event"), str) else None


def decode(decoder: Decoder, line: bytes) -> tuple[dict[str, Any] | None, str | None]:
    """The line's event, or None and what went wrong, if anything did. Any
    error counts: a corrupt line can make a decoder raise whatever it likes,
    and must not stop the log."""
    try:
        return decoder(line), None
    except Exception as error:
        return None, f"{type(error).__name__}: {error}"


def _close_after(channel: Any, exc_type: type[BaseException] | None) -> None:
    """Close at the end of a `with` block. What the block raised, such as a
    failure, is not replaced by an inconclusive result found while closing."""
    try:
        channel.close()
    except Inconclusive:
        if exc_type is None:
            raise


class LogChannel(Channel):
    """A channel that records a DUT's log lines, and the checks on them."""

    can_send = False
    can_receive = True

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
        self.log_contract = not self.plain_lines
        """Deprecated, goes in 1.0: the opposite of `plain_lines`."""
        self.decoder = decoder or json_event
        self.contract = LogContract.load(contract) if isinstance(contract, (str, Path)) else contract
        """The contract that the log is checked against, or None."""
        self.violations = violations
        sequence = self.contract._sequence if self.contract else None
        self._sequence = SequenceCheck(sequence) if sequence else None
        self._last_event = self._start
        self._absences: list[tuple[int, Record]] = []
        """The checks that passed as nothing was logged: from where, and each result."""
        if self.contract is not None:
            used = {**journal.metadata.get("log_contracts", {}), self.contract.name: self.contract.version}
            if used != journal.metadata.get("log_contracts"):
                journal.set_metadata(log_contracts=used)

    def close(self) -> None:
        """Stop recording, and check the log. Each kind of channel has its own."""
        raise NotImplementedError

    def write(self, data: bytes) -> Record:
        """Send bytes to the DUT, on a channel that can: see `can_send`."""
        raise RuntimeError(f"{self.name}: can't send: this channel only receives")

    def __exit__(self, exc_type: type[BaseException] | None, *_: object) -> None:
        _close_after(self, exc_type)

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
            lambda r: _compare_event(r, event, fields),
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
            compare_line(containing),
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
        also count. Inconclusive if the log has a known gap in that time, here
        or, if the gap shows only later, when the channel is closed.
        """
        self._check_expected(event)
        after = self._positions.get("log", self._start)
        passed = self._absent(
            "log",
            f"no log event {event}",
            lambda r: r.type == "log.event" and r.attributes["event"] == event,
            duration,
        )
        self._absences.append((after, passed))

    def _missed(self, position: str, after: int, before: int | None = None) -> tuple[str, Record | None]:
        """The gaps in the log that overlap the time between two records."""
        if position not in ("log", "line"):
            return "", None
        gaps: list[tuple[int, int | None, str, Record]] = []  # the last record before it, the first after it
        for r in self.journal.records(self._start):
            if r.channel != self.name:
                continue
            if r.type == "log.gap":
                text = f"{_lines(r.attributes['missing'])} missing before #{r.related_to}"
                gaps.append((r.attributes["since"], r.related_to, text, r))
            elif r.type == "serial.lost":
                gaps.append((r.seq, None, f"the serial port was lost at #{r.seq}", r))
            elif r.type in ("serial.reopened", "serial.opened") and gaps and gaps[-1][1] is None:
                since, _, text, lost = gaps[-1]
                gaps[-1] = (since, r.seq, f"{text}, until #{r.seq}", lost)
        found = [
            (text, record)
            for since, until, text, record in gaps
            if (until is None or until > after) and (before is None or since < before)
        ]
        return "; ".join(text for text, _ in found), found[0][1] if found else None

    def _look_again(self) -> None:
        """Raise Inconclusive if a gap has shown up in the time of a check that passed."""
        absences, self._absences = self._absences, []
        doubts = []
        for after, result in absences:
            missed, evidence = self._missed("log", after, result.seq)
            if missed:
                what = result.attributes["expected"]
                self._unsettled(what, missed, evidence)
                doubts.append(f"{what} (checked at #{result.seq}): {missed}")
        if doubts:
            raise Inconclusive(f"{self.name}: checks that passed can't be relied on:\n{_listed(doubts)}")

    def _record_line(self, line: bytes, **extra: Any) -> Record:
        """Record one log line, without its line ending. `extra` attributes
        describe the line itself, such as `partial` for a line cut short."""
        event, error = decode(self.decoder, line)
        if event is not None:
            record = self.journal.append(
                "message", "log.event", channel=self.name, direction="inbound", attributes={**event, **extra},
                body=None if self.decoder is json_event else line,  # JSON's fields say it all
            )  # fmt: skip
            missing = self._sequence.missing(event) if self._sequence else 0
            if missing:
                self.journal.append(
                    "lifecycle", "log.gap", channel=self.name, related_to=record.seq,
                    attributes={"missing": missing, "since": self._last_event},
                )  # fmt: skip
            self._last_event = record.seq
            problems = self.contract.problems(event) if self.contract else []
            if problems:
                self.journal.append(
                    "result", "log.violation", channel=self.name, related_to=record.seq,
                    attributes={"event": event["event"], "expected": f"log contract {self.contract}",
                                "problem": "; ".join(problems)},
                )  # fmt: skip
            return record
        if error is not None:
            extra["error"] = error
        if self.plain_lines:
            text = line.decode(errors="replace")
            return self.journal.append(
                "message", "log.text", channel=self.name, direction="inbound",
                attributes={"line": text, **extra}, body=None if text.encode() == line else line,
            )  # fmt: skip
        return self.journal.append(
            "message", "log.invalid", channel=self.name, direction="inbound", body=line, attributes=extra
        )

    def _check_expected(self, event: str | None, fields: Mapping[str, Any] | None = None) -> None:
        if self.contract is not None:
            self.contract._check_expected(event, fields or {})

    def _contract_problem(self) -> str | None:
        """What fails the test in the log so far, or None: lines that aren't
        events, and events that break the contract."""
        records = [r for r in self.journal.records(self._start) if r.channel == self.name]
        problems = []
        invalid = [
            (r.body or b"").decode(errors="replace")
            + (f"  (the decoder failed: {r.attributes['error']})" if "error" in r.attributes else "")
            for r in records
            if r.type == "log.invalid"
        ]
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


def _compare_event(r: Record, event: str | None, fields: dict[str, Any]) -> Differences | None:
    """Close: the same event with other values, or one named much like it."""
    if r.type != "log.event":
        return None
    have = r.attributes
    if event is None:
        # Any event would do, so one is close only if it has such a field.
        return differences(fields, have) if any(name in have for name in fields) or not fields else None
    if have["event"] != event and not similar(event, have["event"]):
        return None
    return differences({"event": event, **fields}, have)


def _lines(count: int) -> str:
    return "1 log line is" if count == 1 else f"{count} log lines are"


def _listed(lines: list[str]) -> str:
    more = [f"... and {len(lines) - _MAX_LISTED} more"] if len(lines) > _MAX_LISTED else []
    return "\n".join(f"    {line}" for line in lines[:_MAX_LISTED] + more)
