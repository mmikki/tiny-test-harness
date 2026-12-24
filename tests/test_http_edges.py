"""Edge cases of the HTTP server: request and connection details, answers
that go wrong on purpose, protocol corners, and platform differences."""

from __future__ import annotations

import http.client
import socket
import ssl
import struct
import sys
import threading
import time
import warnings

import pytest

from tiny_test_harness import ExpectationFailed, HarnessError, HttpServer, Journal, UnansweredRequestWarning
from tiny_test_harness import http_server as http_module


@pytest.fixture
def plain(journal):
    with HttpServer(journal, name="plain") as server:
        yield server


def raw_request(port: int, data: bytes) -> socket.socket:
    sock = socket.create_connection(("127.0.0.1", port), timeout=5)
    sock.sendall(data)
    return sock


def read_all(sock: socket.socket) -> bytes:
    chunks = []
    while chunk := sock.recv(65536):
        chunks.append(chunk)
    return b"".join(chunks)


def test_request_and_connection_details(https_server1, ca):
    context = ssl.create_default_context()
    ca.configure_trust(context)
    client = http.client.HTTPSConnection("localhost", https_server1.port, context=context, timeout=5)
    client.request("POST", "/things?x=1", body=b'{"a": 1', headers={"X-Trace": "abc"})
    connection = https_server1.wait_for_connection()
    assert connection.id.startswith("cloud-") and connection.tls_version.startswith("TLSv1.")
    assert connection.cipher and connection.server_name == "localhost"
    assert connection.peer_certificate is None
    request = https_server1.wait_for_http_request()
    assert (request.method, request.target, request.body) == ("POST", "/things?x=1", b'{"a": 1')
    assert request.connection_id == connection.id and request.peer_certificate is None
    assert request.header("x-trace") == "abc" and request.header("missing") is None
    with pytest.raises(ExpectationFailed, match="not valid JSON"):
        request.json()
    with pytest.raises(ValueError, match="either json_body or body"):
        request.respond(200, json_body={}, body=b"x")
    with pytest.raises(ValueError, match="cut_after must be from 0 to 2"):
        request.respond(200, body=b"abc", cut_after=3)
    request.respond(201, json_body={"ok": True}, headers={"Content-Type": "application/problem+json"})
    response = client.getresponse()
    assert (response.status, response.reason, response.read()) == (201, "Created", b'{"ok": true}')
    assert response.getheader("Content-Type") == "application/problem+json"  # the test's own type is kept
    client.close()


def test_handshake_failures_are_recorded_with_their_reason(https_server1):
    # A client that does not trust the server's certificate.
    distrustful = ssl.create_default_context()
    with pytest.raises(ssl.SSLCertVerificationError):
        distrustful.wrap_socket(
            socket.create_connection(("127.0.0.1", https_server1.port)), server_hostname="localhost"
        )
    failure = https_server1.wait_for_handshake_failure()
    assert "UNKNOWN_CA" in failure.attributes["error"].upper()
    assert https_server1.wait_for_client_hello().server_name == "localhost"

    # A client that speaks plain HTTP to the TLS port: no ClientHello to record.
    start = https_server1.journal.last_seq
    with raw_request(https_server1.port, b"GET / HTTP/1.1\r\nHost: x\r\n\r\n"):
        assert https_server1.wait_for_handshake_failure().seq > start
    assert not [r for r in https_server1.journal.records(start) if r.type == "tls.client_hello"]


def test_closing_the_server_during_a_tls_handshake_is_not_a_harness_failure(journal, ca):
    # A test's teardown can close the server while a client is in the middle
    # of its TLS handshake. That ends the handshake. It must not count as a
    # failure of the harness, which would fail every later test in the run.
    server: HttpServer

    class ClosedDuringHandshake(ssl.SSLSocket):
        def do_handshake(self, block=False):
            closer = threading.Thread(target=server.close)
            closer.start()
            time.sleep(0.5)  # the server shuts its connections down at once
            super().do_handshake(block)

    context = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
    ca.issue_cert("localhost").configure_cert(context)
    context.sslsocket_class = ClosedDuringHandshake
    server = HttpServer(journal, name="closing", ssl_context=context)
    try:
        client_context = ssl.create_default_context()
        ca.configure_trust(client_context)

        def connect() -> None:
            try:
                with socket.create_connection(("127.0.0.1", server.port), timeout=5) as sock:
                    client_context.wrap_socket(sock, server_hostname="localhost")
            except OSError:
                pass  # the server went away

        client = threading.Thread(target=connect)
        client.start()
        failure = server.wait_for_handshake_failure()
        assert failure.attributes["error"] == "stopped by harness"
        client.join(5)
    finally:
        server.close()
    journal.check()  # no background failure


