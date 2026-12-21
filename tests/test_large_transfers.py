"""Large HTTP bodies: firmware downloads and diagnostics uploads of 100 MB
(E-11). They are sent without holding the journal, a slow but steady client
may take as long as it needs, and the journal keeps only their start."""

from __future__ import annotations

import hashlib
import socket
import threading
import time

import pytest

from tiny_test_harness import ExpectationFailed, HttpServer
from tiny_test_harness import http_server as http_module

MB = 1024 * 1024


@pytest.fixture
def server(journal):
    with HttpServer(journal, name="updates") as server:
        yield server


def get(port: int, target: str) -> socket.socket:
    sock = socket.create_connection(("127.0.0.1", port), timeout=10)
    sock.sendall(f"GET {target} HTTP/1.1\r\nHost: x\r\n\r\n".encode())
    return sock


def read_response(sock: socket.socket, pause_every: int = 0, pause: float = 0.0) -> bytes:
    """Read one response's body, pausing after every `pause_every` bytes."""
    data = b""
    while b"\r\n\r\n" not in data:
        data += sock.recv(65536)
    head, _, body = data.partition(b"\r\n\r\n")
    length = int(
        next(line for line in head.split(b"\r\n") if line.lower().startswith(b"content-length")).split(b":")[1]
    )
    received = bytearray(body)
    next_pause = pause_every
    while len(received) < length:
        received += sock.recv(min(1 * MB, length - len(received)))
        if pause_every and len(received) >= next_pause:
            time.sleep(pause)
            next_pause += pause_every
    return bytes(received)


def test_a_100_mb_firmware_download_and_upload(server, journal):
    firmware = bytes(range(256)) * (100 * MB // 256)
    sock = get(server.port, "/firmware/2.0.bin")
    request = server.wait_for_http_request()
    received = {}
    reader = threading.Thread(target=lambda: received.update(body=read_response(sock)))
    reader.start()
    response = request.respond(200, body=firmware)
    reader.join(30)
    sock.close()
    assert hashlib.sha256(received["body"]).digest() == hashlib.sha256(firmware).digest()
    # The journal keeps the start of the body, and describes the rest.
    assert len(response.body) == http_module.RECORDED_BODY_BYTES
    assert response.attributes["truncated"] and response.attributes["body_bytes"] == 100 * MB
    assert response.attributes["body_sha256"] == hashlib.sha256(firmware).hexdigest()
    sent = journal.wait(lambda r: r.type == "http.response_sent", after=response.seq, timeout=5)
    assert sent.attributes["body_bytes_sent"] == 100 * MB

    # A diagnostics upload of the same size.
    upload = socket.create_connection(("127.0.0.1", server.port), timeout=10)
    upload.sendall(f"POST /diagnostics HTTP/1.1\r\nHost: x\r\nContent-Length: {100 * MB}\r\n\r\n".encode())
    upload.sendall(firmware)
    request = server.wait_for_http_request(timeout=30)
    assert request.body == firmware  # all of it, for the test
    assert len(request.record.body) == http_module.RECORDED_BODY_BYTES  # the start, for the journal
    assert request.record.attributes["body_bytes"] == 100 * MB
    request.respond(204)
    upload.close()


def test_a_slow_download_takes_as_long_as_it_needs_and_holds_nothing_else(server, journal, monkeypatch):
    monkeypatch.setattr(http_module, "SEND_TIMEOUT", 0.5)  # the longest a client may take no data
    body = b"x" * (20 * MB)
    sock = get(server.port, "/firmware/2.0.bin")
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 64 * 1024)
    request = server.wait_for_http_request()

    # Meanwhile, another channel keeps recording. Each record must get in at once.
    delays, stop = [], threading.Event()

    def other_channel() -> None:
        while not stop.is_set():
            started = time.monotonic()
            journal.append("lifecycle", "probe", channel="other")
            delays.append(time.monotonic() - started)
            time.sleep(0.02)

    probe = threading.Thread(target=other_channel)
    probe.start()
    received = {}
    # The reader pauses for most of the send time limit, so that a send that
    # held the journal while the client paused would hold up other records
    # for longer than they may wait (#48).
    reader = threading.Thread(target=lambda: received.update(body=read_response(sock, 2 * MB, 0.4)))
    reader.start()
    started = time.monotonic()
    request.respond(200, body=body)
    took = time.monotonic() - started
    reader.join(30)
    stop.set()
    probe.join()
    sock.close()
    assert received["body"] == body
    assert took > 3 * http_module.SEND_TIMEOUT, took  # much longer than the limit, in total
    # And no other record had to wait for it. 0.25 s leaves a busy CI runner
    # its pauses (0.11 s seen), and is still well below the reader's.
    assert max(delays) < 0.25, max(delays)


def test_a_client_that_stops_reading_fails_the_send(server, journal, monkeypatch):
    monkeypatch.setattr(http_module, "SEND_TIMEOUT", 0.5)
    sock = get(server.port, "/firmware/2.0.bin")
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 64 * 1024)
    request = server.wait_for_http_request()
    with pytest.raises(ExpectationFailed, match="could not send the response"):
        request.respond(200, body=b"x" * (20 * MB))  # the client never reads it
    failed = journal.wait(lambda r: r.type == "http.send_failed", after=request.record.seq, timeout=5)
    assert 0 < failed.attributes["body_bytes_sent"] < 20 * MB
    sock.close()


def test_bodies_can_be_recorded_in_full(journal):
    # REC-10: a size limit is configurable, and without one, bodies are whole.
    with HttpServer(journal, name="full", body_record_limit=None) as server:
        upload = socket.create_connection(("127.0.0.1", server.port), timeout=10)
        body = b"y" * (2 * MB)
        upload.sendall(f"POST /raw HTTP/1.1\r\nHost: x\r\nContent-Length: {len(body)}\r\n\r\n".encode() + body)
        request = server.wait_for_http_request()
        assert request.record.body == body and "body_bytes" not in request.record.attributes
        request.respond(204)
        upload.close()
