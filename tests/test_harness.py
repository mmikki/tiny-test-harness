"""Tests of the harness itself. They use their own journals, not the run's."""

import gc
import http.client
import json
import socket
import sqlite3
import ssl
import struct
import threading
import time
import weakref
from contextlib import closing
from xml.etree import ElementTree

import pytest
import trustme

from tiny_test_harness import (
    Directory,
    ExpectationFailed,
    HandshakeFailed,
    HarnessError,
    HttpServer,
    Journal,
    http_server,
)
from tiny_test_harness import journal as journal_module
from tiny_test_harness.journal import _MIGRATIONS, Record, format_timeline


@pytest.fixture
def db_path(tmp_path):
    return tmp_path / "test.db"


@pytest.fixture
def own_journal(db_path):
    journal = Journal(db_path)
    yield journal
    journal.close()


@pytest.fixture
def server(own_journal):
    with HttpServer(own_journal) as server:
        yield server


def connect(server):
    return socket.create_connection((server.host, server.port), timeout=5)


def types(journal):
    return [record.type for record in journal.records()]


def test_records_are_in_the_database_when_a_wait_returns(server, db_path):
    with connect(server) as client:
        connection = server.wait_for_connection()
        client.sendall(b"PUT /x HTTP/1.1\r\nHost: h\r\nContent-Length: 2\r\n\r\nhi")
        request = server.wait_for_http_request()

        reader = sqlite3.connect(db_path)
        query = "SELECT type, body FROM records WHERE seq = ?"
        accepted = reader.execute(query, (connection.record.seq,)).fetchone()
        received = reader.execute(query, (request.record.seq,)).fetchone()
        reader.close()
        assert accepted == ("tcp.accepted", None)
        assert received == ("http.request", b"hi")
        request.respond(204)


def test_finds_events_that_happened_before_the_wait(server, own_journal):
    with connect(server) as client:
        client.sendall(b"GET / HTTP/1.1\r\nHost: h\r\n\r\n")
        arrived = own_journal.wait(lambda r: r.type == "http.request", after=0, timeout=5)
        assert arrived
        server.wait_for_connection(timeout=0)
        server.wait_for_http_request(timeout=0).respond(204)
    # Waiting did not remove anything from the journal.
    assert arrived in own_journal.records()


def test_a_slow_database_does_not_change_a_records_time(own_journal, monkeypatch):
    execute = own_journal._execute

    def slowly(*args):
        time.sleep(0.2)
        execute(*args)

    monkeypatch.setattr(own_journal, "_execute", slowly)
    started = time.monotonic()
    record = own_journal.append("lifecycle", "test.section", attributes={"title": "slow"})
    assert record.mono_time - started < 0.1 < 0.2 <= time.monotonic() - started


def test_timeout_shows_the_timeline(server, own_journal):
    with connect(server):
        server.wait_for_connection()
        with pytest.raises(ExpectationFailed, match="(?s)HTTP request.*tcp.accepted"):
            server.wait_for_http_request(timeout=0.05)
    assert "expect.failed" in types(own_journal)


@pytest.mark.parametrize(
    "data",
    [b"not http\r\n\r\n", b"POST / HTTP/1.1\r\nHost: h\r\nContent-Length: 9\r\n\r\nhi"],
    ids=["malformed", "incomplete"],
)
def test_invalid_request_fails_immediately(server, data):
    with connect(server) as client:
        client.sendall(data)
        client.shutdown(socket.SHUT_WR)
        started = time.monotonic()
        with pytest.raises(ExpectationFailed, match="invalid request"):
            server.wait_for_http_request(timeout=5)
        assert time.monotonic() - started < 2


