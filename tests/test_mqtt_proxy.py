"""Tests of the MQTT-aware proxy with paho-mqtt and a plain Mosquitto broker."""

from __future__ import annotations

import ssl
import threading
import time

import paho.mqtt.client as paho
import pytest

from tiny_test_harness.mqtt import Mosquitto
from tiny_test_harness.mqtt_codec import V5, V311, Packet
from tiny_test_harness.mqtt_proxy import MqttProxy

from .test_mqtt import broker_files, client_context


class Client:
    """A paho-mqtt client with events for what tests wait on."""

    def __init__(self, port: int, version: int = V5, context: ssl.SSLContext | None = None):
        protocol = paho.MQTTv5 if version == V5 else paho.MQTTv311
        self.paho = paho.Client(paho.CallbackAPIVersion.VERSION2, client_id="dev-1", protocol=protocol)
        if context:
            self.paho.tls_set_context(context)
        self.connected = threading.Event()
        self.connack = None
        self.subscribed = threading.Event()
        self.granted: list = []
        self.messages: list[bytes] = []

        def on_connect(client, userdata, flags, reason_code, properties):
            self.connack = reason_code
            self.connected.set()

        def on_subscribe(client, userdata, mid, reason_codes, properties):
            self.granted = reason_codes
            self.subscribed.set()

        self.paho.on_connect = on_connect
        self.paho.on_subscribe = on_subscribe
        self.paho.on_message = lambda c, u, message: self.messages.append(message.payload)
        self.paho.connect_async("localhost", port, keepalive=30)
        self.paho.loop_start()

    def close(self) -> None:
        self.paho.disconnect()
        self.paho.loop_stop()


def server_context(ca) -> ssl.SSLContext:
    """The proxy's side of mutual TLS: it requires a client certificate."""
    context = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
    ca.issue_cert("localhost").configure_cert(context)
    ca.configure_trust(context)
    context.verify_mode = ssl.CERT_REQUIRED
    return context


@pytest.fixture
def proxy(journal, plain_mosquitto):
    with MqttProxy(journal, "127.0.0.1", plain_mosquitto) as proxy:
        yield proxy


@pytest.mark.parametrize("version", [V311, V5])
def test_records_every_packet_in_both_directions(proxy, version):
    client = Client(proxy.port, version)
    try:
        assert client.connected.wait(5) and not client.connack.is_failure
        client.paho.subscribe("t/#", qos=1)
        assert client.subscribed.wait(5)
        client.paho.publish("t/a", b"hello", qos=1).wait_for_publish(5)
        connect = proxy.wait_for_packet("CONNECT", sender="client")
        assert (connect["client_id"], connect["protocol_level"], connect["keep_alive"]) == ("dev-1", version, 30)
        assert proxy.wait_for_packet("CONNACK", sender="server")["reason_code"] == 0
        assert proxy.wait_for_packet("SUBSCRIBE")["subscriptions"][0]["topic_filter"] == "t/#"
        assert proxy.wait_for_packet("SUBACK")["reason_codes"] == [1]
        assert proxy.wait_for_packet("PUBLISH", sender="client").payload == b"hello"
        delivered = proxy.wait_for_packet("PUBLISH", sender="server")
        assert delivered["topic"] == "t/a" and delivered.payload == b"hello"
        proxy.wait_for_packet("PUBACK", sender="client")
    finally:
        client.close()
    proxy.wait_for_packet("DISCONNECT", sender="client")
    assert [p.violations for p in proxy.packets() if p.violations] == []


def test_a_held_acknowledgement_delays_the_publish(proxy):
    client = Client(proxy.port)
    try:
        assert client.connected.wait(5)
        rule = proxy.intercept("PUBACK", sender="server")
        info = client.paho.publish("t/a", b"x", qos=1)
        held = rule.wait()
        time.sleep(0.3)
        assert not info.is_published()
        held.forward()
        info.wait_for_publish(5)
        assert info.is_published()
    finally:
        client.close()


def test_a_replaced_suback_fails_the_subscription(proxy):
    client = Client(proxy.port, V311)
    try:
        assert client.connected.wait(5)
        rule = proxy.intercept("SUBACK")
        client.paho.subscribe("t/#", qos=1)
        held = rule.wait()
        held.replace(Packet("SUBACK", {"packet_id": held.fields["packet_id"], "reason_codes": [0x80]}))
        assert client.subscribed.wait(5)
        assert [code.is_failure for code in client.granted] == [True]
    finally:
        client.close()
    injected = [p for p in proxy.packets("SUBACK") if p.record.attributes.get("injected")]
    assert injected[0]["reason_codes"] == [0x80]


