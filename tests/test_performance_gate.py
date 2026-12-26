"""The performance gate (scripts/performance.py) sees a message that is lost,
repeated, changed or out of order, and measures percentiles as it says."""

from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

SCRIPT = Path(__file__).parents[1] / "scripts" / "performance.py"
spec = importlib.util.spec_from_file_location("performance_gate", SCRIPT)
assert spec and spec.loader
gate = importlib.util.module_from_spec(spec)
spec.loader.exec_module(gate)

SIZE = 100
SENT = [gate.body(number, SIZE) for number in range(1, 6)]


def test_messages_have_the_size_asked_for_and_differ():
    assert {len(gate.body(1, size)) for size in (64, 100, 1024)} == {64, 100, 1024}
    assert len(set(SENT)) == len(SENT)


@pytest.mark.parametrize(
    "found, expected",
    [
        (SENT, []),
        (SENT[:2] + SENT[3:], ["1 lost"]),
        (SENT[:4], ["1 lost"]),
        ([], ["5 lost"]),
        ([*SENT, SENT[0]], ["1 repeated"]),
        ([*SENT[:3], SENT[4], SENT[3]], ["1 out of order"]),
        ([*SENT[:4], SENT[4][:-1] + b"x"], ["1 lost", "1 changed"]),
        ([*SENT, b"", None, gate.body(6, SIZE)], ["3 changed"]),
    ],
)
def test_what_is_wrong_with_the_recorded_messages(found, expected):
    assert gate.problems(found, len(SENT), SIZE) == expected


def test_a_percentile_is_a_measured_value():
    values = [float(n) for n in range(100, 0, -1)]
    assert [gate.percentile(values, share) for share in (0.5, 0.99, 0.999)] == [50.0, 99.0, 100.0]
    assert gate.percentile([3.0], 0.99) == 3.0


@pytest.mark.parametrize(
    "lost, late, p99, alone, others, status",
    [
        (False, False, 0.010, 0.001, 0.0, 0),
        (False, False, 0.010, 0.001, 0.9, 0),  # fast enough on a busy computer is fast enough
        (False, False, 0.011, 0.001, 0.05, 1),
        (False, True, 0.010, 0.001, 0.05, 1),
        (False, False, 0.011, 0.001, 0.5, 2),
        (False, False, 0.050, 0.011, 0.0, 2),
        (True, False, 0.001, 0.001, 0.0, 1),
        (True, False, 0.050, 0.050, 0.9, 1),  # a busy computer excuses no loss
    ],
)
def test_a_busy_computer_excuses_slowness_but_no_loss(lost, late, p99, alone, others, status):
    assert gate.verdict(lost, late, p99, alone, others)[0] == status
