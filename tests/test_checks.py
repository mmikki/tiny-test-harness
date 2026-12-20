"""Tests of expect_sequence(): order, time limits, and what it records."""

from __future__ import annotations

import threading
import time

import pytest

from tiny_test_harness import ExpectationFailed, Journal, expect_sequence, step


def log(journal, event, **attributes):
    return journal.append("message", "log.event", channel="dut", direction="inbound",
                          attributes={"event": event, **attributes})  # fmt: skip


def later(seconds, action):
    timer = threading.Timer(seconds, action)
    timer.start()
    return timer


STEPS = [
    step("enrolled", type="log.event", event="enrolled"),
    step("connected", type="log.event", event="connected", within=1),
    step("online", type="log.event", event="online", within=1),
]


def test_steps_in_order_pass_and_are_recorded_on_their_records(journal):
    start = journal.last_seq
    records = [log(journal, e) for e in ("enrolled", "noise", "connected", "online")]
    found = expect_sequence(journal, STEPS, name="installation")
    assert found == [records[0], records[2], records[3]]
    checks = [r for r in journal.records(start) if r.type == "expect.passed" and "sequence" in r.attributes]
    assert [c.related_to for c in checks] == [r.seq for r in found]
    assert checks[1].attributes["expected"] == "installation, step 2/3: connected within 1 s"


def test_waits_for_steps_that_have_not_happened_yet(journal):
    log(journal, "enrolled")
    timers = [later(0.1, lambda: log(journal, "connected")), later(0.2, lambda: log(journal, "online"))]
    expect_sequence(journal, STEPS)
    for timer in timers:
        timer.join()


@pytest.mark.skip(reason="the deliberate test of the evidence pack; never merged")
def test_wrong_order_fails(journal):
    for event in ("enrolled", "online", "connected"):
        log(journal, event)
    with pytest.raises(ExpectationFailed, match=r"step 3 of 3, 'online', did not happen within 1 s"):
        expect_sequence(journal, STEPS)
    failed = [r for r in journal.records() if r.type == "expect.failed"]
    assert failed[-1].attributes["sequence"]["step"] == 3


def test_a_late_step_fails_even_if_it_already_happened(journal):
    log(journal, "enrolled")
    log(journal, "connected")
    time.sleep(0.25)
    late = log(journal, "online")
    steps = [*STEPS[:2], step("online", type="log.event", event="online", within=0.2)]
    with pytest.raises(ExpectationFailed, match=r"came 0\.2\d\d s after step 2 \(connected\)"):
        expect_sequence(journal, steps)
    failed = [r for r in journal.records() if r.type == "expect.failed"]
    assert failed[-1].related_to == late.seq


def test_total_limit_applies_from_the_start(journal):
    start = log(journal, "button pressed")
    log(journal, "enrolled")
    time.sleep(0.15)
    log(journal, "connected")
    with pytest.raises(ExpectationFailed, match=r"limit is 0\.1 s of the start \(total\)"):
        expect_sequence(journal, STEPS[:2], since=start, total=0.1)


def test_without_pytest_a_sequence_starts_at_the_beginning_of_the_journal(tmp_path):
    # Outside a test there is no test start, so earlier records count, and
    # steps without limits use the timeout.
    journal = Journal(tmp_path / "plain.db")
    log(journal, "enrolled")
    steps = [step("enrolled", type="log.event", event="enrolled"), step("online", type="log.event", event="online")]
    with pytest.raises(ExpectationFailed, match=r"step 2 of 2, 'online', did not happen within 0\.1 s"):
        expect_sequence(journal, steps, timeout=0.1)
    with pytest.raises(ValueError, match="at least one step"):
        expect_sequence(journal, [])
    journal.close()


def test_unknown_selector_keys_are_rejected():
    with pytest.raises(ValueError, match="unknown selector keys"):
        step("typo", tpye="log.event")
