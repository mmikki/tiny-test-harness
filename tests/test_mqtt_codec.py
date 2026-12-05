"""Tests of the MQTT codec: round trips, framing, violations, and real traffic
from paho-mqtt and Mosquitto, which must decode without any violation."""

from __future__ import annotations

import socket
import threading
import time

import pytest

from tiny_test_harness.mqtt_codec import (
    V5,
    V311,
    Decoder,
    Packet,
    Session,
    decode_packet,
    encode,
    encode_varint,
    reason_name,
)  # fmt: skip


def roundtrip(packet: Packet, version: int) -> Packet:
    session = Session(version=None if packet.type == "CONNECT" else version)
    decoded = decode_packet(encode(packet, version), session)
    assert decoded.violations == [], decoded.violations
    return decoded


def test_connect_with_will_and_credentials_in_both_versions():
    for version in (V311, V5):
        will = {"topic": "devices/gw/status", "payload": b"offline", "qos": 1, "retain": True}
        fields = {"client_id": "gw-1", "keep_alive": 30, "clean_start": True, "will": will,
                  "username": "user", "password": b"secret"}  # fmt: skip
        if version == V5:
            fields["properties"] = {"session_expiry_interval": 60, "user_property": [["a", "b"]]}
            will["properties"] = {"will_delay_interval": 5}
        decoded = roundtrip(Packet("CONNECT", fields), version)
        assert decoded["protocol_level"] == version and decoded["protocol_name"] == "MQTT"
        assert decoded["will"] == will
        for key in ("client_id", "keep_alive", "clean_start", "username", "password"):
            assert decoded[key] == fields[key]
        if version == V5:
            assert decoded["properties"] == fields["properties"]


def test_every_other_packet_type_round_trips():
    cases = {
        V311: [
            Packet("CONNACK", {"session_present": True, "reason_code": 0}),
            Packet(
                "PUBLISH",
                {"topic": "a/b", "qos": 2, "packet_id": 7, "retain": True, "dup": True, "payload": b"\x00\x01"},
            ),  # fmt: skip
            Packet("PUBLISH", {"topic": "a/b", "qos": 0, "payload": b""}),
            *[Packet(kind, {"packet_id": 7}) for kind in ("PUBACK", "PUBREC", "PUBREL", "PUBCOMP")],
            Packet("SUBSCRIBE", {"packet_id": 8, "subscriptions": [{"topic_filter": "a/#", "qos": 1}]}),
            Packet("SUBACK", {"packet_id": 8, "reason_codes": [1, 0x80]}),
            Packet("UNSUBSCRIBE", {"packet_id": 9, "topic_filters": ["a/#", "b/+"]}),
            Packet("UNSUBACK", {"packet_id": 9}),
            Packet("PINGREQ"),
            Packet("PINGRESP"),
            Packet("DISCONNECT"),
        ],
        V5: [
            Packet(
                "CONNACK",
                {
                    "session_present": False,
                    "reason_code": 0x87,
                    "properties": {"reason_string": "no", "maximum_qos": 1},
                },
            ),  # fmt: skip
            Packet(
                "PUBLISH",
                {
                    "topic": "",
                    "qos": 1,
                    "packet_id": 3,
                    "payload": b"x",
                    "properties": {
                        "topic_alias": 2,
                        "subscription_identifier": [1, 300],
                        "correlation_data": b"id",
                        "message_expiry_interval": 10,
                    },
                },
            ),  # fmt: skip
            Packet("PUBACK", {"packet_id": 3, "reason_code": 0x10, "properties": {"reason_string": "none"}}),
            Packet("PUBREL", {"packet_id": 3, "reason_code": 0x92}),
            Packet(
                "SUBSCRIBE",
                {
                    "packet_id": 4,
                    "properties": {"subscription_identifier": [5]},
                    "subscriptions": [
                        {
                            "topic_filter": "c/+",
                            "qos": 2,
                            "no_local": True,
                            "retain_as_published": True,
                            "retain_handling": 2,
                        }
                    ],
                },
            ),  # fmt: skip
            Packet("SUBACK", {"packet_id": 4, "reason_codes": [2, 0x8F]}),
            Packet("UNSUBACK", {"packet_id": 4, "reason_codes": [0x11]}),
            Packet("DISCONNECT", {"reason_code": 0x8E, "properties": {"server_reference": "other"}}),
            Packet("AUTH", {"reason_code": 0x18, "properties": {"authentication_method": "SCRAM"}}),
        ],
    }
    for version, packets in cases.items():
        for packet in packets:
            decoded = roundtrip(packet, version)
            for key, value in packet.fields.items():
                assert decoded[key] == value, (version, packet.type, key)