def test_tls_expectations_on_the_wrong_kind_of_server(plain, https_server1, ca):
    with pytest.raises(HarnessError, match="does not use TLS"):
        plain.wait_for_handshake_failure()
    with pytest.raises(HarnessError, match="does not use TLS"):
        plain.wait_for_client_hello()
    context = ssl.create_default_context()
    ca.configure_trust(context)
    with context.wrap_socket(socket.create_connection(("127.0.0.1", https_server1.port)),
                             server_hostname="localhost"):  # fmt: skip
        with pytest.raises(ExpectationFailed, match="the TLS handshake succeeded"):
            https_server1.wait_for_handshake_failure()


def test_a_cut_off_response_and_a_dropped_connection(plain):
    sock = raw_request(plain.port, b"GET /a HTTP/1.1\r\nHost: x\r\n\r\n")
    plain.wait_for_http_request().respond(200, body=b"0123456789", cut_after=4)
    data = read_all(sock)
    assert data.endswith(b"\r\n\r\n0123") and b"Content-Length: 10" in data
    sock = raw_request(plain.port, b"GET /b HTTP/1.1\r\nHost: x\r\n\r\n")
    plain.wait_for_http_request().respond(200, body=b"abc", cut_after=0)
    assert read_all(sock).endswith(b"\r\n\r\n")
    sock = raw_request(plain.port, b"GET /c HTTP/1.1\r\nHost: x\r\n\r\n")
    plain.wait_for_http_request().drop_connection()
    assert read_all(sock) == b""


def test_chunked_bodies_both_ways_and_cut_short(plain):
    client = http.client.HTTPConnection("127.0.0.1", plain.port, timeout=5)
    client.request("POST", "/up", body=iter([b"ab", b"cde"]), headers={"Transfer-Encoding": "chunked"},
                   encode_chunked=True)  # fmt: skip
    upload = plain.wait_for_http_request()
    assert upload.body == upload.record.body == b"abcde"
    upload.respond(204)
    client.getresponse().read()

    client.request("GET", "/down")
    plain.wait_for_http_request().respond(200, body=b"0123456789", headers={"Transfer-Encoding": "chunked"})
    response = client.getresponse()
    assert response.getheader("Transfer-Encoding") == "chunked" and response.getheader("Content-Length") is None
    assert response.read() == b"0123456789"

    client.request("GET", "/cut")
    plain.wait_for_http_request().respond(
        200, body=b"0123456789", headers={"Transfer-Encoding": "chunked"}, cut_after=4
    )
    with pytest.raises(http.client.IncompleteRead) as cut:
        client.getresponse().read()
    assert cut.value.partial == b"0123"
    client.close()


def test_waiting_for_a_new_request_while_one_is_unanswered_warns(plain):
    # The client of an unanswered request is usually waiting for the answer,
    # not sending a new request: a test that waits anyway passes by luck (E-16).
    first_client = raw_request(plain.port, b"GET /first HTTP/1.1\r\nHost: x\r\n\r\n")
    first = plain.wait_for_http_request()
    second_client = raw_request(plain.port, b"GET /second HTTP/1.1\r\nHost: x\r\n\r\n")
    with pytest.warns(UnansweredRequestWarning, match=f"#{first.record.seq} GET /first is unanswered"):
        second = plain.wait_for_http_request()

    # Once it's answered, or left unanswered on purpose, there's no warning.
    first.respond(204)
    second.leave_unanswered()
    third_client = raw_request(plain.port, b"GET /third HTTP/1.1\r\nHost: x\r\n\r\n")
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        plain.wait_for_http_request().respond(204)
    for client in (first_client, second_client, third_client):
        client.close()


