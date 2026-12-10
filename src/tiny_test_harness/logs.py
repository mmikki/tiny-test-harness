"""A DUT's log, line by line, whatever carries it: a process's stderr or a
serial port (LOG-1).

Each line is classified the same way for every source:
- A JSON object with an "event" field is a `log.event` record.
- With a decoder, the decoder turns the line into such an object first,
  for logs that aren't JSON, such as a compact binary-to-text format
  (LOG-8). It returns None for a line that isn't an event.
- Other lines are `log.invalid` records, which fail the test when the
  channel is closed, because they break the log contract; or, with
  `log_contract=False`, `log.text` records, which wait_for_line() and
  log_lines() check, without failing the test.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from .channel import DEFAULT_TIMEOUT, Channel
from .journal import Journal, Record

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

    def __init__(self, journal: Journal, name: str, *, log_contract: bool = True, decoder: Decoder | None = None):
        super().__init__(journal, name)
        self.log_contract = log_contract
        self.decoder = decoder or json_event

    def wait_for_log(self, event: str | None = None, timeout: float = DEFAULT_TIMEOUT, **fields: Any) -> LogEvent:
        """Return the next log event with this name and these field values.

        Like other waits, this skips events that do not match.
        """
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

        Plain-text lines are recorded only with log_contract=False. Like other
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
            return self.journal.append(
                "message", "log.event", channel=self.name, direction="inbound", attributes={**event, **extra}
            )
        if not self.log_contract:
            return self.journal.append(
                "message", "log.text", channel=self.name, direction="inbound",
                attributes={"line": line.decode(errors="replace"), **extra},
            )  # fmt: skip
        return self.journal.append(
            "message", "log.invalid", channel=self.name, direction="inbound", body=line, attributes=extra
        )

    def _contract_problem(self) -> str | None:
        """What breaks the log contract so far, or None."""
        invalid = [r for r in self.journal.records(self._start) if r.channel == self.name and r.type == "log.invalid"]
        if not invalid:
            return None
        lines = "\n".join(f"    {(r.body or b'').decode(errors='replace')}" for r in invalid[:20])
        return f"wrote {len(invalid)} log lines that break the contract:\n{lines}"
