"""Every violation the MQTT codec reports, and property tests: decoding never
crashes on arbitrary bytes, and generated packets survive a round trip."""

from __future__ import annotations

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from tiny_test_harness.mqtt_codec import (
    V5,
    V311,
    Decoder,
    Packet,
    Session,
    decode_packet,
    encode,
    encode_properties,
    encode_varint,
    reason_name,
)  # fmt: skip


def violations(packet: Packet, version: int | None = V5, session: int | None = None) -> list[str]:
    data = encode(packet, version or V311)
    return decode_packet(data, Session(session if session is not None else version)).violations


def has(found: list[str], text: str) -> bool:
    return any(text in v for v in found)


CASES = [
    # (packet, encoding version, session version, expected violation)
    (Packet("PUBLISH", {"topic": "a\x00b"}), V5, V5, "contains U+0000"),
    (Packet("CONNACK", body=b"\x00\x00\xff\xff\xff\xff\x01"), V5, V5, "longer than 4 bytes"),
    (Packet("CONNACK", body=b"\x00\x00\x02\x7f\x00"), V5, V5, "unknown property 0x7F"),
    (Packet("SUBSCRIBE", {"packet_id": 1, "subscriptions": [{"topic_filter": ""}]}), V311, V311, "empty topic filter"),
    (
        Packet("SUBSCRIBE", {"packet_id": 1, "subscriptions": [{"topic_filter": "a/#/b"}]}),
        V311,
        V311,
        "uses a wildcard wrongly",
    ),
    (
        Packet("SUBSCRIBE", {"packet_id": 1, "subscriptions": [{"topic_filter": "a+"}]}),
        V311,
        V311,
        "uses a wildcard wrongly",
    ),
    (
        Packet("CONNECT", {"protocol_name": "XYZ", "protocol_level": 4, "client_id": "c"}),
        V311,
        None,
        "unknown protocol",
    ),
    (Packet("CONNECT", {"client_id": "c", "connect_flags": 0x03}), V311, None, "reserved bit 0"),
    (Packet("CONNECT", {"client_id": "c", "connect_flags": 0x1E, "will": {"topic": "w"}}), V311, None, "will QoS is 3"),
    (Packet("CONNECT", {"client_id": "c", "connect_flags": 0x0A}), V311, None, "without a will"),
    (Packet("CONNECT", {"client_id": "", "clean_start": False}), V311, None, "empty client identifier"),
    (Packet("CONNACK", body=b"\x02\x00"), V311, V311, "reserved bits are set"),
    (Packet("CONNACK", {"reason_code": 0x7F}), V5, V5, "unknown reason code 0x7F"),
    (Packet("CONNACK", {"reason_code": 9}), V311, V311, "unknown return code 9"),
    (Packet("CONNACK", {"session_present": True, "reason_code": 5}), V311, V311, "session present with a refused"),
    (Packet("PUBLISH", {"topic": "t"}, flags=0b1000), V5, V5, "QoS 0 and DUP set"),
    (Packet("PUBLISH", {"topic": "t", "qos": 1, "packet_id": 0}), V5, V5, "packet identifier 0"),
    (Packet("PUBLISH", {"topic": ""}), V5, V5, "empty topic name without a topic alias"),
    (Packet("PUBLISH", {"topic": ""}), V311, V311, "empty topic name"),
    (Packet("PUBACK", {"packet_id": 0}), V311, V311, "packet identifier 0"),
    (Packet("PUBACK", {"packet_id": 1, "reason_code": 0x7F}), V5, V5, "unknown reason code 0x7F"),
    (
        Packet("SUBSCRIBE", {"packet_id": 0, "subscriptions": [{"topic_filter": "a", "options": 3}]}),
        V311,
        V311,
        "with QoS 3",
    ),
    (
        Packet("SUBSCRIBE", {"packet_id": 1, "subscriptions": [{"topic_filter": "a", "options": 0x30}]}),
        V5,
        V5,
        "retain handling 3",
    ),
    (
        Packet("SUBSCRIBE", {"packet_id": 1, "subscriptions": [{"topic_filter": "a", "options": 0xC0}]}),
        V5,
        V5,
        "reserved option bits are set",
    ),
    (
        Packet("SUBSCRIBE", {"packet_id": 1, "subscriptions": [{"topic_filter": "a", "options": 0x04}]}),
        V311,
        V311,
        "reserved option bits are set (3.1.1)",
    ),
    (Packet("SUBSCRIBE", {"packet_id": 1, "subscriptions": []}), V311, V311, "without any topic filter"),
    (Packet("UNSUBSCRIBE", {"packet_id": 0, "topic_filters": []}), V311, V311, "packet identifier 0"),
    (Packet("SUBACK", {"packet_id": 1, "reason_codes": [5]}), V311, V311, "unknown reason code 0x05"),
    (Packet("SUBACK", {"packet_id": 1, "reason_codes": []}), V311, V311, "without any reason code"),
    (Packet("DISCONNECT", {"reason_code": 0x7F}), V5, V5, "unknown reason code 0x7F"),
    (Packet("AUTH", {"reason_code": 0x7F}), V5, V5, "unknown reason code 0x7F"),
    (Packet("PINGREQ", body=b"x"), V5, V5, "1 unexpected bytes at the end of PINGREQ"),
    (Packet("PINGRESP"), V5, None, "no CONNECT seen yet"),
]


