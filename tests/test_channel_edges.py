"""Edge cases of the channels: wrong arguments, races the harness must
survive, and background failures that must fail the run (REC-7)."""

from __future__ import annotations

import contextlib
import socket
import sys
import time

import pytest

from tiny_test_harness import (
    Directory,
    DutProcess,
    ExpectationFailed,
    HarnessError,
    Journal,
    TcpProxy,
    expect_data_at_most,
)  # fmt: skip
from tiny_test_harness.files import MAX_CONTENT_BYTES
from tiny_test_harness.journal import Record
from tiny_test_harness.mqtt_proxy import MqttProxy
from tiny_test_harness.selectors import matches, topic_matches, value_of
from tiny_test_harness.tcp_proxy import _reset, refuse_itself, reserve


@pytest.fixture
def own(tmp_path):
    """A journal of its own, so a deliberate failure doesn't fail the run."""
    journal = Journal(tmp_path / "own.db")
    yield journal
    journal.close()


def fail_on(journal: Journal, type: str, monkeypatch) -> None:
    """Make storing records of this type fail, as a full disk would."""
    original = journal.append

    def append(kind, record_type, **fields):
        if record_type == type:
            raise OSError("disk full")
        return original(kind, record_type, **fields)

    monkeypatch.setattr(journal, "append", append)


def wait_for_failure(journal: Journal) -> None:
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        try:
            journal.check()
        except HarnessError:
            return
        time.sleep(0.02)
    pytest.fail("the background failure was not reported")


def python(code: str) -> list[str]:
    return [sys.executable, "-c", code]


# --- Processes ------------------------------------------------------------------

LOG = 'import json, sys; print(json.dumps({"event": "ready", "n": 1}), file=sys.stderr, flush=True)'


def test_log_events_expose_their_fields_and_can_be_listed(journal):
    with DutProcess(journal, python(LOG + "; import time; time.sleep(30)"), name="dut") as dut:
        dut.start()
        event = dut.wait_for_log("ready")
        assert (event.event, event.fields["n"], event.get("missing", "x")) == ("ready", 1, "x")
        assert [e.event for e in dut.log_events("ready")] == ["ready"]
        with pytest.raises(RuntimeError, match="already running"):
            dut.start()
        dut.stop()
        with pytest.raises(RuntimeError, match="is not running"):
            dut.stop()


def test_a_process_that_ignores_sigterm_is_killed_after_the_time_limit(journal):
    code = "import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); print('up', flush=True); time.sleep(30)"
    dut = DutProcess(journal, python(code), name="stubborn")
    dut.start()
    journal.wait(lambda r: r.type == "dut.stdout" and r.channel == "stubborn", after=0, timeout=5)
    with pytest.raises(ExpectationFailed):
        dut.stop(timeout=0.3)
    # The harness killed it, so the process is gone, and the exit was asked for.
    assert dut.wait_for_exit(timeout=5).code == -9
    dut.close()


@pytest.mark.parametrize("close_or_reset", ["close", "reset"])
def test_a_process_that_exits_just_before_it_is_stopped_is_reported_as_a_crash(
    journal, monkeypatch, tmp_path, close_or_reset
):
    """It still runs when close() or reset() begins, and has ended by itself
    when the harness comes to stop it."""
    go = tmp_path / "go"
    code = f"import pathlib, sys, time\nwhile not pathlib.Path({str(go)!r}).exists(): time.sleep(0.01)\nsys.exit(3)"
    dut = DutProcess(journal, python(code))
    dut.start()
    first = dut._process
    end = dut._end

    def ends_first(*arguments):
        go.touch()
        first.wait(5)
        return end(*arguments)

    monkeypatch.setattr(dut, "_end", ends_first)
    if close_or_reset == "reset":
        assert dut.reset().attributes["run"] == 2
        assert dut.wait_for_exit(timeout=5, code=3)  # the second run's, expected
    with pytest.raises(ExpectationFailed, match="exited without being asked to, with code 3$"):
        dut.close()
    with pytest.raises(RuntimeError, match="is not running"):
        dut.stop()


