"""The MQTT proxy as a hostile peer (MQTT-16): packets mutated from a seed,
and bytes paced or stalled."""

from __future__ import annotations

import random
import socket
import time

import pytest

from tiny_test_harness.mqtt_codec import V5, Decoder, Packet, Session, encode
from tiny_test_harness.mqtt_proxy import (
    MqttProxy,
    any_mutation,
    any_of,
    corrupt_length,
    drop,
    flip_bits,
    insert_bytes,
    repeat,
    truncate,
)

from .test_mqtt import client_context
from .test_mqtt_proxy import Client, server_context
from .test_proxy_edges import CONNECT, Sink, connect

PUBLISH = encode(Packet("PUBLISH", {"topic": "a/b", "payload": b"hello world"}), V5)
PING = encode(Packet("PINGREQ"), V5)
LONG = encode(Packet("PUBLISH", {"topic": "a/b", "payload": bytes(300)}), V5)  # a two-byte length


@pytest.fixture
def sink():
    s = Sink()
    yield s
    s.close()


def until(condition, timeout: float = 5.0) -> None:
    deadline = time.monotonic() + timeout
    while not condition() and time.monotonic() < deadline:
        time.sleep(0.01)


def frames(data: bytes) -> list[Packet]:
    return Decoder(Session()).feed(data)


def received(sink, size: int, timeout: float = 5.0) -> bytes:
    until(lambda: len(sink.received) >= size, timeout)
    return bytes(sink.received)


# --- The mutators -------------------------------------------------------------


@pytest.mark.parametrize("mutator", [flip_bits, truncate, insert_bytes, corrupt_length, repeat, drop, any_mutation])
def test_a_mutator_gives_the_same_bytes_for_the_same_seed(mutator):
    first = [mutator(PUBLISH, random.Random(n)) for n in range(20)]
    assert first == [mutator(PUBLISH, random.Random(n)) for n in range(20)]
    if mutator is not drop:
        assert all(m != PUBLISH for m in first)


@pytest.mark.parametrize("mutator", [flip_bits, truncate, insert_bytes])
def test_the_mutators_that_keep_the_framing_give_one_whole_packet(mutator):
    for n in range(50):
        for data in (PUBLISH, PING, LONG):
            [packet] = frames(mutator(data, random.Random(n)))
            assert packet.type != "MALFORMED"


def test_each_mutator_changes_what_it_says():
    rng = random.Random(1)
    assert len(truncate(PUBLISH, rng)) < len(PUBLISH)
    assert truncate(PING, rng) == PING  # nothing to cut
    assert len(insert_bytes(PUBLISH, rng)) > len(PUBLISH)
    assert repeat(PUBLISH, rng) == PUBLISH * 2
    assert drop(PUBLISH, rng) is None
    flipped = flip_bits(PING, rng)
    assert len(flipped) == 2 and flipped[0] != PING[0] and flipped[0] >> 4 == PING[0] >> 4
    lengths = set()
    for n in range(40):
        data = corrupt_length(PUBLISH, random.Random(n))
        assert data[0] == PUBLISH[0] and data.endswith(PUBLISH[2:])
        lengths.add(data[1 : -len(PUBLISH[2:])])
    assert b"\xff\xff\xff\xff\x7f" in lengths and b"\xff\xff\xff\x7f" in lengths and len(lengths) > 4
    assert 6 in {len(corrupt_length(PING, random.Random(n))) for n in range(20)}  # a 5-byte length, no body
    assert corrupt_length(LONG, rng).endswith(LONG[3:])
    pick = any_of(repeat, drop)
    assert pick.__name__ == "any_of(repeat, drop)"
    assert {pick(PING, random.Random(n)) for n in range(20)} == {PING * 2, None}


# --- Mutating packets as they pass --------------------------------------------


