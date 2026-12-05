"""Status scenario T5, and T19 for invalid settings (docs/reference-app.md, section 6)."""

from __future__ import annotations

import pytest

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


@pytest.mark.parametrize(
    "settings",
    [{"batch_interval": -1}, {"colour": "red"}, b"[1, 2]", b"{not json"],
    ids=["negative", "unknown-setting", "not-an-object", "not-json"],
)
def test_t19_invalid_settings_stop_the_gateway_at_start(gateway, cloud, state, settings):
    state.write("config.json", settings)
    gateway.start()
    gateway.wait_for_exit(code=2)
    logged = gateway.wait_for_log("config_invalid")
    assert "config.json" in logged["reason"], logged
    cloud.expect_no_publish(STATUS, duration=0.3)