def test_unexpected_handshake_results_fail(own_journal, ca):
    server_context = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
    ca.issue_cert("localhost").configure_cert(server_context)
    trusting = ssl.create_default_context()
    ca.configure_trust(trusting)

    with HttpServer(own_journal, ssl_context=server_context) as server:
        with trusting.wrap_socket(connect(server), server_hostname="localhost"):
            with pytest.raises(ExpectationFailed, match="handshake succeeded"):
                server.wait_for_handshake_failure()

        with connect(server) as sock, pytest.raises(ssl.SSLCertVerificationError):
            ssl.create_default_context().wrap_socket(sock, server_hostname="localhost")
        with pytest.raises(HandshakeFailed):
            server.wait_for_connection()


def test_response_is_recorded_as_sent(server, own_journal):
    client = http.client.HTTPConnection(server.host, server.port, timeout=5)
    client.request("GET", "/", headers={"Connection": "close"})
    request = server.wait_for_http_request()
    sent = request.respond(200, json_body={"ok": True})

    response = client.getresponse()
    assert response.read() == sent.body == b'{"ok": true}'
    recorded = {name.lower(): value for name, value in sent.attributes["headers"]}
    assert recorded == {name.lower(): value for name, value in response.getheaders()}
    assert recorded["connection"] == "close"
    assert sent.related_to == request.record.seq
    with pytest.raises(HarnessError, match="already been answered"):
        request.respond(200)
    client.close()


def test_reset_connection_records_failed_send(server, own_journal):
    with connect(server) as client:
        client.sendall(b"GET / HTTP/1.1\r\nHost: h\r\n\r\n")
        request = server.wait_for_http_request()
        # Close with a reset, so later sends fail instead of being buffered.
        client.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
    with pytest.raises(ExpectationFailed, match="could not send"):
        request.respond(200, body=b"x" * 10_000_000)
    assert "http.send_failed" in types(own_journal)
    assert "http.response" not in types(own_journal)


@pytest.mark.parametrize("use_tls", [False, True], ids=["tcp", "tls"])
def test_send_to_stalled_client_times_out(own_journal, monkeypatch, ca, use_tls):
    monkeypatch.setattr(http_server, "SEND_TIMEOUT", 0.2)
    server_context = client_context = None
    if use_tls:
        server_context = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
        ca.issue_cert("localhost").configure_cert(server_context)
        client_context = ssl.create_default_context()
        ca.configure_trust(client_context)
    with HttpServer(own_journal, ssl_context=server_context) as server:
        client = connect(server)
        if client_context:
            client = client_context.wrap_socket(client, server_hostname="localhost")
        client.sendall(b"GET / HTTP/1.1\r\nHost: h\r\n\r\n")
        request = server.wait_for_http_request()
        started = time.monotonic()
        with pytest.raises(ExpectationFailed, match="could not send"):
            request.respond(200, body=b"x" * 100_000_000)  # the client never reads
        assert time.monotonic() - started < 3
        client.close()
    assert "http.send_failed" in types(own_journal)


def test_close_records_unanswered_requests(own_journal):
    server = HttpServer(own_journal)
    with connect(server) as client:
        client.sendall(b"GET / HTTP/1.1\r\nHost: h\r\n\r\n")
        server.wait_for_http_request()
        server.close()
        assert client.recv(100) == b""
    assert "http.unanswered" in types(own_journal)
    assert "http.response" not in types(own_journal)


def test_storage_failure_is_reported_and_run_stays_incomplete(db_path):
    journal = Journal(db_path)
    other = sqlite3.connect(db_path)
    other.execute("DROP TABLE records")
    other.commit()

    # Fail in the background while a test is waiting.
    def append():
        with pytest.raises(HarnessError, match="could not store"):
            journal.append("lifecycle", "test")

    thread = threading.Timer(0.05, append)
    thread.start()
    with pytest.raises(HarnessError, match="harness failed"):
        journal.wait(lambda r: True, after=0, timeout=5)
    thread.join()
    journal.close()

    assert other.execute("SELECT finished_at FROM runs").fetchone() == (None,)
    other.close()