def test_a_mutated_packet_is_sent_recorded_and_replayable(journal, sink):
    with MqttProxy(journal, "127.0.0.1", sink.port, name="p") as proxy:
        mutation = proxy.mutate(truncate, sender="client", type="CONNECT", seed=7, count=1)
        expected = mutation.replay(CONNECT, 0)
        sock = connect(proxy.port)
        sock.sendall(PUBLISH)
        data = received(sink, len(expected) + len(PUBLISH))
        assert data == expected + PUBLISH  # the PUBLISH isn't a CONNECT, so passes as it was
        [record] = mutation.records
        a = record.attributes
        assert (a["packet"], a["sender"], a["mutator"]) == ("CONNECT", "client", "truncate")
        assert (a["seed"], a["index"]) == (7, 0)
        assert bytes.fromhex(a["original"]) == CONNECT and bytes.fromhex(a["mutated"]) == expected
        assert record.related_to == proxy.wait_for_packet("CONNECT").record.seq
        sock.sendall(CONNECT)  # the count is used up
        assert received(sink, len(data) + len(CONNECT)).endswith(CONNECT)
        sock.close()


def test_a_mutation_can_drop_and_skip_by_rate(journal, sink):
    with MqttProxy(journal, "127.0.0.1", sink.port, name="p") as proxy:
        dropping = proxy.mutate(drop, sender="client", type="PINGREQ")
        skipped = proxy.mutate(drop, sender="client", type="PUBLISH", rate=0.0)
        sock = connect(proxy.port)
        sock.sendall(PING + PUBLISH + PING)
        until(lambda: dropping._index == 2)
        data = received(sink, len(CONNECT) + len(PUBLISH))
        assert data == CONNECT + PUBLISH
        assert dropping._index == 2 and skipped._index == 1 and not skipped.records
        assert [r.attributes["mutated"] for r in dropping.records] == [None, None]
        assert skipped.replay(PUBLISH, 0) == PUBLISH
        dropping.cancel()
        sock.sendall(PING)
        assert received(sink, len(data) + len(PING)).endswith(PING)
        sock.close()


def test_an_intercepted_packet_is_not_mutated(journal, sink):
    with MqttProxy(journal, "127.0.0.1", sink.port, name="p") as proxy:
        mutation = proxy.mutate(drop, sender="client", where=lambda p: p.get("client_id") == "c1")
        rule = proxy.intercept("CONNECT")
        sock = connect(proxy.port)
        rule.wait().forward()
        assert received(sink, len(CONNECT)) == CONNECT and mutation._index == 0
        sock.close()


def test_a_mutation_matches_by_fields_and_needs_valid_arguments(journal, sink):
    with MqttProxy(journal, "127.0.0.1", sink.port, name="p") as proxy:
        with pytest.raises(ValueError, match="sender must be"):
            proxy.mutate(sender="broker")
        with pytest.raises(ValueError, match="rate must be"):
            proxy.mutate(rate=1.5)
        other = proxy.mutate(drop, sender="client", where={"client_id": "c2"})
        by_function = proxy.mutate(drop, sender="client", where=lambda p: p.type == "PINGREQ")
        sock = connect(proxy.port)
        sock.sendall(PING + PUBLISH)
        assert received(sink, len(CONNECT) + len(PUBLISH)) == CONNECT + PUBLISH
        assert other._index == 0 and by_function._index == 1
        sock.close()


def test_a_dropped_connack_keeps_a_client_from_connecting(journal, plain_mosquitto):
    with MqttProxy(journal, "127.0.0.1", plain_mosquitto) as proxy:
        proxy.mutate(drop, type="CONNACK")
        client = Client(proxy.port)
        try:
            assert not client.connected.wait(1)
            assert proxy.wait_for_packet("CONNACK", sender="server")
        finally:
            client.close()


# --- Pacing and stalling ------------------------------------------------------


