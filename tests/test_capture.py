"""Whatever a device sends is recorded, also what can't be decoded, and
capture goes on after it (CH-3, LOG-6)."""

from __future__ import annotations

import hashlib
import os
import socket
import sys

import pytest

from tiny_test_harness import DutProcess, ExpectationFailed, HttpServer, Journal, SerialLog

CORRUPT = {
    "bytes that aren't text": b'{"event": "co\xff\xfe\x00nn"}',
    "JSON cut short": b'{"event": "conn", "state": ',
    "another JSON value": b"3",
    "nested too deeply": b"[" * 3000,
}


def compact(line: bytes) -> dict | None:
    """The guide's decoder: "~I conn.state 3". It raises ValueError for a
    line whose number is corrupt."""
    if not line.startswith(b"~I "):
        return None
    name, *values = line[3:].decode().split()
    return {"event": name, "values": [int(v) for v in values]}


@pytest.fixture
def own_journal(tmp_path):
    journal = Journal(tmp_path / "own.db")
    yield journal
    journal.close()


@pytest.fixture
def pty():
    master, slave = os.openpty()
    yield master, os.ttyname(slave)
    os.close(master)
    os.close(slave)


def recorded(journal, type: str) -> list:
    return [r for r in journal.records() if r.type == type]


@pytest.mark.parametrize("line", CORRUPT.values(), ids=CORRUPT)
def test_a_corrupt_serial_line_is_recorded_and_the_next_event_is_read(own_journal, pty, line):
    master, path = pty
    log = SerialLog(own_journal, path)
    log.open()
    os.write(master, line + b"\n")
    os.write(master, b'{"event": "boot"}\n')
    log.wait_for_log("boot", timeout=2)
    assert [r.body for r in recorded(own_journal, "log.invalid")] == [line]
    with pytest.raises(ExpectationFailed, match="1 log lines that are not events"):
        log.close()


@pytest.mark.parametrize("line", [b"~I conn.state 3x", b"~I conn.st\xffte 3"], ids=["value", "name"])
def test_a_line_that_the_decoder_fails_on_does_not_stop_a_serial_log(own_journal, pty, line):
    master, path = pty
    log = SerialLog(own_journal, path, decoder=compact)
    log.open()
    os.write(master, line + b"\n~I conn.state 4\n")
    assert log.wait_for_log("conn.state", timeout=2)["values"] == [4]
    assert [r.body for r in recorded(own_journal, "log.invalid")] == [line]
    with pytest.raises(ExpectationFailed):
        log.close()


def test_a_line_that_the_decoder_fails_on_does_not_stop_a_process_log(own_journal):
    code = "import sys; sys.stderr.write('~I conn.state 3x\\n~I conn.state 4\\n')"
    dut = DutProcess(own_journal, [sys.executable, "-c", code], decoder=compact)
    dut.start()
    assert dut.wait_for_log("conn.state", timeout=2)["values"] == [4]
    dut.wait_for_exit(code=0)
    with pytest.raises(ExpectationFailed, match=r"conn.state 3x  \(the decoder failed: ValueError: invalid literal"):
        dut.close()


def test_plain_text_keeps_its_original_bytes(own_journal, pty):
    master, path = pty
    line = b"temp \xb0C \xff"
    with SerialLog(own_journal, path, plain_lines=True) as log:
        os.write(master, line + b"\n")
        assert log.wait_for_line("temp").body == line
        os.write(master, "20 °C\n".encode())
        assert log.wait_for_line("20 °C").body is None  # the text says it all


def test_plain_lines_that_a_decoder_fails_on_say_so_and_do_not_fail_the_test(own_journal, pty):
    master, path = pty
    with SerialLog(own_journal, path, decoder=compact, plain_lines=True) as log:
        os.write(master, b"~I conn.state 3x\n")
        assert log.wait_for_line("3x").attributes["error"].startswith("ValueError: invalid literal")


def test_an_event_keeps_the_line_it_was_decoded_from(own_journal, pty):
    master, path = pty
    with SerialLog(own_journal, path, decoder=compact) as log:
        os.write(master, b"~I conn.state 4\n")
        assert log.wait_for_log("conn.state").record.body == b"~I conn.state 4"


@pytest.mark.parametrize(
    "data",
    [b"not http \xff\r\n\r\n", b"POST / HTTP/1.1\r\nHost: h\r\nContent-Length: 9\r\n\r\nhi"],
    ids=["malformed", "incomplete"],
)
def test_an_invalid_http_request_is_recorded_with_its_bytes(own_journal, data):
    with HttpServer(own_journal) as server:
        with socket.create_connection(("127.0.0.1", server.port)) as client:
            client.sendall(data)
            client.shutdown(socket.SHUT_WR)
            with pytest.raises(ExpectationFailed, match="invalid request"):
                server.wait_for_http_request(timeout=2)
    [record] = recorded(own_journal, "http.invalid_request")
    assert record.attributes["error"]
    assert record.body == data


def test_an_invalid_request_after_a_valid_one_is_recorded_without_it(own_journal):
    valid = b"GET / HTTP/1.1\r\nHost: h\r\n\r\n"
    with HttpServer(own_journal) as server:
        with socket.create_connection(("127.0.0.1", server.port)) as client:
            client.sendall(valid + b"not http\r\n\r\n")
            server.wait_for_http_request().respond(204)
            with pytest.raises(ExpectationFailed, match="invalid request"):
                server.wait_for_http_request(timeout=2)
    [record] = recorded(own_journal, "http.invalid_request")
    assert record.body == b"not http\r\n\r\n"


@pytest.mark.parametrize(("limit", "kept"), [(100_000, 64 * 1024), (None, None)], ids=["shortened", "no limit"])
def test_a_large_invalid_request_is_shortened_as_a_body_is(own_journal, limit, kept):
    data = b"POST / HTTP/1.1\r\nHost: h\r\nContent-Length: 400000\r\n\r\n" + b"x" * 300_000
    with HttpServer(own_journal, body_record_limit=limit) as server:
        with socket.create_connection(("127.0.0.1", server.port)) as client:
            client.sendall(data)
            client.shutdown(socket.SHUT_WR)
            with pytest.raises(ExpectationFailed, match="invalid request"):
                server.wait_for_http_request(timeout=2)
    [record] = recorded(own_journal, "http.invalid_request")
    assert record.body == data[:kept]
    if limit:
        assert record.attributes["truncated"]
        assert record.attributes["body_bytes"] == len(data)
        assert record.attributes["body_sha256"] == hashlib.sha256(data).hexdigest()