def test_v5_short_acknowledgements_mean_success():
    decoded = roundtrip(Packet("PUBACK", {"packet_id": 1}), V5)
    assert len(decoded.raw) == 4 and decoded["reason_code"] == 0 and decoded["properties"] == {}
    assert reason_name("DISCONNECT", 0) == "Normal disconnection"
    assert reason_name("CONNACK", 5, V311) == "Not authorized"


def test_stream_split_into_single_bytes_or_combined():
    session = Session(V5)
    big = Packet("PUBLISH", {"topic": "t", "payload": b"p" * 300})  # a 2-byte remaining length
    data = b"".join(encode(p) for p in (big, Packet("PINGREQ"), big))
    one_by_one = Decoder(session)
    packets = [p for i in range(len(data)) for p in one_by_one.feed(data[i : i + 1])]
    assert [p.type for p in packets] == ["PUBLISH", "PINGREQ", "PUBLISH"]
    assert packets[2]["payload"] == b"p" * 300
    assert [p.type for p in Decoder(session).feed(data)] == ["PUBLISH", "PINGREQ", "PUBLISH"]


def violations(data: bytes, version: int | None = V5) -> list[str]:
    return decode_packet(data, Session(version)).violations


def test_violations_are_listed_and_the_packet_is_still_decoded():
    # SUBSCRIBE with fixed header flags 0 instead of 0b0010.
    sub = encode(Packet("SUBSCRIBE", {"packet_id": 1, "subscriptions": [{"topic_filter": "a"}]}, flags=0))
    assert violations(sub) == ["SUBSCRIBE fixed header flags are 0b0000, not 0b0010"]

    # PUBLISH with QoS 3 and a wildcard in its topic name.
    publish = decode_packet(encode(Packet("PUBLISH", {"topic": "a/+", "packet_id": 1}, flags=0b0110)), Session(V5))
    assert publish.violations == ["PUBLISH with QoS 3", "topic name 'a/+' contains a wildcard"]
    assert publish["topic"] == "a/+"

    # Invalid UTF-8 in a topic, sent as raw bytes.
    assert violations(encode(Packet("PUBLISH", {"topic": b"a\xff"}))) == ["topic name: not valid UTF-8"]

    # A property that CONNACK may not carry, and one that appears twice.
    body = b"\x00\x00" + b"\x06" + b"\x23\x00\x01" + b"\x24\x01"  # topic_alias; maximum_qos
    body = body[:2] + bytes([len(body) - 3]) + body[3:]
    assert violations(encode(Packet("CONNACK", body=body))) == ["property topic_alias is not allowed in CONNACK"]
    twice = encode(Packet("CONNACK", body=b"\x00\x00\x04\x24\x01\x24\x01"))
    assert violations(twice) == ["property maximum_qos appears more than once in CONNACK"]

    # 3.1.1 rules: a password without a user name, and AUTH.
    connect = encode(Packet("CONNECT", {"client_id": "c", "password": b"p"}), V311)
    assert violations(connect, None) == ["connect flags: password without a user name (3.1.1)"]
    assert violations(encode(Packet("AUTH"), V311), V311) == ["AUTH exists only in MQTT 5.0"]

    # A remaining length that is not minimal, and a body that ends early.
    assert violations(b"\xc0\x80\x00") == ["remaining length: variable byte integer is not minimal"]
    short = encode(Packet("PUBLISH", {"topic": "abc", "qos": 1, "packet_id": 2}), V5)[:-3]
    short = short[:1] + bytes([len(short) - 2]) + short[2:]
    assert violations(short) == ["PUBLISH ends early, while reading packet identifier"]


def test_a_broken_frame_stops_the_stream():
    decoder = Decoder(Session(V5))
    [packet] = decoder.feed(b"\x30\xff\xff\xff\xff\x01")
    assert packet.type == "MALFORMED"
    assert decoder.feed(encode(Packet("PINGREQ"))) == []


