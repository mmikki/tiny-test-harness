"""Behaviour shared by all channels."""

from __future__ import annotations

import difflib
import json
import time
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from typing import Any, ClassVar

from .journal import ExpectationFailed, Inconclusive, Journal, Record, format_timeline

#: How many seconds a wait lasts, unless the test gives its own `timeout`.
DEFAULT_TIMEOUT = 5.0

# How a record differs from what was expected: each field that differs, with
# the expected value and the record's own. Empty if the record matches, and
# None if it is something else altogether.
Differences = dict[str, tuple[Any, Any]]
Compare = Callable[[Record], Differences | None]
CLOSEST = 3  # how many records a failure shows as the closest


@dataclass(frozen=True)
class Codec:
    """A payload format other than JSON, such as CBOR, given to the calls that
    send or read a payload (CH-4):

        CBOR = Codec("CBOR", cbor2.dumps, cbor2.loads, content_type="application/cbor")

    `encode` turns a value into bytes, and `decode` bytes into a value, or
    raises any exception if it can't. For the body of a sequence's step,
    `decode` must return a dictionary. HTTP answers get `content_type`,
    unless the test sets another.

    The journal keeps the bytes, with secrets replaced by a marker of another
    length. In a binary format, a received MQTT message or a file that held
    a secret may therefore not decode.
    """

    name: str
    encode: Callable[[Any], bytes]
    decode: Callable[[bytes], Any]
    content_type: str | None = None


def encoded(data: Any, codec: Codec | None) -> bytes:
    """What to send for `data`: what the codec makes of it, or else bytes as
    they are, text as UTF-8, and anything else as JSON."""
    if codec is not None:
        made = codec.encode(data)
        if not isinstance(made, bytes):
            raise TypeError(f"the {codec.name} codec's encode() returned {type(made).__name__}, not bytes")
        return made
    if isinstance(data, str):
        return data.encode()
    return data if isinstance(data, bytes) else json.dumps(data).encode()


def decoded(data: bytes, codec: Codec, what: str) -> Any:
    """What the codec reads from `data`. If it can't, the test fails, and
    `what` says where the data came from."""
    try:
        return codec.decode(data)
    except Exception as error:
        raise ExpectationFailed(f"{what} is not valid {codec.name}: {error or repr(error)}") from error


class _Missing:
    def __repr__(self) -> str:
        return "no such field"


MISSING = _Missing()


def differences(wanted: Mapping[str, Any], have: Mapping[str, Any]) -> Differences:
    """The wanted fields that `have` lacks, or has with another value."""
    return {k: (want, have.get(k, MISSING)) for k, want in wanted.items() if have.get(k) != want}


def similar(a: object, b: object) -> bool:
    """Whether two names are so alike that one may be a mistake for the other."""
    return difflib.SequenceMatcher(None, str(a), str(b)).ratio() >= 0.8


def compare_line(containing: str) -> Compare:
    """A text line is close if it has the text in other letters, big or small."""

    def compare(r: Record) -> Differences | None:
        line = r.attributes["line"] if r.type == "log.text" else ""
        if containing in line:
            return {} if r.type == "log.text" else None
        return {"line": (containing, line)} if containing.lower() in line.lower() else None

    return compare


def closest(
    journal: Journal, records: Iterable[Record], compare: Compare, *, after: int, began: float,
    before: str, late: str | None = "it matches, but came too late",
) -> str:  # fmt: skip
    """The records that came closest to an expectation, as text for its
    failure, or "" if none came close (EXP-6).

    Those after `after` that differ in the fewest fields come first, and the
    latest of those that differ alike stands for them all. A record that
    matches, but isn't after `after`, is shown with `before`, which says why it
    doesn't count. `began` is when the wait began.
    """
    near: dict[str, tuple[int, Record, list[str]]] = {}
    earlier: Record | None = None
    for r in records:
        differing = compare(r) if r.kind != "result" else None
        if differing is None:
            continue
        if r.seq <= after:
            earlier = earlier if differing else r
        elif differing or late:
            # The journal removes secrets from records, not from what a test expects.
            notes = [
                f"{name}: expected {_short(journal._scrub_value(want, set()))}, got {_short(got)}"
                for name, (want, got) in differing.items()
            ] or [str(late)]
            near[repr(notes)] = (len(differing), r, notes)
    found = sorted(near.values(), key=lambda entry: (entry[0], -entry[1].seq))[:CLOSEST]
    if earlier:
        found.append((0, earlier, [before]))
    if not found:
        return ""
    lines = []
    for _, r, notes in found:
        elapsed = r.mono_time - began
        when = f"{abs(elapsed):.3f} s {'after' if elapsed >= 0 else 'before'} the wait began"
        lines += [f"  #{r.seq} {r.type}, {when}", *(f"      {note}" for note in notes)]
    return "\nClosest records:\n" + "\n".join(lines)


def _short(value: Any) -> str:
    text = repr(value)
    return text if len(text) <= 80 else text[:77] + "..."


class Channel:
    """Base class for anything the harness serves, watches or controls.

    Each kind of wait has its own position in the journal. A wait returns the
    first matching record after that position, then moves the position to it.
    Records that the wait skips stay in the journal, but this kind of wait will
    not return them later. Waits never remove records.

    Each kind of channel says what a test can do with it (CH-2): `can_send`
    data to the DUT, and `can_receive` what comes from it. Sending on one that
    only receives raises RuntimeError.
    """

    can_send: ClassVar[bool] = False
    can_receive: ClassVar[bool] = True

    def __init__(self, journal: Journal, name: str):
        self.journal = journal
        """Where the channel's records go."""
        self.name = name
        """The channel's name, which its records have as `channel`."""
        self._start = journal.last_seq
        self._positions: dict[str, int] = {}

    def _next(
        self,
        position: str,
        what: str,
        match: Callable[[Record], bool],
        timeout: float,
        compare: Compare | None = None,
    ) -> Record:
        """Wait for the next matching record on this channel.

        The time limit starts at this call. If it runs out, `compare` finds the
        records that came closest.
        """
        began = time.monotonic()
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
            near = self._closest(position, compare, began)
            raise ExpectationFailed(
                f"{self.name}: no sign of {what} within {timeout:g} s{note}{near}\nLatest records:\n{timeline}"
            )
        self._positions[position] = record.seq
        return record

    def _all(
        self,
        position: str,
        what: dict[str, Callable[[Record], bool]],
        timeout: float,
        compare: Mapping[str, Compare],
    ) -> dict[str, Record]:
        """Wait until each matcher in `what` has matched a record, in any order.

        Each record satisfies at most one matcher. The position moves to the
        last record used, and the time limit applies to the whole wait.
        """
        began = time.monotonic()
        deadline = began + timeout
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
                near = "".join(
                    text.replace("Closest records", f"Closest to {k}", 1)
                    for k in missing
                    if (text := self._closest(position, compare[k], began))
                )
                raise ExpectationFailed(
                    f"{self.name}: no sign of {', '.join(missing)} within {timeout:g} s "
                    f"(found {len(found)} of {len(what)}){near}\nLatest records:\n{timeline}"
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

    def _closest(self, position: str, compare: Compare | None, began: float) -> str:
        """The records on this channel that came closest to what a wait expected."""
        if compare is None:
            return ""
        return closest(
            self.journal,
            [r for r in self.journal.records(self._start) if r.channel == self.name],
            compare,
            after=self._positions.get(position, self._start),
            began=began,
            before="it matches, but an earlier wait returned it or went past it",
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