def test_a_connect_answered_by_the_test_never_reaches_the_broker(proxy):
    rule = proxy.intercept("CONNECT")
    client = Client(proxy.port)
    try:
        rule.wait().answer(Packet("CONNACK", {"session_present": False, "reason_code": 0x87}))
        assert client.connected.wait(5)
        assert client.connack.is_failure and client.connack.value == 0x87
    finally:
        client.paho.loop_stop()
    assert proxy.packets("CONNACK")[0].record.attributes["injected"] is True


def test_tls_ends_at_the_proxy_and_the_client_certificate_is_recorded(journal, ca, plain_mosquitto):
    with MqttProxy(journal, "127.0.0.1", plain_mosquitto, server_context=server_context(ca)) as proxy:
        start = journal.last_seq
        client = Client(proxy.port, V5, client_context(ca, "dev-1"))
        try:
            assert client.connected.wait(5) and not client.connack.is_failure
            assert proxy.wait_for_packet("CONNECT")["client_id"] == "dev-1"
        finally:
            client.close()
        handshake = next(r for r in journal.records(start) if r.type == "tls.handshake")
        assert handshake.attributes["peer_certificate"]["common_name"] == "dev-1"
        hello = next(r for r in journal.records(start) if r.type == "tls.client_hello")
        assert "TLS 1.3" in hello.attributes["versions"]


def test_the_broker_sees_the_device_through_the_proxy(journal, ca, tmp_path):
    """The broker identifies clients by their certificates, so the proxy
    connects to it with a certificate for the device's own name."""
    presented = []

    def as_the_device(certificate):
        presented.append(certificate)
        return client_context(ca, certificate["common_name"])

    with Mosquitto(journal, tmp_path, **broker_files(ca, tmp_path)) as broker:
        broker.start()
        with MqttProxy(journal, "localhost", broker.port, server_context=server_context(ca),
                       upstream_context=as_the_device) as proxy:  # fmt: skip
            client = Client(proxy.port, V5, client_context(ca, "dev-1"))
            try:
                assert client.connected.wait(5) and not client.connack.is_failure
                # A message much larger than the proxy's buffers crosses both TLS links intact.
                client.paho.subscribe("big", qos=1)
                assert client.subscribed.wait(5)
                payload = bytes(range(256)) * 4096  # 1 MiB
                client.paho.publish("big", payload, qos=1)
                deadline = time.monotonic() + 10
                while not client.messages and time.monotonic() < deadline:
                    time.sleep(0.05)
                assert client.messages == [payload]
            finally:
                client.close()
        assert broker.log_lines("u'dev-1'"), "the broker did not see the device's name"
    assert [c["common_name"] for c in presented] == ["dev-1"]


def test_a_password_is_never_recorded(journal, proxy):
    start = journal.last_seq
    client = paho.Client(paho.CallbackAPIVersion.VERSION2, client_id="dev-2", protocol=paho.MQTTv5)
    client.username_pw_set("user", "hunter2")
    client.connect("localhost", proxy.port)
    client.loop_start()
    try:
        connect = proxy.wait_for_packet("CONNECT", where={"client_id": "dev-2"})
        assert connect["username"] == "user" and connect["password"] == "[removed: password]"
    finally:
        client.disconnect()
        client.loop_stop()
    assert not [r for r in journal.records(start) if "hunter2" in repr(r)]


def test_injected_packets_reach_the_client_and_the_server(proxy):
    client = Client(proxy.port)
    try:
        assert client.connected.wait(5)
        client.paho.subscribe("t/#", qos=0)
        assert client.subscribed.wait(5)
        # To the client: a PUBLISH that the broker never sent.
        record = proxy.inject(Packet("PUBLISH", {"topic": "t/x", "payload": b"from the test"}))
        assert record.attributes["injected"] and record.attributes["sender"] == "server"
        # To the server: a PUBLISH that the client never sent, delivered back by the broker.
        proxy.inject(Packet("PUBLISH", {"topic": "t/y", "payload": b"via the broker"}), to="server")
        deadline = time.monotonic() + 5
        while len(client.messages) < 2 and time.monotonic() < deadline:
            time.sleep(0.02)
        assert sorted(client.messages) == [b"from the test", b"via the broker"]
    finally:
        client.close()


def test_an_injected_disconnect_ends_the_connection(proxy):
    client = Client(proxy.port)
    disconnected = threading.Event()
    reasons = []

    def on_disconnect(c, u, flags, reason_code, properties):
        reasons.append(reason_code)
        disconnected.set()

    client.paho.on_disconnect = on_disconnect
    try:
        assert client.connected.wait(5)
        proxy.inject(Packet("DISCONNECT", {"reason_code": 0x8B}))
        assert disconnected.wait(5)
        assert reasons[0].value == 0x8B  # Server shutting down
    finally:
        client.paho.loop_stop()