def test_upgrades_a_version_1_database(db_path):
    db = sqlite3.connect(db_path)
    db.executescript(
        f"{_MIGRATIONS[1]} PRAGMA user_version = 1;"
        "INSERT INTO runs VALUES ('old', 1, 2);"
        "INSERT INTO records VALUES ('old',1,NULL,NULL,NULL,'lifecycle','x',NULL,1,1,'{}',NULL,NULL);"
    )
    db.close()
    Journal(db_path).close()

    db = sqlite3.connect(db_path)
    assert db.execute("PRAGMA user_version").fetchone() == (4,)
    assert db.execute("SELECT run_id, type, dut_id FROM records").fetchall() == [("old", "x", None)]
    assert db.execute("SELECT count(*) FROM tests").fetchone() == (0,)
    # Runs from before metadata get an empty description.
    assert db.execute("SELECT metadata FROM runs WHERE run_id = 'old'").fetchone() == ("{}",)
    db.close()


def test_run_metadata_is_stored_and_merged(db_path):
    journal = Journal(db_path)
    journal.add_secret("s3cret", "token")
    journal.set_metadata(label="no bug", dut_version="1.0.0")
    journal.set_metadata(dut_version="1.0.1", note="uses s3cret")
    journal.close()
    with closing(sqlite3.connect(db_path)) as db:
        stored = json.loads(db.execute("SELECT metadata FROM runs").fetchone()[0])
    assert stored == {"label": "no bug", "dut_version": "1.0.1", "note": "uses [removed: token]"}


def test_records_name_the_dut_while_one_is_set(db_path):
    journal = Journal(db_path)
    before = journal.append("lifecycle", "broker.started")
    journal.set_dut("SN-0001")
    during = journal.append("message", "mqtt.publish")
    own = journal.append("message", "other.note", dut_id="SN-0002")  # a record may name its own
    journal.set_dut("SN-0001")  # the same DUT again is fine
    with pytest.raises(HarnessError, match="one DUT at a time, not also 'SN-0003'"):
        journal.set_dut("SN-0003")
    journal.set_dut(None)
    after = journal.append("lifecycle", "broker.stopped")
    journal.close()

    assert (before.dut_id, during.dut_id, own.dut_id, after.dut_id) == (None, "SN-0001", "SN-0002", None)
    with closing(sqlite3.connect(db_path)) as db:
        assert db.execute("SELECT type, dut_id FROM records ORDER BY seq").fetchall() == [
            ("broker.started", None), ("mqtt.publish", "SN-0001"), ("other.note", "SN-0002"), ("broker.stopped", None),
        ]  # fmt: skip


def test_rejects_unknown_schema_version(db_path):
    db = sqlite3.connect(db_path)
    db.execute("PRAGMA user_version = 99")
    db.close()
    with pytest.raises(HarnessError, match="unsupported schema version 99"):
        Journal(db_path)


