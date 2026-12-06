"""Black-box tests of the example telemetry uploader."""

import trustme

from .conftest import UPLOADER_TIMEOUT

SAMPLE = {"sensor": "temp1", "value": 21.5}


def url(server, scheme="http"):
    return f"{scheme}://localhost:{server.port}/v1/telemetry"


def test_uploads_file_and_deletes_it(http_server1, spool, uploader):
    uploader.start(url(http_server1))
    written = spool.write("001.json", SAMPLE)

    connection = http_server1.wait_for_connection()
    assert connection.tls_version is None

    request = http_server1.wait_for_http_request()
    assert request.connection_id == connection.id
    assert (request.method, request.target) == ("POST", "/v1/telemetry")
    assert request.header("Content-Type") == "application/json"
    assert request.json() == SAMPLE
    assert request.record.mono_time - written.mono_time < 2.0

    assert spool.names() == ["001.json"]  # kept until the server accepts it
    response = request.respond(202, json_body={"status": "accepted"})

    deleted = spool.wait_for_change("001.json", "deleted")
    assert deleted.record.seq > response.seq


def test_uploads_over_https(https_server1, spool, uploader, ca_file):
    uploader.start(url(https_server1, "https"), ca_file)
    spool.write("001.json", SAMPLE)

    connection = https_server1.wait_for_connection()
    assert connection.tls_version in ("TLSv1.2", "TLSv1.3")
    assert connection.server_name == "localhost"

    request = https_server1.wait_for_http_request()
    assert request.json() == SAMPLE
    request.respond(204)
    spool.wait_for_change("001.json", "deleted")


def test_does_not_send_data_to_untrusted_server(journal, https_server1, spool, uploader, tmp_path):
    start = journal.last_seq
    other_ca = tmp_path / "other-ca.pem"
    trustme.CA().cert_pem.write_to_path(other_ca)
    uploader.start(url(https_server1, "https"), other_ca)
    spool.write("001.json", SAMPLE)

    # The second failure also shows that the uploader tries again.
    for _ in range(2):
        failure = https_server1.wait_for_handshake_failure()
        assert "UNKNOWN_CA" in failure.attributes["error"]

    assert spool.names() == ["001.json"]
    assert not [r for r in journal.records(start) if r.type == "http.request"]


def test_retries_after_server_error(http_server1, spool, uploader):
    uploader.start(url(http_server1))
    spool.write("001.json", SAMPLE)

    first = http_server1.wait_for_http_request()
    first.respond(503)

    retry = http_server1.wait_for_http_request()
    assert retry.body == first.body
    assert spool.names() == ["001.json"]
    retry.respond(202)
    spool.wait_for_change("001.json", "deleted")


def test_retries_after_dropped_connection(http_server1, spool, uploader):
    uploader.start(url(http_server1))
    spool.write("001.json", SAMPLE)

    first = http_server1.wait_for_http_request()
    first.drop_connection()

    retry = http_server1.wait_for_http_request()
    assert retry.connection_id != first.connection_id
    assert retry.body == first.body
    retry.respond(202)
    spool.wait_for_change("001.json", "deleted")


def test_sends_waiting_files_over_one_connection(http_server1, spool, uploader):
    spool.write("001.json", {"n": 1})
    spool.write("002.json", {"n": 2})
    uploader.start(url(http_server1))

    connection = http_server1.wait_for_connection()
    for n in (1, 2):
        request = http_server1.wait_for_http_request()
        assert request.connection_id == connection.id
        assert request.json() == {"n": n}
        request.respond(202)
        spool.wait_for_change(f"00{n}.json", "deleted")


def test_gives_up_on_a_server_that_does_not_answer(http_server1, spool, uploader):
    uploader.start(url(http_server1))
    spool.write("001.json", SAMPLE)

    # The server accepts the request and never answers. Without a time limit,
    # the uploader would wait forever and never send anything again.
    unanswered = http_server1.wait_for_http_request()
    unanswered.leave_unanswered()
    retry = http_server1.wait_for_http_request(timeout=UPLOADER_TIMEOUT + 2)
    waited = retry.record.mono_time - unanswered.record.mono_time
    assert UPLOADER_TIMEOUT <= waited <= UPLOADER_TIMEOUT + 1, waited
    assert retry.connection_id != unanswered.connection_id
    assert spool.names() == ["001.json"]
    retry.respond(202)
    spool.wait_for_change("001.json", "deleted")
