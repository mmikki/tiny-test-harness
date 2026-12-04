"""Stage 1 connection scenarios T6 and T7 (docs/reference-app.md, section 6)."""

from __future__ import annotations

import pytest

from .helpers import DEVICE_ID, name, write_readings


@pytest.mark.parametrize("broker_cert", ["untrusted", "wrong-host"], indirect=True)
def test_t6_gateway_refuses_a_bad_broker_certificate(broker_cert, gateway, cloud, spool):
    gateway.start()
    write_readings(spool, range(1, 4))

    failure = gateway.wait_for_log("mqtt_connect_failed")
    assert failure["reason"].startswith("certificate verification failed"), failure["reason"]
    cloud.expect_no_publish(f"devices/{DEVICE_ID}/#", duration=2.0)
    assert spool.names() == [name(i) for i in range(1, 4)]


def test_t7_retry_delays_grow_stay_within_limits_and_vary(gateway, link):
    base, maximum = 0.05, 0.8
    link.refuse_connections()
    gateway.start(backoff_base=base, backoff_max=maximum)
    failures = [gateway.wait_for_log("mqtt_connect_failed") for _ in range(10)]
    link.wait_for_attempt()  # the attempt after the last failure
    attempts = link.attempts()[:11]

    assert [f["attempt"] for f in failures] == list(range(10))
    caps = [min(maximum, base * 2 ** f["attempt"]) for f in failures]
    delays = [f["delay"] for f in failures]
    for attempt, (delay, cap) in enumerate(zip(delays, caps)):
        assert 0 <= delay <= cap + 0.001, f"attempt {attempt}: delay {delay} is over {cap}"

    # The proxy measures the actual delays, so the logs cannot hide them.
    gaps = [b.mono_time - a.mono_time for a, b in zip(attempts, attempts[1:])]
    for attempt, (gap, delay) in enumerate(zip(gaps, delays)):
        assert delay - 0.01 <= gap <= delay + 0.25, (
            f"attempt {attempt}: logged a delay of {delay} s, but waited {gap:.3f} s"
        )

    ratios = [delay / cap for delay, cap in zip(delays, caps)]
    assert min(ratios) < 0.9 and len({round(r, 2) for r in ratios}) > 1, (
        f"delays do not vary: {delays}"
    )
    assert any(d > base * 2 for d in delays[3:]), f"delays do not grow: {delays}"

    # After a successful connection, delays start again from the base.
    link.accept_connections()
    gateway.wait_for_log("mqtt_connected")
    link.refuse_connections()
    link.drop_connections()
    gateway.wait_for_log("mqtt_disconnected")
    assert gateway.wait_for_log("mqtt_connect_failed")["attempt"] == 0