def test_plugin_stores_test_outcomes(pytester, monkeypatch, tmp_path):
    db_path = tmp_path / "outcomes.db"
    monkeypatch.setenv("TTH_JOURNAL", str(db_path))
    pytester.makeconftest('pytest_plugins = ["tiny_test_harness.pytest_plugin"]')
    pytester.makepyfile(
        """
        import pytest
        from tiny_test_harness import ExpectationFailed, HarnessError

        @pytest.fixture
        def broken():
            raise RuntimeError("setup broke")

        @pytest.fixture
        def crashing_dut():
            yield
            raise ExpectationFailed("DUT crashed")

        def test_passes(journal):
            journal.append("lifecycle", "step")

        def test_fails():
            assert 1 == 2

        def test_harness_fails():
            raise HarnessError("serial port missing")

        def test_setup_fails(broken):
            pass

        def test_dut_crash_found_in_teardown(crashing_dut):
            pass

        @pytest.mark.skip(reason="no hardware")
        def test_skipped():
            pass
        """
    )
    result = pytester.runpytest_subprocess()
    # pytest counts the teardown failure as an error, on top of the passed call.
    result.assert_outcomes(passed=2, failed=2, errors=2, skipped=1)

    db = sqlite3.connect(db_path)
    rows = db.execute("SELECT test_id, outcome, message FROM tests").fetchall()
    stored = {test_id.split("::")[1]: (outcome, message) for test_id, outcome, message in rows}
    assert {name: outcome for name, (outcome, _) in stored.items()} == {
        "test_passes": "passed",
        "test_fails": "failed",
        "test_harness_fails": "error",
        "test_setup_fails": "error",
        "test_dut_crash_found_in_teardown": "failed",
        "test_skipped": "skipped",
    }
    assert "assert 1 == 2" in stored["test_fails"][1]
    assert "serial port missing" in stored["test_harness_fails"][1]
    assert "setup broke" in stored["test_setup_fails"][1]
    assert stored["test_skipped"][1] == "no hardware"
    (step_test,) = db.execute("SELECT test_id FROM records WHERE type = 'step'").fetchone()
    assert step_test.endswith("::test_passes")
    assert db.execute("SELECT finished_at IS NOT NULL FROM runs").fetchone() == (1,)
    db.close()


def test_an_inconclusive_test_does_not_pass_and_is_shown_apart_from_failures(pytester, monkeypatch, tmp_path):
    db_path = tmp_path / "outcomes.db"
    monkeypatch.setenv("TTH_JOURNAL", str(db_path))
    pytester.makeconftest('pytest_plugins = ["tiny_test_harness.pytest_plugin"]')
    pytester.makepyfile(
        """
        import pytest
        from tiny_test_harness import ExpectationFailed, HarnessError, Inconclusive

        @pytest.fixture
        def unclear():
            yield
            raise Inconclusive("noticed in cleanup")

        @pytest.fixture
        def crashing_dut():
            yield
            raise ExpectationFailed("DUT crashed")

        @pytest.fixture
        def broken_harness():
            yield
            raise HarnessError("database gone")

        def test_passes():
            pass

        def test_unclear():
            print("what the test printed")
            raise Inconclusive("3 log lines are missing")

        def test_unclear_in_cleanup(unclear):
            pass

        def test_failed_then_unclear(unclear):
            assert 1 == 2

        def test_unclear_then_crash(crashing_dut):
            raise Inconclusive("hidden by the crash")

        def test_unclear_then_harness_error(broken_harness):
            raise Inconclusive("hidden by the error")
        """
    )
    result = pytester.runpytest_subprocess("--junitxml=junit.xml")
    assert result.ret == pytest.ExitCode.TESTS_FAILED
    result.stdout.fnmatch_lines(
        [
            "*= INCONCLUSIVE =*",
            "*_ *::test_unclear _*",
            "*Inconclusive: 3 log lines are missing",
            "*- Captured stdout call -*",
            "what the test printed",
            "*_ *::test_unclear_in_cleanup (teardown) _*",
            "*Inconclusive: noticed in cleanup",
            "*1 failed, 2 passed, 2 errors, 5 inconclusive in *",
        ]
    )

    with closing(sqlite3.connect(db_path)) as db:
        rows = db.execute("SELECT test_id, outcome, message FROM tests").fetchall()
    stored = {test_id.split("::")[1]: (outcome, message) for test_id, outcome, message in rows}
    assert {name: outcome for name, (outcome, _) in stored.items()} == {
        "test_passes": "passed",
        "test_unclear": "inconclusive",
        "test_unclear_in_cleanup": "inconclusive",
        "test_failed_then_unclear": "failed",
        "test_unclear_then_crash": "failed",
        "test_unclear_then_harness_error": "error",
    }
    assert "3 log lines are missing" in stored["test_unclear"][1]

    cases = {case.get("name"): case for case in ElementTree.parse(pytester.path / "junit.xml").iter("testcase")}
    marks = {name: [(p.get("name"), p.get("value")) for p in case.iter("property")] for name, case in cases.items()}
    marked = {name for name, properties in marks.items() if ("tth_outcome", "inconclusive") in properties}
    assert marked == {"test_unclear", "test_unclear_in_cleanup"}
    assert cases["test_unclear"].find("failure") is not None
    assert cases["test_unclear_in_cleanup"].find("error") is not None

    # An inconclusive test alone fails the run too, and what is shown can be cut.
    result = pytester.runpytest_subprocess("-v", "-k", "test_unclear and not then", "--tb=no")
    assert result.ret == pytest.ExitCode.TESTS_FAILED
    result.stdout.fnmatch_lines(["*::test_unclear INCONCLUSIVE*", "*_ *::test_unclear _*"])
    result.stdout.no_fnmatch_line("*what the test printed*")


