"""Stage 1 status scenario T5 (docs/reference-app.md, section 6)."""

from __future__ import annotations

from tiny_test_harness.mqtt import MqttClient

from .helpers import STATUS


def test_t5_status_is_retained_and_offline_is_announced(
    journal, gateway, cloud, broker, cloud_context
):
    gateway.start()
    online = cloud.wait_for_publish(STATUS)
    assert online.json()["state"] == "online"
    assert online.retain, "the status was published without the retain flag"

    # A client that subscribes later gets the stored status.
    with MqttClient(
        journal, "localhost", broker.port, name="late", subscribe=[STATUS],
        ssl_context=cloud_context,
    ) as late:  # fmt: skip
        assert late.wait_for_publish(STATUS).json()["state"] == "online"

    # A crash: the broker publishes the will.
    gateway.kill()
    will = cloud.wait_for_publish(STATUS)
    assert will.json() == {"state": "offline"}
    assert will.retain

    # A clean stop: the gateway says it is going offline itself.
    gateway.start()
    assert cloud.wait_for_publish(STATUS).json()["state"] == "online"
    assert gateway.stop().code == 0
    gateway.wait_for_log("stopping")
    offline = cloud.wait_for_publish(STATUS)
    assert offline.json() == {"state": "offline"}
    assert offline.retain
