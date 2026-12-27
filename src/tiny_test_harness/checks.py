"""Checks over the journal: that records happened in order, and in time.

    expect_sequence(journal, [
        step("enrollment request", type="http.request", target="/v1/enroll"),
        step("certificate issued", type="http.response", status=200, within=1),
        step("online", type="mqtt.publish", topic="devices/+/status",
             body={"state": "online"}, within=2),
    ], name="installation", total=5)

Each step is a record selector (see selectors.py) with a label. A body
is read as JSON, or with the step's `codec` in another format. The steps
must match records in this order: each step matches the first record after
the previous step's record. Records in between are allowed. With `within`,
a step must come within that many seconds of the previous step, or of the
start for the first step. With `total`, the last step must come within that
many seconds of the start.

The start is `since` (a record), or else the start of the test function.
Records that are already in the journal count, so a sequence can be checked
while it happens or after it. Each matched step is recorded as a passed check
on its record, so the sequence diagram ticks it.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Any

from . import selectors
from .channel import DEFAULT_TIMEOUT, Codec, Differences, closest
from .journal import ExpectationFailed, Journal, Record, format_timeline

__all__ = ["Step", "expect_sequence", "step"]


@dataclass(frozen=True)
class Step:
    """One step of a sequence, as step() makes it, which also checks the
    selector. `within` is in seconds."""

    label: str
    selector: dict[str, Any] = field(default_factory=dict)
    within: float | None = None
    codec: Codec | None = None


def step(label: str, *, within: float | None = None, codec: Codec | None = None, **selector: Any) -> Step:
    """A step of a sequence: a label, a record selector, and an optional time
    limit. `codec` reads the selector's `body` in another format than JSON."""
    if codec is not None and "body" not in selector:
        raise ValueError("codec reads the body, so the step needs one to compare")
    return Step(label, selectors.check(selector), within, codec)


def expect_sequence(
    journal: Journal,
    steps: list[Step],
    *,
    name: str = "sequence",
    since: Record | None = None,
    total: float | None = None,
    timeout: float = DEFAULT_TIMEOUT,
) -> list[Record]:
    """Wait until the steps have happened in order, within their limits.

    Steps without `within` wait up to `timeout` seconds each, measured from
    when the wait for that step begins. Returns the matched records.
    """
    if not steps:
        raise ValueError("give at least one step")
    origin = since if since is not None else _test_start(journal)
    after = origin.seq if origin else 0
    start_time = origin.mono_time if origin else time.monotonic()
    found: list[Record] = []

    for index, s in enumerate(steps, 1):
        previous = found[-1].mono_time if found else start_time
        limits = []
        if s.within is not None:
            limits.append((previous + s.within, f"{s.within:g} s of {_after(found, steps)}"))
        if total is not None:
            limits.append((start_time + total, f"{total:g} s of the start (total)"))
        deadline, limit_text = min(limits) if limits else (time.monotonic() + timeout, None)

        def wanted(r: Record, s: Step = s) -> bool:
            return r.kind != "result" and selectors.matches(r, s.selector, s.codec)

        def compared(r: Record, s: Step = s) -> Differences | None:
            return selectors._compare(r, s.selector, s.codec)

        began = time.monotonic()
        record = journal.wait(
            wanted,
            after=after,
            timeout=max(0.0, deadline - time.monotonic()),
        )
        late = record is not None and limits and record.mono_time > deadline
        if record is None or late:
            if record is None and not limits:
                problem = f"did not happen within {timeout:g} s"
            elif record is None:
                problem = f"did not happen within {limit_text}"
            else:
                problem = (f"came {record.mono_time - previous:.3f} s after "
                           f"{_after(found, steps)}, but the limit is {limit_text} (#{record.seq})")  # fmt: skip
            near = "" if record else closest(
                journal, journal.records(origin.seq if origin else 0),
                compared,
                after=after, began=began, before=f"it matches, but came before {_after(found, steps)}",
            )  # fmt: skip
            _record(journal, False, name, index, steps, problem, record, previous, s)
            raise ExpectationFailed(
                f"{name}: step {index} of {len(steps)}, {s.label!r}, {problem}\n"
                f"{_progress(found, steps, start_time)}{near}\n"
                f"Latest records:\n{format_timeline(journal.records()[-20:])}"
            )
        _record(journal, True, name, index, steps, None, record, previous, s)
        found.append(record)
        after = record.seq
    return found


def _test_start(journal: Journal) -> Record | None:
    for r in reversed(journal.records()):
        if r.type == "test.call_started":
            return r
    return None


def _after(found: list[Record], steps: list[Step]) -> str:
    return f"step {len(found)} ({steps[len(found) - 1].label})" if found else "the start"


def _progress(found: list[Record], steps: list[Step], start_time: float) -> str:
    lines = []
    previous = start_time
    for i, s in enumerate(steps):
        if i < len(found):
            r = found[i]
            lines.append(f"  ✓ {i + 1}. {s.label:<30} #{r.seq:<5} +{r.mono_time - previous:.3f} s")
            previous = r.mono_time
        else:
            mark = "✗" if i == len(found) else " "
            limit = f" (within {s.within:g} s)" if s.within is not None else ""
            lines.append(f"  {mark} {i + 1}. {s.label}{limit}: {selectors.describe(s.selector)}")
    return "\n".join(lines)


def _record(
    journal: Journal,
    passed: bool,
    name: str,
    index: int,
    steps: list[Step],
    problem: str | None,
    record: Record | None,
    previous: float,
    s: Step,
) -> Record:
    expected = f"{name}, step {index}/{len(steps)}: {s.label}"
    if s.within is not None:
        expected += f" within {s.within:g} s"
    attributes: dict[str, Any] = {
        "expected": expected,
        "sequence": {
            "name": name,
            "step": index,
            "of": len(steps),
            "label": s.label,
            "selector": selectors.storable(s.selector),
            "within": s.within,
            "elapsed": round(record.mono_time - previous, 6) if record else None,
        },
    }
    if problem:
        attributes["problem"] = problem
    return journal.append(
        "result",
        "expect.passed" if passed else "expect.failed",
        channel=record.channel if record else None,
        attributes=attributes,
        related_to=record.seq if record else None,
    )