def test_directory_records_actions_and_changes(own_journal, tmp_path):
    (tmp_path / "old.json").write_text("{}")
    with Directory(own_journal, tmp_path, name="dir", pattern="*.json") as directory:
        written = directory.write("a.json", {"n": 1})
        created = directory.wait_for_change("a.json", "created")
        assert created.json() == {"n": 1}
        assert created.record.seq > written.seq

        # Another program replaces the file atomically, then deletes it.
        temporary = tmp_path / ".a.json.new"
        temporary.write_text('{"n": 22}')
        temporary.replace(tmp_path / "a.json")
        modified = directory.wait_for_change("a.json", "modified")
        assert modified.json() == {"n": 22}
        assert modified.record.attributes["replaced"] is True
        (tmp_path / "a.json").unlink()
        directory.wait_for_change("a.json", "deleted")

        (tmp_path / "ignored.txt").write_text("not watched")
        directory.delete("old.json")
        directory.wait_for_change("old.json", "deleted")
        with pytest.raises(ExpectationFailed, match="file b.json deleted"):
            directory.wait_for_change("b.json", "deleted", timeout=0.05)
        with pytest.raises(ValueError, match="not a file name"):
            directory.write("../escape.json", b"")

    observed = [
        (r.type, r.attributes.get("name")) for r in own_journal.records() if r.channel == "dir" and r.kind != "result"
    ]
    assert observed == [
        ("file.snapshot", None),
        ("file.write", "a.json"),
        ("file.created", "a.json"),
        ("file.modified", "a.json"),
        ("file.deleted", "a.json"),
        ("file.delete", "old.json"),
        ("file.deleted", "old.json"),
    ]
    assert own_journal.records()[0].attributes["files"] == ["old.json"]


KEY = b"-----BEGIN EC PRIVATE KEY-----\nMHcCAQEEIAbc\ndef==\n-----END EC PRIVATE KEY-----\n"


def stored(db_path):
    with closing(sqlite3.connect(db_path)) as db:
        return db.execute("SELECT body, attributes FROM records").fetchall()


def test_private_keys_and_configured_secrets_are_not_stored(own_journal, db_path):
    own_journal.add_secret("s3cret-token", label="token")
    record = own_journal.append(
        "message", "http.request",
        attributes={"headers": [["Authorization", "Bearer s3cret-token"]], "ok": 1},
        body=b"key: " + KEY + b" token=s3cret-token",
    )  # fmt: skip
    assert record.body == b"key: [removed: private key]\n token=[removed: token]"
    assert record.attributes["headers"] == [["Authorization", "Bearer [removed: token]"]]
    assert record.attributes["removed"] == ["private key", "token"]
    body, attributes = stored(db_path)[0]
    assert b"PRIVATE KEY-----" not in body and b"s3cret" not in body
    assert "s3cret" not in attributes


