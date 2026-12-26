"""The performance gate (scripts/performance.py) sees a message that is lost,
repeated, changed or out of order, and measures percentiles as it says."""

from __future__ import annotations

import importlib.util
import sqlite3
import sys
from contextlib import closing
from pathlib import Path

import pytest

from tiny_test_harness import Journal

SCRIPT = Path(__file__).parents[1] / "scripts" / "performance.py"
spec = importlib.util.spec_from_file_location("performance_gate", SCRIPT)
assert spec and spec.loader
gate = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = gate  # its dataclass looks itself up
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


def recorded(tmp_path, numbers, answers=None) -> list[str]:
    """What http_problems() finds, for requests on two connections in turn."""
    journal = Journal(tmp_path / "http.db")
    for i, number in enumerate(numbers):
        request = journal.append(
            "message", "http.request", connection_id=f"http-{i % 2}", direction="inbound", body=gate.body(number, SIZE)
        )
        for answer in (answers or {}).get(number, [gate.answer_to(number)]):
            journal.append(
                "message", "http.response", direction="outbound", related_to=request.seq,
                attributes={"status": 200}, body=answer,
            )  # fmt: skip
    journal.close()
    with closing(sqlite3.connect(tmp_path / "http.db")) as db:
        return gate.http_problems(db, 5, SIZE)


@pytest.mark.parametrize(
    "numbers, answers, expected",
    [
        ([1, 2, 3, 4, 5], {}, []),
        ([2, 1, 4, 3, 5], {}, []),  # different connections may overtake each other
        ([3, 2, 1, 4, 5], {}, ["1 requests out of order on their connection"]),
        ([1, 2, 3, 4], {}, ["1 lost requests", "1 answers lost"]),
        ([1, 2, 3, 4, 5], {2: []}, ["1 answers lost"]),
        ([1, 2, 3, 4, 5], {2: [gate.answer_to(3)]}, ["1 answers changed, repeated or to no request", "1 answers lost"]),
        ([1, 2, 3, 4, 5], {2: [gate.answer_to(2)] * 2}, ["1 answers changed, repeated or to no request"]),
    ],
)
def test_what_is_wrong_with_the_recorded_requests_and_answers(tmp_path, numbers, answers, expected):
    assert recorded(tmp_path, numbers, answers) == expected


def test_an_answer_counts_once_all_of_it_has_come():
    answer = b"HTTP/1.1 200 \r\ncontent-length: 4\r\n\r\nabcd"
    assert [gate.whole(answer[:n]) for n in (10, 30, len(answer) - 1)] == [None] * 3
    assert gate.whole(answer) == b"abcd"
    with pytest.raises(ConnectionError, match="expected 200"):
        gate.whole(b"HTTP/1.1 500 \r\nContent-Length: 0\r\n\r\n")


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
