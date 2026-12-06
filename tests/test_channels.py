"""Tests of the process, proxy and directory channels themselves."""

from __future__ import annotations

import socket
import sys
import textwrap
import threading
import time

import pytest

from tiny_test_harness import (
    Directory,
    DutProcess,
    ExpectationFailed,
    HttpServer,
    TcpProxy,
    Traffic,
    expect_data_at_most,
)  # fmt: skip


def python(code: str) -> list[str]:
    return [sys.executable, "-c", code]


LOGGER = textwrap.dedent("""
    import json, signal, sys, time
    def log(event, **fields):
        print(json.dumps({"event": event, **fields}), file=sys.stderr, flush=True)
    signal.signal(signal.SIGTERM, lambda *_: (log("stopping"), sys.exit(0)))
    log("started", answer=42)
""")


def test_process_records_log_events_and_exit(journal):
    with DutProcess(journal, python(LOGGER + "time.sleep(30)"), name="dut") as dut:
        dut.start()
        assert dut.wait_for_log("started", answer=42)["answer"] == 42
        exit = dut.stop()
        assert exit.code == 0 and exit.expected
        dut.wait_for_log("stopping")


def test_process_that_exits_unasked_fails_on_close(journal):
    dut = DutProcess(journal, python(LOGGER + "sys.exit(3)"), name="dut")
    dut.start()
    assert dut.wait_for_exit().code == 3
    with pytest.raises(ExpectationFailed, match="exited without being asked to, with code 3"):
        dut.close()


def test_exit_the_test_expects_is_not_a_crash(journal):
    with DutProcess(journal, python(LOGGER + "sys.exit(2)"), name="dut") as dut:
        dut.start()
        assert dut.wait_for_exit(code=2).code == 2
    checks = [r for r in journal.records() if r.type == "expect.passed" and r.channel == "dut"]
    assert checks[-1].attributes["expected"] == "exit with code 2"


def test_exit_with_another_code_fails(journal):
    dut = DutProcess(journal, python(LOGGER + "sys.exit(3)"), name="dut")
    dut.start()
    with pytest.raises(ExpectationFailed, match="expected exit with code 2, but it exited with code 3"):
        dut.wait_for_exit(code=2)
    with pytest.raises(ExpectationFailed, match="exited without being asked to"):
        dut.close()


def test_log_lines_outside_the_contract_fail_on_close(journal):
    code = LOGGER + "print('Traceback (most recent call last):', file=sys.stderr)"
    dut = DutProcess(journal, python(code), name="dut")
    dut.start()
    dut.wait_for_exit()
    with pytest.raises(ExpectationFailed, match="1 log lines that break the contract"):
        dut.close()


def test_an_application_that_logs_plain_text_can_opt_out_of_the_contract(journal):
    # Many applications log plain text to stderr. With log_contract=False,
    # those lines are recorded and can be checked, and JSON events in the
    # same stream still work.
    code = LOGGER + textwrap.dedent("""
        print("INFO starting up, version 2.1", file=sys.stderr, flush=True)
        log("ready", port=8080)
        print("WARN disk 91% full", file=sys.stderr, flush=True)
    """)
    with DutProcess(journal, python(code), name="app", log_contract=False) as app:
        app.start()
        assert app.wait_for_line("starting up").attributes["line"] == "INFO starting up, version 2.1"
        assert app.wait_for_log("ready")["port"] == 8080
        assert app.wait_for_line("WARN").attributes["line"] == "WARN disk 91% full"
        app.wait_for_exit(code=0)
        assert [r.attributes["line"] for r in app.log_lines("disk")] == ["WARN disk 91% full"]
    # Closing passes: the plain-text lines don't break a contract.


def test_killed_process_is_an_expected_exit(journal):
    with DutProcess(journal, python(LOGGER + "time.sleep(30)"), name="dut") as dut:
        dut.start()
        dut.wait_for_log("started")
        assert dut.kill().code == -9
        dut.expect_no_log("stopping", duration=0.2)


@pytest.fixture
def echo_server():
    """A TCP server that sends back what it receives."""
    server = socket.create_server(("127.0.0.1", 0))

    def serve() -> None:
        while True:
            try:
                sock, _ = server.accept()
            except OSError:
                return
            threading.Thread(target=echo, args=(sock,), daemon=True).start()

    def echo(sock: socket.socket) -> None:
        with sock:
            while data := sock.recv(1024):
                sock.sendall(data)

    threading.Thread(target=serve, daemon=True).start()
    yield server.getsockname()[1]
    server.shutdown(socket.SHUT_RDWR)
    server.close()


def test_proxy_forwards_holds_and_drops(journal, echo_server):
    with TcpProxy(journal, "127.0.0.1", echo_server) as proxy:
        with socket.create_connection(("127.0.0.1", proxy.port), timeout=2) as client:
            proxy.wait_for_connection()
            client.sendall(b"one")
            assert client.recv(10) == b"one"

            proxy.hold("to_client")
            client.sendall(b"two")
            client.settimeout(0.3)
            with pytest.raises(TimeoutError):
                client.recv(10)
            proxy.release()
            client.settimeout(2)
            assert client.recv(10) == b"two"

            proxy.drop_connections()
            assert client.recv(10) == b""


