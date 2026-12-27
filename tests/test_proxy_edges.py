"""Edge cases of the MQTT proxy: helpers, rules, failures on either side, and
streams it can't decode."""

from __future__ import annotations

import socket
import ssl
import struct
import threading
import time

import pytest

from tiny_test_harness import ExpectationFailed, HarnessError, Journal
from tiny_test_harness.mqtt_codec import V5, Packet, encode
from tiny_test_harness.mqtt_proxy import MqttPacket, MqttProxy, jsonable
from tiny_test_harness.tcp_proxy import reserve


class Sink:
    """A TCP server that keeps every byte it receives."""

    def __init__(self):
        self.listener = socket.create_server(("127.0.0.1", 0))
        self.port = self.listener.getsockname()[1]
        self.received = bytearray()
        self.connections: list[socket.socket] = []
        threading.Thread(target=self._serve, daemon=True).start()

    def _serve(self):
        while True:
            try:
                sock, _ = self.listener.accept()
            except OSError:
                return
            self.connections.append(sock)
            threading.Thread(target=self._read, args=(sock,), daemon=True).start()

    def _read(self, sock):
        try:
            while data := sock.recv(4096):
                self.received += data
        except OSError:
            pass

    def close(self):
        self.listener.close()
        for sock in self.connections:
            sock.close()


@pytest.fixture
def sink():
    s = Sink()
    yield s
    s.close()


CONNECT = encode(Packet("CONNECT", {"client_id": "c1", "keep_alive": 30}), V5)


def connect(port: int) -> socket.socket:
    sock = socket.create_connection(("127.0.0.1", port), timeout=5)
    sock.sendall(CONNECT)
    return sock


def test_jsonable_and_packet_accessors(journal, sink):
    assert jsonable(b"text") == "text"
    assert jsonable(b"\x01\x02") == "0x0102" and jsonable(b"\xff") == "0xff"
    assert jsonable(("a", {"k": b"v"})) == ["a", {"k": "v"}]
    with MqttProxy(journal, "127.0.0.1", sink.port, name="p") as proxy:
        sock = connect(proxy.port)
        packet = proxy.wait_for_packet("CONNECT")
        assert isinstance(packet, MqttPacket) and (packet.type, packet.sender) == ("CONNECT", "client")
        proxy.expect_no_packet("PUBLISH", duration=0.1)
        sock.close()


def test_rules_match_by_function_and_sender_and_can_time_out(journal, sink):
    with MqttProxy(journal, "127.0.0.1", sink.port, name="p") as proxy:
        by_server = proxy.intercept("CONNECT", sender="server")  # never matches: clients send CONNECT
        by_function = proxy.intercept("CONNECT", where=lambda p: p["client_id"] == "c1")
        sock = connect(proxy.port)
        held = by_function.wait()
        held.drop()
        with pytest.raises(HarnessError, match="has already been dropped"):
            held.forward()
        with pytest.raises(ExpectationFailed, match="no CONNECT to intercept within 0.1 s"):
            by_server.wait(timeout=0.1)
        by_server.cancel()
        sock.close()


def test_inject_needs_a_valid_target_and_an_open_connection(journal, sink):
    with MqttProxy(journal, "127.0.0.1", sink.port, name="p") as proxy:
        with pytest.raises(ValueError, match="to must be"):
            proxy.inject(Packet("PINGREQ"), to="broker")
        with pytest.raises(HarnessError, match="no open connection"):
            proxy.inject(Packet("PINGREQ"))
        sock = connect(proxy.port)
        connection = proxy.wait_for_packet("CONNECT").record.connection_id
        with pytest.raises(HarnessError, match="no open connection"):
            proxy.inject(Packet("PINGREQ"), connection="other")
        proxy.inject(Packet("PINGREQ"), to="server", connection=connection)
        deadline = time.monotonic() + 5
        while encode(Packet("PINGREQ")) not in bytes(sink.received) and time.monotonic() < deadline:
            time.sleep(0.02)
        assert bytes(sink.received).endswith(encode(Packet("PINGREQ")))
        sock.close()


def test_dropping_connections_drops_held_packets(journal, sink):
    start = journal.last_seq  # other tests' proxies are in the same journal
    with MqttProxy(journal, "127.0.0.1", sink.port, name="p") as proxy:
        rule = proxy.intercept("CONNECT")
        sock = connect(proxy.port)
        held = rule.wait()
        proxy.drop_connections()
        assert held._decision[0] == "dropped"
        held._link.wake()  # harmless once closed
        assert sock.recv(10) == b""
        closed = journal.wait(lambda r: r.type == "tcp.closed" and r.channel == "p", after=start, timeout=5)
        assert closed.attributes["closed_by"] == "harness"


