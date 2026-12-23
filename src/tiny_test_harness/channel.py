"""Behaviour shared by all channels."""

from __future__ import annotations

import time
from collections.abc import Callable

from .journal import ExpectationFailed, Inconclusive, Journal, Record, format_timeline

DEFAULT_TIMEOUT = 5.0


class Channel:
    """Base class for anything the harness serves, watches or controls.

    Each kind of wait has its own position in the journal. A wait returns the
    first matching record after that position, then moves the position to it.
    Records that the wait skips stay in the journal, but this kind of wait will
    not return them later. Waits never remove records.
    """

    def __init__(self, journal: Journal, name: str):
        self.journal = journal
        self.name = name
        self._start = journal.last_seq
        self._positions: dict[str, int] = {}

    def _next(
        self,
        position: str,
        what: str,
        match: Callable[[Record], bool],
        timeout: float,
    ) -> Record:
        """Wait for the next matching record on this channel.

        The time limit starts at this call.
        """
        record = self.journal.wait(
            lambda r: r.channel == self.name and r.kind != "result" and match(r),
            after=self._positions.get(position, self._start),
            timeout=timeout,
        )
        if record is None:
            self._result(False, what, None)
            timeline = format_timeline(self.journal.records()[-20:])
            missed, _ = self._missed(position, self._positions.get(position, self._start))
            note = f"\nIt may have been missed: {missed}" if missed else ""
            raise ExpectationFailed(
                f"{self.name}: no sign of {what} within {timeout:g} s{note}\nLatest records:\n{timeline}"
            )
        self._positions[position] = record.seq
        return record

    def _all(
        self,
        position: str,
        what: dict[str, Callable[[Record], bool]],
        timeout: float,
    ) -> dict[str, Record]:
        """Wait until each matcher in `what` has matched a record, in any order.

        Each record satisfies at most one matcher. The position moves to the
        last record used, and the time limit applies to the whole wait.
        """
        deadline = time.monotonic() + timeout
        after = self._positions.get(position, self._start)
        found: dict[str, Record] = {}

        def unmatched(r: Record) -> str | None:
            return next((k for k, m in what.items() if k not in found and m(r)), None)

        while len(found) < len(what):
            record = self.journal.wait(
                lambda r: r.channel == self.name and r.kind != "result" and unmatched(r) is not None,
                after=after,
                timeout=max(0.0, deadline - time.monotonic()),
            )
            if record is None:
                missing = [k for k in what if k not in found]
                self._result(False, f"all of {missing}", None)
                timeline = format_timeline(self.journal.records()[-20:])
                raise ExpectationFailed(
                    f"{self.name}: no sign of {', '.join(missing)} within {timeout:g} s "
                    f"(found {len(found)} of {len(what)})\nLatest records:\n{timeline}"
                )
            key = unmatched(record)
            assert key is not None  # the wait matched only records that some matcher wants
            found[key] = record
            after = record.seq
        self._positions[position] = max(self._positions.get(position, self._start), *(r.seq for r in found.values()))
        return found

    def _absent(
        self,
        position: str,
        what: str,
        match: Callable[[Record], bool],
        duration: float,
    ) -> Record:
        """Fail if a matching record appears on this channel within `duration`.

        Records after the position of `position` waits count too, so a record
        that arrived before this call, but has not been waited for, fails it.
        The position does not move. Inconclusive if the channel knows that it
        missed something in that time. Returns the result's record.
        """
        after = self._positions.get(position, self._start)
        record = self.journal.wait(
            lambda r: r.channel == self.name and r.kind != "result" and match(r),
            after=after,
            timeout=duration,
        )
        if record is None:
            missed, evidence = self._missed(position, after)
            if missed:
                self._unsettled(what, missed, evidence)
                raise Inconclusive(
                    f"{self.name}: expected {what} for {duration:g} s, and saw none, but may have missed one: {missed}"
                )
            return self._result(True, what, None)
        self._result(False, what, record)
        timeline = format_timeline(self.journal.records()[-20:])
        raise ExpectationFailed(
            f"{self.name}: expected {what} for {duration:g} s, but got #{record.seq} "
            f"{record.type}\nLatest records:\n{timeline}"
        )

    def _missed(self, position: str, after: int, before: int | None = None) -> tuple[str, Record | None]:
        """What this channel knows it missed between two records, for this kind
        of wait, and the record that shows it. ("", None) if nothing is known."""
        return "", None

    def _unsettled(self, what: str, problem: str, evidence: Record | None) -> Record:
        """Record a check that is inconclusive."""
        return self.journal.append(
            "result", "expect.inconclusive", channel=self.name, attributes={"expected": what, "problem": problem},
            related_to=evidence.seq if evidence else None,
        )  # fmt: skip

    def _result(self, passed: bool, what: str, evidence: Record | None) -> Record:
        return self.journal.append(
            "result",
            "expect.passed" if passed else "expect.failed",
            channel=self.name,
            attributes={"expected": what},
            related_to=evidence.seq if evidence else None,
        )