@pytest.mark.parametrize("record_type", ["log.event", "dut.stdout", "dut.exited"])
def test_a_process_record_that_cannot_be_stored_fails_the_run(own, monkeypatch, record_type):
    fail_on(own, record_type, monkeypatch)
    dut = DutProcess(own, python(LOG + "; print('out', flush=True)"), name="dut")
    dut.start()
    wait_for_failure(own)
    try:
        dut.close()
    except (ExpectationFailed, HarnessError):
        pass


# --- Directories ------------------------------------------------------------------


def test_file_changes_report_bad_content_and_bad_arguments(journal, tmp_path):
    with Directory(journal, tmp_path, name="dir") as directory:
        directory.write("a.json", b"not json")
        created = directory.wait_for_change("a.json", "created")
        assert created.change == "created"
        with pytest.raises(ExpectationFailed, match="is not valid JSON"):
            created.json()
        directory.delete("a.json")
        deleted = directory.wait_for_change("a.json", "deleted")
        with pytest.raises(ExpectationFailed, match="no content was recorded"):
            deleted.json()
        for call in (lambda: directory.wait_for_change("a", "renamed"),
                     lambda: directory.wait_for_changes(["a"], "renamed"),
                     lambda: directory.expect_no_change("a", "renamed", duration=0)):  # fmt: skip
            with pytest.raises(ValueError, match="change must be one of"):
                call()


def test_changes_made_by_others_are_seen_and_large_files_are_truncated(journal, tmp_path):
    (tmp_path / "sub.json").mkdir()  # matches the pattern, but is not a file
    with Directory(journal, tmp_path, name="dir", pattern="*.json") as directory:
        (tmp_path / ".hidden.json").write_text("{}")  # hidden files are skipped
        (tmp_path / "big.json").write_bytes(b"x" * (MAX_CONTENT_BYTES + 10))
        big = directory.wait_for_change("big.json", "created")
        assert len(big.content) == MAX_CONTENT_BYTES and big.record.attributes["truncated"]
        assert directory.names() == ["big.json"]


def test_a_file_the_test_replaces_and_the_dut_deletes_at_once_is_still_recorded(journal, tmp_path, monkeypatch):
    with Directory(journal, tmp_path, name="dir", poll_interval=60) as directory:
        directory.write("a.json", {"v": 1})
        directory.wait_for_change("a.json", "created")
        check_one = directory._check_one

        def deleted_first(name, written):  # the DUT wins the race, for certain
            (tmp_path / name).unlink(missing_ok=True)
            check_one(name, written)

        monkeypatch.setattr(directory, "_check_one", deleted_first)
        directory.write("a.json", {"v": 2})
        modified = directory.wait_for_change("a.json", "modified")
        assert modified.json() == {"v": 2}
        directory.wait_for_change("a.json", "deleted")


def test_a_file_the_test_rewrites_is_replaced_or_changed_in_place(journal, tmp_path):
    # A DUT that holds the file open sees the difference: by default the test
    # renames a new file over the old one, but it can also rewrite it in place.
    with Directory(journal, tmp_path, name="dir") as directory:
        directory.write("a.json", {"v": 1})
        directory.wait_for_change("a.json", "created")
        directory.write("a.json", {"v": 2})
        replaced = directory.wait_for_change("a.json", "modified")
        directory.write("a.json", {"v": 3}, atomic=False)
        rewritten = directory.wait_for_change("a.json", "modified")
    assert (replaced.json(), replaced.record.attributes["replaced"]) == ({"v": 2}, True)
    assert (rewritten.json(), rewritten.record.attributes["replaced"]) == ({"v": 3}, False)


def test_a_file_that_disappears_before_it_is_read_is_recorded_as_such(journal, tmp_path):
    with Directory(journal, tmp_path, name="dir") as directory:
        directory._observed("created", "ghost.json")  # the race, made certain
        ghost = directory.wait_for_change("ghost.json", "created")
        assert ghost.record.attributes["content"] == "file disappeared before it could be read"


def test_a_failing_directory_watch_fails_the_run(own, tmp_path, monkeypatch):
    directory = Directory(own, tmp_path, name="dir")

    def broken() -> None:
        raise RuntimeError("scan failed")

    monkeypatch.setattr(directory, "_check", broken)
    wait_for_failure(own)
    monkeypatch.undo()
    directory.close()


# --- The TCP proxy ----------------------------------------------------------------