def test_an_unreadable_frame_is_recorded_and_the_rest_passed_on_unread(journal, sink):
    with MqttProxy(journal, "127.0.0.1", sink.port, name="p") as proxy:
        sock = socket.create_connection(("127.0.0.1", proxy.port), timeout=5)
        sock.sendall(b"\x30\xff\xff\xff\xff\x01")
        assert proxy.wait_for_packet("MALFORMED").violations
        sock.sendall(b"more bytes")
        deadline = time.monotonic() + 5
        while not bytes(sink.received).endswith(b"more bytes") and time.monotonic() < deadline:
            time.sleep(0.02)
        assert bytes(sink.received).endswith(b"more bytes")
        sock.close()


def test_failures_on_either_side_are_recorded(journal, ca, sink):
    with reserve() as closed, \
         MqttProxy(journal, "127.0.0.1", closed.getsockname()[1], name="nowhere",
                   upstream_context=lambda certificate: None) as proxy:  # fmt: skip
        socket.create_connection(("127.0.0.1", proxy.port), timeout=5).close()
        assert journal.wait(lambda r: r.type == "tcp.upstream_failed" and r.channel == "nowhere",
                            after=0, timeout=5)  # fmt: skip

    server = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
    ca.issue_cert("localhost").configure_cert(server)
    with MqttProxy(journal, "127.0.0.1", sink.port, name="tls", server_context=server) as proxy:
        with socket.create_connection(("127.0.0.1", proxy.port), timeout=5) as sock:
            sock.sendall(b"not a TLS handshake at all\r\n" * 4)
            assert journal.wait(lambda r: r.type == "tls.handshake_failed" and r.channel == "tls",
                                after=0, timeout=5)  # fmt: skip

    with MqttProxy(journal, "127.0.0.1", sink.port, name="reset") as proxy:
        sock = connect(proxy.port)
        proxy.wait_for_packet("CONNECT")
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
        sock.close()  # a reset, not an orderly close
        closed = journal.wait(lambda r: r.type == "tcp.closed" and r.channel == "reset", after=0, timeout=5)
        assert closed.attributes["closed_by"] == "client"


def test_a_failed_write_still_passes_on_what_the_client_sent(journal, sink):
    """The client sends its last packet and closes while an answer is on
    its way to it. Writing the answer fails, but the packets the client
    sent, still unread in the proxy, reach the server all the same: a proxy
    that closed at once lost a device's DISCONNECT, and the broker
    published its will. The failing write is made to come first."""
    from tiny_test_harness.mqtt_proxy import _Link

    disconnect = encode(Packet("DISCONNECT", {"reason_code": 0}), V5)
    client, proxy_client = socket.socketpair()
    server, proxy_server = socket.socketpair()
    with MqttProxy(journal, "127.0.0.1", sink.port, name="last") as proxy, server:
        link = _Link("last-1", proxy_client)
        link.server = proxy_server
        for sock in (proxy_client, proxy_server):
            sock.setblocking(False)
        client.sendall(CONNECT + disconnect)
        client.close()
        link.out["to_client"] += b"an answer"
        proxy._flush(link)  # the write to the client fails before its packets are read
        assert not link.closed
        proxy._loop(link)  # then they are read, passed on, and the end closes the connection
        server.settimeout(5)
        received = bytearray()
        while data := server.recv(4096):
            received += data
        assert bytes(received) == CONNECT + disconnect
        assert [p.type for p in proxy.packets(sender="client")] == ["CONNECT", "DISCONNECT"]
        closed = journal.wait(lambda r: r.type == "tcp.closed" and r.channel == "last", after=0, timeout=5)
        assert closed.attributes["closed_by"] == "client"


def test_a_connection_that_cannot_be_recorded_fails_the_run(tmp_path, sink, monkeypatch):
    own = Journal(tmp_path / "own.db")
    original = own.append

    def append(kind, type, **fields):
        if type == "tcp.connected":
            raise OSError("disk full")
        return original(kind, type, **fields)

    monkeypatch.setattr(own, "append", append)
    with MqttProxy(own, "127.0.0.1", sink.port, name="p") as proxy:
        socket.create_connection(("127.0.0.1", proxy.port), timeout=5).close()
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            try:
                own.check()
            except HarnessError:
                break
            time.sleep(0.02)
        else:
            pytest.fail("the failure was not reported")
    own.close()


@pytest.mark.parametrize("moment", ["recorded", "read"])
def test_a_connection_closed_while_it_is_set_up_is_no_fault_of_the_harness(journal, moment):
    """A test that ends as a device reconnects closes the proxy between the
    connection's registration and its first read. It made every later test
    of the run fail."""
    with socket.create_server(("127.0.0.1", 0)) as server, MqttProxy(journal, *server.getsockname()) as proxy:
        log, loop = proxy._log, proxy._loop

        def closed_once_recorded(link, type, **fields):
            record = log(link, type, **fields)
            if type == "tcp.connected":
                proxy._close(link, "test")
            return record

        def closed_before_it_is_read(link):
            proxy._close(link, "test")
            loop(link)

        if moment == "recorded":
            proxy._log = closed_once_recorded
        else:
            proxy._loop = closed_before_it_is_read
        with socket.create_connection((proxy.host, proxy.port), timeout=5) as client:
            assert client.recv(1) == b""
    journal.check()