@pytest.mark.parametrize(("packet", "version", "session", "expected"), CASES)
def test_violations(packet, version, session, expected):
    found = decode_packet(encode(packet, version), Session(session)).violations
    assert has(found, expected), found


def test_reserved_packet_type_and_names():
    assert decode_packet(b"\x00\x00", Session(V5)).violations == ["reserved packet type 0"]
    assert reason_name("SUBACK", 0) == "Granted QoS 0"
    assert reason_name("PUBACK", 0x99) == "Payload format invalid"
    assert reason_name("PUBACK", 0x7F).startswith("unknown code")
    assert reason_name("SUBACK", 3, V311).startswith("unknown code")
    assert Packet("PINGREQ").get("missing", 1) == 1


def test_encoder_rejects_what_cannot_be_encoded():
    with pytest.raises(ValueError, match="does not fit"):
        encode_varint(-1)
    with pytest.raises(ValueError, match="unknown property"):
        encode_properties({"colour": 1})
    with pytest.raises(ValueError, match="unknown packet type"):
        encode(Packet("BOGUS"))


@settings(max_examples=300, deadline=None)
@given(st.binary(max_size=400), st.sampled_from([None, V311, V5]))
def test_decoding_arbitrary_bytes_never_crashes(data, version):
    decoder = Decoder(Session(version))
    for size in (1, 7, 64):  # however the bytes arrive
        decoder = Decoder(Session(version))
        packets = [p for i in range(0, len(data), size) for p in decoder.feed(data[i : i + size])]
        assert all(p.raw for p in packets)


topics = st.text(st.characters(blacklist_characters="+#\x00", blacklist_categories=("Cs",)), min_size=1, max_size=40)


@settings(max_examples=200, deadline=None)
@given(topics, st.binary(max_size=200), st.integers(0, 2), st.integers(1, 65535), st.booleans(),
       st.sampled_from([V311, V5]))  # fmt: skip
def test_publish_round_trips(topic, payload, qos, packet_id, retain, version):
    fields = {"topic": topic, "payload": payload, "qos": qos, "retain": retain}
    if qos:
        fields["packet_id"] = packet_id
    decoded = decode_packet(encode(Packet("PUBLISH", fields), version), Session(version))
    assert decoded.violations == []
    assert (decoded["topic"], decoded["payload"], decoded["qos"], decoded["retain"]) == (topic, payload, qos, retain)
    assert decoded["packet_id"] == (packet_id if qos else None)