@pytest.fixture
def unused_port():
    """A port where nothing listens. It stays reserved, so that nothing else
    gets it meanwhile: a proxy once got its own upstream's, and connected to
    itself until no thread could start (#48)."""
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        yield sock.getsockname()[1]


@pytest.fixture
def echo_port():
    server = socket.create_server(("127.0.0.1", 0))
    import threading

    def serve():
        while True:
            try:
                sock, _ = server.accept()
            except OSError:
                return
            threading.Thread(target=lambda s=sock: [s.sendall(d) for d in iter(lambda: s.recv(1024), b"")],
                             daemon=True).start()  # fmt: skip

    threading.Thread(target=serve, daemon=True).start()
    yield server.getsockname()[1]
    server.close()


def test_proxy_rejects_a_bad_direction_and_records_an_unreachable_upstream(journal, unused_port):
    with TcpProxy(journal, "127.0.0.1", unused_port, name="link") as proxy:
        with pytest.raises(ValueError, match="direction must be one of"):
            proxy.hold("sideways")
        # The proxy resets the connection; on a busy machine the reset can
        # surface in connect() as well as at the first read.
        try:
            with socket.create_connection(("127.0.0.1", proxy.port), timeout=5) as client:
                client.settimeout(5)
                assert client.recv(10) == b""
        except ConnectionResetError:
            pass
        failed = journal.wait(lambda r: r.type == "tcp.upstream_failed" and r.channel == "link",
                              after=0, timeout=5)  # fmt: skip
        assert failed.attributes["error"]


@pytest.mark.parametrize("proxy_class", [TcpProxy, MqttProxy])
def test_a_proxy_whose_connection_reaches_only_itself_has_no_upstream(journal, monkeypatch, proxy_class):
    """The system may choose the port of a server that isn't running for the
    proxy's own end of the connection. TCP then connects the two."""
    start = journal.last_seq
    with reserve() as reserved:
        upstream = reserved.getsockname()
    create_connection = socket.create_connection

    def from_the_same_port(address, *args, **options):
        if address == upstream:
            options["source_address"] = upstream
        return create_connection(address, *args, **options)

    monkeypatch.setattr(socket, "create_connection", from_the_same_port)
    with proxy_class(journal, *upstream, name="link") as proxy:
        # The proxy resets the connection, on a busy machine even before connect() returns.
        with contextlib.suppress(ConnectionResetError):
            socket.create_connection(("127.0.0.1", proxy.port), timeout=5).close()
        failed = journal.wait(lambda r: r.type == "tcp.upstream_failed" and r.channel == "link",
                              after=start, timeout=5)  # fmt: skip
    assert failed is not None and "reached only itself" in failed.attributes["error"]


def test_a_server_that_resets_a_connection_at_once_was_there():
    """Its address is gone with the connection, but it isn't a server that
    doesn't listen."""
    with socket.create_server(("127.0.0.1", 0)) as server, socket.create_connection(server.getsockname()) as client:
        accepted, _ = server.accept()
        _reset(accepted)
        with pytest.raises(ConnectionResetError):
            client.recv(1)
        with pytest.raises(OSError, match="not connected"):
            client.getpeername()
        refuse_itself(client)


@pytest.mark.parametrize("proxy_class", [TcpProxy, MqttProxy])
def test_a_proxy_never_picks_its_upstreams_port(journal, monkeypatch, proxy_class):
    """The system may give a proxy the very port that its server is to have,
    if the server isn't running yet."""
    create_server = socket.create_server
    picked = []

    def first_free_port(address, **options):
        listener = create_server(address if picked else ("127.0.0.1", upstream), **options)
        picked.append(listener.getsockname()[1])
        return listener

    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        upstream = sock.getsockname()[1]
    monkeypatch.setattr(socket, "create_server", first_free_port)
    with proxy_class(journal, "127.0.0.1", upstream) as proxy:
        assert picked == [upstream, proxy.port]
        assert proxy.port != upstream
    create_server(("127.0.0.1", upstream)).close()  # and the server can have it