def test_encoder_can_lie_about_the_length():
    data = encode(Packet("PINGREQ", remaining_length=3))
    assert data == b"\xc0\x03"
    assert encode_varint(321) == b"\xc1\x02"


# --- Real traffic -------------------------------------------------------------


class Recorder:
    """A TCP relay that keeps every byte, in each direction."""

    def __init__(self, upstream_port: int):
        self.listener = socket.create_server(("127.0.0.1", 0))
        self.port = self.listener.getsockname()[1]
        self.upstream = upstream_port
        self.data = {"to_server": bytearray(), "to_client": bytearray()}
        self.threads: list[threading.Thread] = []
        threading.Thread(target=self._accept, daemon=True).start()

    def _accept(self) -> None:
        client, _ = self.listener.accept()
        server = socket.create_connection(("127.0.0.1", self.upstream))
        for source, target, key in ((client, server, "to_server"), (server, client, "to_client")):
            thread = threading.Thread(target=self._pump, args=(source, target, key), daemon=True)
            thread.start()
            self.threads.append(thread)

    def _pump(self, source: socket.socket, target: socket.socket, key: str) -> None:
        while data := source.recv(65536):
            self.data[key] += data
            target.sendall(data)
        try:
            target.shutdown(socket.SHUT_WR)
        except OSError:
            pass

    def decode(self) -> tuple[list[Packet], list[Packet]]:
        for thread in self.threads:
            thread.join(5)
        session = Session()
        to_server = Decoder(session).feed(bytes(self.data["to_server"]))
        return to_server, Decoder(session).feed(bytes(self.data["to_client"]))


@pytest.mark.parametrize("version", [V311, V5])
def test_paho_and_mosquitto_traffic_decodes_without_violations(plain_mosquitto, version):
    paho = pytest.importorskip("paho.mqtt.client")
    from paho.mqtt.packettypes import PacketTypes
    from paho.mqtt.properties import Properties

    recorder = Recorder(plain_mosquitto)
    protocol = paho.MQTTv5 if version == V5 else paho.MQTTv311
    client = paho.Client(paho.CallbackAPIVersion.VERSION2, client_id="codec-test", protocol=protocol)
    received = []
    client.on_message = lambda c, u, message: received.append(message.payload)
    client.will_set("t/will", b"gone", qos=1, retain=True)
    client.connect("127.0.0.1", recorder.port, keepalive=30)
    client.loop_start()
    try:
        client.subscribe("t/#", qos=2)
        time.sleep(0.2)
        properties = None
        if version == V5:
            properties = Properties(PacketTypes.PUBLISH)
            properties.UserProperty = ("k", "v")
            properties.MessageExpiryInterval = 60
        for qos in (0, 1, 2):
            client.publish("t/x", f"q{qos}".encode(), qos=qos, properties=properties).wait_for_publish(5)
        deadline = time.monotonic() + 5
        while len(received) < 3 and time.monotonic() < deadline:
            time.sleep(0.02)
        client.unsubscribe("t/#")
        time.sleep(0.2)
        client.disconnect()
    finally:
        client.loop_stop()

    to_server, to_client = recorder.decode()
    problems = [(p.type, p.violations) for p in to_server + to_client if p.violations]
    assert problems == []
    sent = [p.type for p in to_server]
    answered = [p.type for p in to_client]
    for kind in ("CONNECT", "SUBSCRIBE", "PUBLISH", "PUBACK", "PUBREC", "PUBREL", "PUBCOMP",
                 "UNSUBSCRIBE", "DISCONNECT"):  # fmt: skip
        assert kind in sent, (kind, sent)
    for kind in ("CONNACK", "SUBACK", "PUBLISH", "PUBACK", "PUBREC", "PUBREL", "PUBCOMP", "UNSUBACK"):
        assert kind in answered, (kind, answered)

    connect = to_server[0]
    assert (connect["client_id"], connect["protocol_level"], connect["keep_alive"]) == ("codec-test", version, 30)
    assert connect["will"]["topic"] == "t/will" and connect["will"]["qos"] == 1
    assert next(p for p in to_server if p.type == "SUBSCRIBE")["subscriptions"][0]["topic_filter"] == "t/#"
    if version == V5:
        publish = next(p for p in to_server if p.type == "PUBLISH")
        assert publish["properties"]["user_property"] == [["k", "v"]]