def test_a_wait_does_not_look_through_the_answered_requests(plain, monkeypatch):
    # Counted, not timed: with a look at each earlier request, every wait of a
    # long test takes longer than the one before.
    looks = []
    pending = http_module.Request.pending.fget
    monkeypatch.setattr(http_module.Request, "pending", property(lambda r: looks.append(r) or pending(r)))
    unanswered_client = raw_request(plain.port, b"GET /unanswered HTTP/1.1\r\nHost: x\r\n\r\n")
    unanswered = plain.wait_for_http_request()
    client = http.client.HTTPConnection("127.0.0.1", plain.port, timeout=5)
    for _ in range(50):
        client.request("GET", "/answered")
        with pytest.warns(UnansweredRequestWarning) as caught:
            plain.wait_for_http_request().respond(204)
        client.getresponse().read()
        # The one that is still unanswered is named each time, and only that one.
        # Python's own warnings about what earlier tests left open can come at any time.
        (warning,) = [w for w in caught if w.category is UnansweredRequestWarning]
        assert f"while #{unanswered.record.seq} GET /unanswered is unanswered" in str(warning.message)
    assert len(looks) <= 2 * 50
    client.close()
    unanswered_client.close()


def test_keep_alive_and_100_continue(plain):
    sock = raw_request(plain.port, b"GET /1 HTTP/1.1\r\nHost: x\r\n\r\n")
    first = plain.wait_for_http_request()
    assert first.peer_certificate is None  # plain HTTP has no client certificate
    first.respond(204)
    sock.sendall(b"PUT /2 HTTP/1.1\r\nHost: x\r\nContent-Length: 2\r\nExpect: 100-continue\r\n\r\n")
    informational = plain.journal.wait(lambda r: r.type == "http.informational" and r.channel == "plain",
                                       after=0, timeout=5)  # fmt: skip
    assert informational.attributes["status"] == 100
    sock.sendall(b"ok")
    second = plain.wait_for_http_request()
    assert (second.target, second.body) == ("/2", b"ok")
    second.respond(599)  # not a standard status: no reason phrase
    sock.close()


def test_too_large_and_broken_requests_end_the_connection(plain, monkeypatch):
    plain.max_body_bytes = 10
    sock = raw_request(plain.port, b"POST /big HTTP/1.1\r\nHost: x\r\nContent-Length: 20\r\n\r\n" + b"z" * 20)
    with pytest.raises(ExpectationFailed, match="request body is larger than 10 bytes"):
        plain.wait_for_http_request()
    sock.close()

    # The client resets the connection in the middle of a request.
    sock = raw_request(plain.port, b"POST /reset HTTP/1.1\r\nHost: x\r\nContent-Length: 5\r\n\r\nab")
    time.sleep(0.1)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
    sock.close()
    closed = plain.journal.wait(
        lambda r: r.type == "tcp.closed" and r.channel == "plain"
        and str(r.attributes.get("reason", "")).startswith("connection error"),
        after=0, timeout=5,
    )  # fmt: skip
    assert closed is not None


def test_traffic_while_open_and_on_platforms_without_tcp_info(plain, monkeypatch):
    sock = raw_request(plain.port, b"GET / HTTP/1.1\r\nHost: x\r\n\r\n")
    plain.wait_for_http_request().respond(204)
    assert plain.traffic().sent > 0  # the connection is still open
    monkeypatch.setattr(http_module, "wire_traffic", lambda sock: None)
    plain._peers[0].final_traffic = None
    with pytest.raises(HarnessError, match="cannot count bytes"):
        plain.traffic()
    sock.close()


def test_wire_traffic_needs_tcp_info(monkeypatch):
    class ShortInfo:
        def getsockopt(self, *args):
            return b"\x00" * 100

    assert http_module.wire_traffic(ShortInfo()) is None
    monkeypatch.delattr(socket, "TCP_INFO")
    assert http_module.wire_traffic(ShortInfo()) is None


def test_reason_phrases_and_certificates_without_cryptography(monkeypatch):
    assert http_module._reason(503) == b"Service Unavailable"
    assert http_module._reason(599) == b""
    monkeypatch.setitem(sys.modules, "cryptography", None)
    assert set(http_module.describe_certificate(b"\x30\x00")) == {"sha256"}


def test_a_connection_that_cannot_be_recorded_fails_the_run(tmp_path, monkeypatch):
    own = Journal(tmp_path / "own.db")
    original = own.append

    def append(kind, type, **fields):
        if type == "tcp.accepted":
            raise OSError("disk full")
        return original(kind, type, **fields)

    monkeypatch.setattr(own, "append", append)
    server = HttpServer(own, name="broken")
    socket.create_connection(("127.0.0.1", server.port)).close()
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        try:
            own.check()
        except HarnessError:
            break
        time.sleep(0.02)
    else:
        pytest.fail("the failure was not reported")
    server.close()
    server.close()  # closing twice is harmless
    own.close()