def test_a_secret_named_late_is_removed_from_the_metadata(own_journal, db_path):
    own_journal.set_metadata(pytest_args=["--token", "s3cret-token"], label="s3cret")
    own_journal.add_secret("s3cret-token", "token")
    expected = {"pytest_args": ["--token", "[removed: token]"], "label": "s3cret"}
    assert own_journal.metadata == expected
    with closing(sqlite3.connect(db_path)) as db:
        assert json.loads(db.execute("SELECT metadata FROM runs").fetchone()[0]) == expected


def test_a_section_marks_part_of_a_test_for_the_reports(own_journal):
    section = own_journal.section("2. Renewal")
    assert (section.kind, section.type, section.attributes) == ("lifecycle", "test.section", {"title": "2. Renewal"})


def test_the_journal_refuses_misuse_with_a_clear_error(own_journal):
    assert format_timeline([]) == "  (no records)"  # what a failure shows before anything happened
    with pytest.raises(ValueError, match="a secret cannot be empty"):
        own_journal.add_secret("")
    with pytest.raises(ValueError, match="unknown outcome 'great'"):
        own_journal.finish_test("great")
    with pytest.raises(HarnessError, match="no test has been started"):
        own_journal.finish_test("passed")


def test_records_without_secrets_are_unchanged(own_journal):
    own_journal.add_secret("s3cret-token")
    record = own_journal.append("message", "x", attributes={"a": "b"}, body=b"plain")
    assert record.body == b"plain" and record.attributes == {"a": "b"}


def test_client_certificate_is_recorded(own_journal, ca):
    context = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
    ca.issue_cert("localhost").configure_cert(context)
    ca.configure_trust(context)
    context.verify_mode = ssl.CERT_REQUIRED
    client = ssl.create_default_context()
    ca.configure_trust(client)
    ca.issue_cert("device-7", common_name="device-7").configure_cert(client)
    with HttpServer(own_journal, ssl_context=context) as server:
        connection = http.client.HTTPSConnection("localhost", server.port, context=client)
        connection.request("GET", "/")
        request = server.wait_for_http_request()
        assert request.peer_certificate["common_name"] == "device-7"
        assert server.wait_for_connection().peer_certificate["issuer"].endswith(f"O=trustme v{trustme.__version__}")
        request.respond(204)
        connection.close()


def test_the_garbage_collector_leaves_old_records_alone(db_path, monkeypatch):
    """It would stop every thread for longer the more records there are, and
    a device would wait meanwhile. Checked by what the collector looks
    through, not by time, which depends on the computer."""
    monkeypatch.setattr(journal_module, "SETTLE_EVERY", 50)
    loaded_before = [object()]
    assert any(o is loaded_before for o in gc.get_objects())
    journal = Journal(db_path)

    def looked_through() -> int:
        return len({id(o) for o in gc.get_objects() if isinstance(o, Record)} & {id(r) for r in journal.records()})

    class Node:
        pass

    try:
        # Set aside at once: the first time takes longest, and no device waits yet.
        assert not any(o is loaded_before for o in gc.get_objects())
        for _ in range(49):
            journal.append("message", "test", attributes={"nested": {"a": [1]}})
        assert looked_through() == 49
        node = Node()
        node.itself = node  # garbage that only the collector can free
        garbage = weakref.ref(node)
        del node
        journal.append("message", "test")
        assert looked_through() == 0
        assert garbage() is None, "set aside with the records, so never freed"
        for _ in range(120):
            journal.append("message", "test")
        assert looked_through() == 20
    finally:
        journal.close()
    assert looked_through() == 170  # freed as any object, once nobody uses them


def test_a_switched_off_garbage_collector_is_left_alone(db_path, monkeypatch):
    monkeypatch.setattr(journal_module, "SETTLE_EVERY", 2)
    set_aside = gc.get_freeze_count()
    gc.disable()
    journal = Journal(db_path)
    try:
        for _ in range(5):
            journal.append("message", "test")
        assert gc.get_freeze_count() == set_aside
    finally:
        gc.enable()
        journal.close()
    assert gc.get_freeze_count() == set_aside