# --- Cross-check with mqtt5, an independent MQTT 5.0 codec (test-only) -------


def test_packets_from_mqtt5_decode_with_the_same_fields():
    m = pytest.importorskip("mqtt5")
    will = m.Will("w/t", payload=b"bye", qos=m.QoS.AT_LEAST_ONCE, retain=True, will_delay_interval=5)
    packets = [
        m.ConnectPacket(
            "dev-1",
            username="u",
            password=b"p",
            clean_start=True,
            will=will,
            keep_alive=45,
            session_expiry_interval=120,
            receive_max=10,
            user_properties=[("a", "b")],
        ),  # fmt: skip
        m.ConnAckPacket(session_present=True, assigned_client_id="x", server_keep_alive=20),
        m.PublishPacket(
            "p/t",
            b"data",
            qos=m.QoS.EXACTLY_ONCE,
            packet_id=9,
            retain=True,
            message_expiry_interval=30,
            correlation_data=b"c",
            subscription_ids=[4],
        ),  # fmt: skip
        m.SubscribePacket(
            5, [m.TopicFilter("s/#", max_qos=m.QoS.AT_LEAST_ONCE, no_local=True)], subscription_id=4
        ),  # fmt: skip
        m.SubAckPacket(5, [m.SubAckReasonCode.GRANTED_QOS_AT_LEAST_ONCE]),
        m.PubAckPacket(9),
        m.DisconnectPacket(),
    ]
    session = Session()
    decoder = Decoder(session)
    decoded = decoder.feed(b"".join(p.write() for p in packets))
    assert [(p.type, p.violations) for p in decoded] == [
        (t, []) for t in ("CONNECT", "CONNACK", "PUBLISH", "SUBSCRIBE", "SUBACK", "PUBACK", "DISCONNECT")
    ]
    connect, connack, publish, subscribe, suback, puback, _ = decoded
    assert (connect["client_id"], connect["keep_alive"], connect["username"], connect["password"]) == (
        "dev-1", 45, "u", b"p")  # fmt: skip
    assert connect["properties"]["session_expiry_interval"] == 120
    assert connect["properties"]["user_property"] == [["a", "b"]]
    assert connect["will"]["topic"] == "w/t" and connect["will"]["qos"] == 1 and connect["will"]["retain"]
    assert connect["will"]["properties"]["will_delay_interval"] == 5
    assert connack["session_present"] and connack["properties"]["assigned_client_identifier"] == "x"
    assert (publish["topic"], publish["qos"], publish["packet_id"], publish["payload"]) == ("p/t", 2, 9, b"data")
    assert publish["properties"]["subscription_identifier"] == [4]
    assert subscribe["subscriptions"][0]["no_local"] and subscribe["subscriptions"][0]["qos"] == 1
    assert suback["reason_codes"] == [1] and puback["reason_code"] == 0


def test_our_packets_are_read_by_mqtt5_with_the_same_fields():
    m = pytest.importorskip("mqtt5")

    def read(packet: Packet):
        data = encode(packet, V5)
        parsed, size = m.read(memoryview(data))
        assert size == len(data)
        return parsed

    connect = read(Packet("CONNECT", {"client_id": "dev-2", "keep_alive": 15, "username": "u",
                                      "will": {"topic": "w", "payload": b"x", "qos": 2},
                                      "properties": {"session_expiry_interval": 9}}))  # fmt: skip
    assert (connect.client_id, connect.keep_alive, connect.username) == ("dev-2", 15, "u")
    assert connect.will.topic == "w" and connect.will.qos == 2 and connect.session_expiry_interval == 9
    publish = read(Packet("PUBLISH", {"topic": "a", "qos": 1, "packet_id": 3, "payload": b"z",
                                      "properties": {"user_property": [["k", "v"]], "topic_alias": 4}}))  # fmt: skip
    assert (publish.topic, publish.qos, publish.packet_id, publish.payload) == ("a", 1, 3, b"z")
    assert publish.user_properties == [("k", "v")] and publish.topic_alias == 4
    suback = read(Packet("SUBACK", {"packet_id": 7, "reason_codes": [0, 0x87]}))
    assert [int(c) for c in suback.reason_codes] == [0, 0x87]
    disconnect = read(Packet("DISCONNECT", {"reason_code": 0x8D}))
    assert int(disconnect.reason_code) == 0x8D
