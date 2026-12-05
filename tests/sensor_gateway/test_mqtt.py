"""MQTT protocol scenarios T22 to T29 (docs/reference-app.md, section 6).

These tests see the gateway's MQTT packets through the MQTT proxy
(`mqtt_proxy` in conftest.py), which ends TLS in front of the broker. They
answer for the broker where a real broker can't easily be made to: refusing
a connection, refusing or losing a SUBACK, or sending packets unprompted.
"""

from __future__ import annotations

import itertools

from tiny_test_harness.mqtt_codec import Packet

from .conftest import TEST_CONFIG
from .helpers import (
    COMMANDS,
    DEVICE_ID,
    STATUS,
    collect_batches,
    send_command,
    wait_for_reply,
    wait_until_online,
    write_readings,
)  # fmt: skip

NOT_AUTHORIZED = 0x87


def test_t22_gateway_mqtt_session_as_seen_in_its_packets(gateway, mqtt_proxy, cloud):
    gateway.start()
    connect = mqtt_proxy.wait_for_packet("CONNECT", sender="client")
    assert (connect["protocol_level"], connect["client_id"]) == (5, DEVICE_ID)
    assert connect["keep_alive"] == TEST_CONFIG["keepalive"]
    assert connect["clean_start"] is True
    assert connect["will"] == {
        "topic": STATUS, "payload": '{"state": "offline"}', "qos": 1, "retain": True, "properties": {},
    }  # fmt: skip
    assert mqtt_proxy.wait_for_packet("CONNACK", sender="server")["reason_code"] == 0

    subscribe = mqtt_proxy.wait_for_packet("SUBSCRIBE", sender="client")
    assert [(s["topic_filter"], s["qos"]) for s in subscribe["subscriptions"]] == [(COMMANDS, 1)]
    assert mqtt_proxy.wait_for_packet("SUBACK", sender="server")["reason_codes"] == [1]

    online = mqtt_proxy.wait_for_packet("PUBLISH", sender="client", where={"topic": STATUS})
    assert (online["qos"], online["retain"]) == (1, True)
    assert mqtt_proxy.wait_for_packet("PUBACK", sender="server")["packet_id"] == online["packet_id"]
    assert wait_until_online(cloud)["commands"] == "available"
    assert [p.violations for p in mqtt_proxy.packets() if p.violations] == []


def refuse_first_connect(gateway, mqtt_proxy):
    rule = mqtt_proxy.intercept("CONNECT")
    gateway.start()
    rule.wait().answer(Packet("CONNACK", {"session_present": False, "reason_code": NOT_AUTHORIZED}))
    return gateway.wait_for_log("mqtt_connect_failed")


def test_t23_refused_connection_is_retried(gateway, mqtt_proxy, cloud):
    refuse_first_connect(gateway, mqtt_proxy)
    wait_until_online(cloud)  # the next attempt is not intercepted
    assert len(mqtt_proxy.packets("CONNECT")) == 2


def test_t23_refusal_reason_is_logged(gateway, mqtt_proxy):
    failure = refuse_first_connect(gateway, mqtt_proxy)
    assert "Not authorized" in failure["reason"], failure["reason"]


def refuse(rule, code: int = NOT_AUTHORIZED) -> None:
    """Answer the next intercepted SUBACK with a refusal instead."""
    held = rule.wait()
    held.replace(Packet("SUBACK", {"packet_id": held.fields["packet_id"], "reason_codes": [code]}))


def wait_for_status(cloud, **expected) -> dict:
    """Wait for a status whose fields include `expected`."""
    while True:
        status = cloud.wait_for_publish(STATUS).json()
        if all(status.get(k) == v for k, v in expected.items()):
            return status


def test_t24_refused_subscription_is_retried_while_telemetry_continues(gateway, mqtt_proxy, cloud, spool):
    write_readings(spool, range(1, 11))  # a full batch, sent as soon as the gateway is online
    rule = mqtt_proxy.intercept("SUBACK", count=2)
    gateway.start()
    refuse(rule)
    failure = gateway.wait_for_log("subscription_failed")
    assert (failure["level"], failure["reason"], failure["attempt"]) == ("warning", "Not authorized", 0)
    assert 0 <= failure["delay"] <= TEST_CONFIG["backoff_base"]
    assert wait_for_status(cloud, state="online")["commands"] == "unavailable"

    # Hold the retry's SUBACK: telemetry still reaches the cloud meanwhile.
    held = rule.wait()
    assert len(collect_batches(cloud, range(1, 11))) == 1
    held.forward()
    assert gateway.wait_for_log("subscribed")["attempt"] == 1
    wait_for_status(cloud, state="online", commands="available")
    send_command(cloud, "c-1", "get_diagnostics")
    assert wait_for_reply(cloud, "c-1")["status"] == "done"
    assert len(mqtt_proxy.packets("CONNECT")) == 1  # all on one connection