def test_proxy_records_refused_attempts(journal, echo_server):
    with TcpProxy(journal, "127.0.0.1", echo_server) as proxy:
        proxy.refuse_connections()
        # The reset can arrive before connect() has returned, on a busy
        # machine, so it may surface there or at the first read.
        with pytest.raises(ConnectionResetError):
            with socket.create_connection(("127.0.0.1", proxy.port), timeout=2) as client:
                client.recv(10)
        assert proxy.wait_for_attempt().type == "tcp.refused"
        proxy.accept_connections()
        with socket.create_connection(("127.0.0.1", proxy.port), timeout=2):
            assert proxy.wait_for_attempt().type == "tcp.connected"
        assert [r.type for r in proxy.attempts()] == ["tcp.refused", "tcp.connected"]


def counted(channel, expected: Traffic) -> bool:
    """The proxy counts a chunk just after forwarding it, so allow a moment."""
    deadline = time.monotonic() + 2
    while channel.traffic() != expected and time.monotonic() < deadline:
        time.sleep(0.01)
    return channel.traffic() == expected


def test_proxy_counts_data_on_open_and_closed_connections(journal, echo_server):
    start = journal.last_seq
    with TcpProxy(journal, "127.0.0.1", echo_server) as proxy:
        with socket.create_connection(("127.0.0.1", proxy.port), timeout=2) as client:
            client.sendall(b"x" * 1000)
            echoed = b""
            while len(echoed) < 1000:  # the echo may arrive in parts
                echoed += client.recv(2000)
            assert counted(proxy, Traffic(sent=1000, received=1000))
        with socket.create_connection(("127.0.0.1", proxy.port), timeout=2) as client:
            client.sendall(b"y" * 10)
            assert client.recv(10) == b"y" * 10
            assert counted(proxy, Traffic(sent=1010, received=1010))

        assert expect_data_at_most(journal, proxy, total=2020).total == 2020
        with pytest.raises(ExpectationFailed, match="sent 1,010 B > 1,000 B"):
            expect_data_at_most(journal, proxy, sent=1000, received=5000)
    checks = [r for r in journal.records(start) if r.type.startswith("expect.") and "data" in r.attributes]
    assert [r.type for r in checks] == ["expect.passed", "expect.failed"]
    assert checks[1].attributes["data"] == {
        "channels": ["link"], "sent": 1010, "received": 1010,
        "limits": {"sent": 1000, "received": 5000},
    }  # fmt: skip


def test_http_server_counts_bytes_on_the_wire(journal):
    request = b"POST /x HTTP/1.1\r\nHost: a\r\nContent-Length: 500\r\n\r\n" + b"z" * 500
    with HttpServer(journal, name="api") as server:
        with socket.create_connection(("127.0.0.1", server.port), timeout=2) as client:
            client.sendall(request)
            server.wait_for_http_request().respond(200, body=b"k" * 300)
            response = b""
            while not response.endswith(b"k" * 300):
                response += client.recv(4096)
        closed = journal.wait(lambda r: r.type == "tcp.closed" and r.channel == "api", after=0, timeout=2)
        assert closed.attributes["bytes_to_server"] == len(request)
        assert closed.attributes["bytes_to_client"] == len(response)
        assert server.traffic() == Traffic(sent=len(request), received=len(response))


def test_a_written_file_is_seen_even_if_deleted_at_once(journal, tmp_path):
    with Directory(journal, tmp_path, poll_interval=60) as directory:
        directory.write("a.json", {"a": 1})
        (tmp_path / "a.json").unlink()  # as a DUT could, before any check
        created = directory.wait_for_change("a.json", "created")
        assert created.json() == {"a": 1}
        directory.close()
        directory.wait_for_change("a.json", "deleted")


def test_wait_for_changes_accepts_any_order(journal, tmp_path):
    with Directory(journal, tmp_path) as directory:
        for name in ("a", "b", "c"):
            directory.write(name, name)
        for name in ("c", "a", "b"):
            (tmp_path / name).unlink()
        changes = directory.wait_for_changes(["a", "b", "c"], "deleted")
        assert [c.name for c in changes] == ["a", "b", "c"]
        with pytest.raises(ExpectationFailed, match="found 0 of 1"):
            directory.wait_for_changes(["a"], "deleted", timeout=0.1)


def test_expect_no_change_fails_on_a_change(journal, tmp_path):
    with Directory(journal, tmp_path) as directory:
        directory.expect_no_change(duration=0.1)
        directory.write("a", "x")
        with pytest.raises(ExpectationFailed, match="expected no file"):
            directory.expect_no_change(change="created", duration=0.1)
