"""T1 and T3 without the harness, for comparison (docs/history/evaluation.md)."""

from __future__ import annotations

import json
import os
import signal
import time
from pathlib import Path

from .conftest import STATUS, TELEMETRY


def write_reading(spool: Path, i: int) -> None:
    reading = {"sensor": "temp1", "time": f"2026-12-03T10:{i // 60:02}:{i % 60:02}Z", "value": float(i)}
    temporary = spool / f".r-{i:03}.json.tmp"
    temporary.write_text(json.dumps(reading))
    temporary.replace(spool / f"r-{i:03}.json")


def values(message) -> list[int]:
    return [int(r["value"]) for r in json.loads(message.payload)["readings"]]


def collect(subscriber, wanted: set[int]) -> list:
    batches, missing = [], set(wanted)
    while missing:
        batch = subscriber.next(TELEMETRY)
        batches.append(batch)
        missing -= set(values(batch))
    return batches


def wait_until_gone(spool: Path, numbers, timeout: float = 5) -> None:
    deadline = time.monotonic() + timeout
    while any((spool / f"r-{i:03}.json").exists() for i in numbers):
        assert time.monotonic() < deadline, "readings were not deleted"
        time.sleep(0.02)


def test_t1_plain(gateway, subscriber, broker, spool_dir):
    gateway.start()
    subscriber.next(STATUS)
    for i in range(1, 26):
        write_reading(spool_dir, i)
    batches = collect(subscriber, set(range(1, 26)))
    assert all(len(values(b)) <= 10 for b in batches)
    assert [i for b in batches for i in values(b)] == list(range(1, 26))
    wait_until_gone(spool_dir, range(1, 26))

    # Freeze the broker: the gateway can send, but gets no acknowledgement.
    os.kill(broker.process.pid, signal.SIGSTOP)
    try:
        for i in range(26, 29):
            write_reading(spool_dir, i)
        time.sleep(1.5)  # longer than batch_interval, so the batch has been sent
        assert all((spool_dir / f"r-{i:03}.json").exists() for i in range(26, 29))
    finally:
        os.kill(broker.process.pid, signal.SIGCONT)
    assert values(subscriber.next(TELEMETRY)) == [26, 27, 28]
    wait_until_gone(spool_dir, range(26, 29))


def test_t3_plain(gateway, subscriber, broker, spool_dir):
    gateway.start()
    subscriber.next(STATUS)

    broker.stop()
    gateway.wait_for_event("mqtt_connect_failed")
    for i in range(1, 6):
        write_reading(spool_dir, i)
    time.sleep(0.5)
    assert all((spool_dir / f"r-{i:03}.json").exists() for i in range(1, 6))

    broker.start()
    batches = collect(subscriber, set(range(1, 6)))
    by_id: dict[str, list[int]] = {}
    for batch in batches:
        batch_id = json.loads(batch.payload)["batch_id"]
        assert by_id.setdefault(batch_id, values(batch)) == values(batch)
    seen = [i for numbers in by_id.values() for i in numbers]
    assert sorted(seen) == list(range(1, 6)), f"lost or duplicated readings: {seen}"
    wait_until_gone(spool_dir, range(1, 6))