def test_t25_after_six_failures_the_gateway_reconnects(gateway, mqtt_proxy, cloud):
    attempts = 6  # subscribe_attempts, by default
    rule = mqtt_proxy.intercept("SUBACK", count=attempts)
    gateway.start()
    for _ in range(attempts):
        refuse(rule)
    failures = [gateway.wait_for_log("subscription_failed") for _ in range(attempts)]
    assert [f["attempt"] for f in failures] == list(range(attempts))
    assert [f["level"] for f in failures] == ["warning"] * (attempts - 1) + ["error"]
    assert failures[-1]["action"] == "reconnect"

    # The retries wait as logged, measured from the SUBSCRIBE packets.
    subscribes = mqtt_proxy.packets("SUBSCRIBE")[:attempts]
    gaps = [b.record.mono_time - a.record.mono_time for a, b in itertools.pairwise(subscribes)]
    # The last failure has no retry after it, so there is one gap fewer.
    for attempt, (gap, failure) in enumerate(zip(gaps, failures, strict=False)):
        cap = min(TEST_CONFIG["backoff_max"], TEST_CONFIG["backoff_base"] * 2**attempt)
        assert failure["delay"] <= cap
        assert failure["delay"] - 0.01 <= gap <= failure["delay"] + 0.3, (attempt, gap, failure["delay"])

    # It disconnects so that the broker publishes its will, then reconnects.
    disconnect = mqtt_proxy.wait_for_packet("DISCONNECT", sender="client")
    assert disconnect["reason_code"] == 0x04  # Disconnect with Will Message
    wait_for_status(cloud, state="offline")
    assert "6 times" in gateway.wait_for_log("mqtt_disconnected")["reason"]
    assert gateway.wait_for_log("subscribed")["attempt"] == 0  # on the new connection
    wait_for_status(cloud, state="online", commands="available")
    assert len(mqtt_proxy.packets("CONNECT")) == 2


def test_t26_a_lost_suback_counts_as_a_failure(gateway, mqtt_proxy, cloud):
    rule = mqtt_proxy.intercept("SUBACK")
    gateway.start()
    rule.wait().drop()
    failure = gateway.wait_for_log("subscription_failed", timeout=TEST_CONFIG["connect_timeout"] + 2)
    assert failure["reason"] == f"no SUBACK within {TEST_CONFIG['connect_timeout']:g} s"
    assert gateway.wait_for_log("subscribed")["attempt"] == 1
    wait_for_status(cloud, state="online", commands="available")
    first, retry = mqtt_proxy.packets("SUBSCRIBE")  # one lost SUBACK, one granted
    waited = failure.record.mono_time - first.record.mono_time
    assert TEST_CONFIG["connect_timeout"] <= waited <= TEST_CONFIG["connect_timeout"] + 0.5
    assert retry.record.mono_time - failure.record.mono_time <= failure["delay"] + 0.3


def test_t27_server_shutdown_is_followed_by_a_reconnect(gateway, mqtt_proxy, cloud):
    gateway.start()
    wait_for_status(cloud, state="online", commands="available")
    mqtt_proxy.inject(Packet("DISCONNECT", {"reason_code": 0x8B}))  # Server shutting down
    lost = gateway.wait_for_log("mqtt_disconnected")
    assert "Server shutting down" in lost["reason"], lost["reason"]
    assert 0 <= lost["delay"] <= TEST_CONFIG["backoff_base"]
    wait_for_status(cloud, state="online", commands="available")
    assert len(mqtt_proxy.packets("CONNECT")) == 2


def test_t28_a_redelivered_command_runs_once(gateway, mqtt_proxy, cloud):
    gateway.start()
    wait_for_status(cloud, state="online", commands="available")
    send_command(cloud, "c-1", "get_diagnostics")
    assert wait_for_reply(cloud, "c-1")["status"] == "done"
    delivered = mqtt_proxy.wait_for_packet("PUBLISH", sender="server", where={"topic": COMMANDS})
    packet_id = delivered["packet_id"]
    mqtt_proxy.wait_for_packet("PUBACK", sender="client", where={"packet_id": packet_id})

    # QoS 1 is "at least once": the server may deliver again with DUP set.
    # The broker has finished this packet ID, so the device's second PUBACK is
    # held back from it.
    second_ack = mqtt_proxy.intercept("PUBACK", sender="client", where={"packet_id": packet_id})
    mqtt_proxy.inject(Packet("PUBLISH", {"topic": COMMANDS, "qos": 1, "packet_id": packet_id,
                                         "dup": True, "payload": delivered.payload}))  # fmt: skip
    second_ack.wait().drop()  # the device acknowledged the duplicate
    assert gateway.wait_for_log("command_repeated")["request_id"] == "c-1"
    assert wait_for_reply(cloud, "c-1")["status"] == "done"  # the stored result, sent again
    gateway.expect_no_log("command_received", duration=0.5)  # only the first was run
    assert len(gateway.log_events("command_received")) == 1


def test_t29_server_keep_alive_overrides_the_configured_one(gateway, mqtt_proxy, cloud):
    rule = mqtt_proxy.intercept("CONNACK")
    gateway.start()
    held = rule.wait()
    properties = {**held.fields.get("properties", {}), "server_keep_alive": 1}
    held.replace(Packet("CONNACK", {**held.fields, "properties": properties}))
    wait_for_status(cloud, state="online")
    # Idle now: the gateway must ping every second, not every keepalive (5 s).
    pings = [mqtt_proxy.wait_for_packet("PINGREQ", sender="client", timeout=3) for _ in range(3)]
    gaps = [b.record.mono_time - a.record.mono_time for a, b in itertools.pairwise(pings)]
    assert all(0.7 <= gap <= 1.5 for gap in gaps), gaps