def test_paced_bytes_arrive_slowly_and_whole(journal, sink):
    with MqttProxy(journal, "127.0.0.1", sink.port, name="p") as proxy:
        pacing = proxy.pace("client", chunk=2, interval=0.03)
        start = time.monotonic()
        sock = connect(proxy.port)
        assert received(sink, len(CONNECT)) == CONNECT
        assert time.monotonic() - start >= 0.03 * (len(CONNECT) // 2 - 1)
        pacing.cancel()
        pacing.cancel()  # once is enough
        start = time.monotonic()
        sock.sendall(PUBLISH)
        assert received(sink, len(CONNECT) + len(PUBLISH)).endswith(PUBLISH)
        assert time.monotonic() - start < 0.5
        sock.close()


def test_stalled_bytes_wait_without_a_busy_loop_until_resumed(journal, sink):
    with MqttProxy(journal, "127.0.0.1", sink.port, name="p") as proxy:
        start = journal.last_seq  # other tests' proxies are in the same journal
        stall = proxy.stall("client", after=5)
        sock = connect(proxy.port)
        proxy.wait_for_packet("CONNECT")
        cpu = time.process_time()
        time.sleep(0.5)
        assert time.process_time() - cpu < 0.25, "the proxy spun while stalled"
        assert bytes(sink.received) == CONNECT[:5]
        stall.cancel()
        assert received(sink, len(CONNECT)) == CONNECT
        types = [r.type for r in journal.records(start) if r.channel == "p" and r.type.startswith("fault.")]
        assert types == ["fault.mqtt_stalled", "fault.mqtt_resumed"]
        sock.close()


def test_a_new_pacing_replaces_the_old_one(journal, sink):
    with MqttProxy(journal, "127.0.0.1", sink.port, name="p") as proxy:
        start = journal.last_seq
        old = proxy.stall("client")
        proxy.pace("client", chunk=64, interval=0)
        sock = connect(proxy.port)
        assert received(sink, len(CONNECT)) == CONNECT
        old.cancel()  # no longer in force: nothing to do
        assert not [r for r in journal.records(start) if r.type == "fault.mqtt_resumed"]
        with pytest.raises(ValueError, match="chunk must be"):
            proxy.pace(chunk=0)
        with pytest.raises(ValueError, match="after must not"):
            proxy.stall(after=-1)
        with pytest.raises(ValueError, match="sender must be"):
            proxy.stall("broker")
        sock.close()


@pytest.mark.parametrize("tls", [False, True])
def test_a_client_still_connects_through_a_trickling_server(journal, ca, plain_mosquitto, tls):
    """Over TLS, each one-byte chunk is a TLS record of its own."""
    context = server_context(ca) if tls else None
    with MqttProxy(journal, "127.0.0.1", plain_mosquitto, server_context=context) as proxy:
        proxy.pace("server", chunk=1, interval=0.02)
        client = Client(proxy.port, V5, client_context(ca, "dev-1") if tls else None)
        try:
            assert client.connected.wait(5) and not client.connack.is_failure
        finally:
            client.close()


def test_a_stalled_server_leaves_the_client_waiting_on_an_open_connection(journal, plain_mosquitto):
    with MqttProxy(journal, "127.0.0.1", plain_mosquitto) as proxy:
        stall = proxy.stall("server", after=2)  # the CONNACK's fixed header, not its body
        client = Client(proxy.port)
        try:
            proxy.wait_for_packet("CONNACK", sender="server")
            assert not client.connected.wait(0.5)
            stall.cancel()
            assert client.connected.wait(5)
        finally:
            client.close()


def test_mutating_a_tcp_stream_needs_whole_packets(journal, sink):
    """An unreadable frame isn't mutated: the bytes after it pass on unread."""
    with MqttProxy(journal, "127.0.0.1", sink.port, name="p") as proxy:
        mutation = proxy.mutate(repeat, sender="client")
        sock = socket.create_connection(("127.0.0.1", proxy.port), timeout=5)
        sock.sendall(b"\x30\xff\xff\xff\xff\x01")
        assert received(sink, 6) == b"\x30\xff\xff\xff\xff\x01" and mutation._index == 0
        sock.close()