@pytest.mark.parametrize("proxy_class", [TcpProxy, MqttProxy])
@pytest.mark.parametrize(
    ("upstream", "host"),
    [("127.0.0.1", "127.0.0.1"), ("localhost", "127.0.0.1"), ("127.0.0.1", "0.0.0.0"), ("127.0.0.1", "")],
)
def test_a_proxy_refuses_itself_as_its_upstream(journal, unused_port, proxy_class, upstream, host):
    with pytest.raises(HarnessError, match="can't have itself"):
        proxy_class(journal, upstream, unused_port, host=host, port=unused_port)


@pytest.mark.parametrize(
    ("upstream", "host"),
    [("127.0.0.2", "127.0.0.1"), ("192.0.2.1", "0.0.0.0"), ("no-such-host.invalid", "127.0.0.1")],
)
def test_a_proxy_can_have_the_same_port_as_another_hosts_server(journal, upstream, host):
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    with TcpProxy(journal, upstream, port, host=host, port=port) as proxy:
        assert proxy.port == port


def test_dropping_a_held_connection_discards_the_held_bytes(journal, echo_port):
    with TcpProxy(journal, "127.0.0.1", echo_port, name="link") as proxy:
        with socket.create_connection(("127.0.0.1", proxy.port), timeout=5) as client:
            proxy.wait_for_connection()
            proxy.hold("to_server")
            client.sendall(b"held")
            time.sleep(0.1)
            proxy.drop_connections()
            assert client.recv(10) == b""
        assert proxy.traffic().sent == 0


def test_a_failed_write_still_passes_on_what_the_other_side_sent(journal):
    """A client sends its last bytes and closes while the server is still
    answering. Writing the answer to the client fails, but the client's
    bytes, still unread in the proxy, reach the server all the same: a
    proxy that closed at once lost a device's MQTT DISCONNECT, and the
    broker published its will. The race is made certain by running the two
    directions one after the other, the failing write first."""
    from tiny_test_harness.tcp_proxy import _Link

    client, proxy_client = socket.socketpair()
    server, proxy_server = socket.socketpair()
    with TcpProxy(journal, "127.0.0.1", unused_port, name="link") as proxy, server:
        link = _Link("link-last", proxy_client, proxy_server)
        client.sendall(b"DISCONNECT")
        client.close()
        server.sendall(b"SUBACK")
        proxy._pump(link, proxy_server, proxy_client, "to_client")  # the answer: its write fails
        assert not link.closed
        proxy._pump(link, proxy_client, proxy_server, "to_server")  # the client's last bytes
        server.settimeout(5)
        assert server.recv(100) == b"DISCONNECT"
        assert link.closed


@pytest.mark.parametrize("record_type", ["tcp.connected", "tcp.closed"])
def test_a_proxy_record_that_cannot_be_stored_fails_the_run(own, monkeypatch, echo_port, record_type):
    fail_on(own, record_type, monkeypatch)
    with TcpProxy(own, "127.0.0.1", echo_port, name="link") as proxy:
        with socket.create_connection(("127.0.0.1", proxy.port), timeout=5) as client:
            client.sendall(b"x")
            client.settimeout(1)
            try:
                client.recv(10)
            except OSError:
                pass
    wait_for_failure(own)  # the connection ends when the proxy closes


# --- Selectors and data budgets -------------------------------------------------


def record(type: str, **attributes) -> Record:
    return Record(seq=1, kind="message", type=type, wall_time=0, mono_time=0, channel="c",
                  attributes=attributes, body=b'{"id": 7}')  # fmt: skip


def test_selectors_cover_every_key():
    r = record("http.request", target="/v1/enroll", name="a.json")
    assert not topic_matches("a/b/c", "a/b")
    assert value_of(r, "channel") == "c" and value_of(r, "id") == 7
    assert matches(r, {"target": "/v1/*", "name": "*.json", "body": {"id": 7}})
    assert not matches(r, {"target": "/v2/*"})
    with pytest.raises(ValueError, match="unknown selector key"):
        matches(r, {"colour": "red"})


def test_data_budgets_need_channels_and_a_limit(journal):
    with pytest.raises(HarnessError, match="name the channels"):
        expect_data_at_most(journal, total=1)

    class Quiet:
        name = "quiet"

        def traffic(self):
            from tiny_test_harness import Traffic

            return Traffic()

    with pytest.raises(HarnessError, match="give a limit"):
        expect_data_at_most(journal, Quiet())
