"""Tests of TLS hello recording, with Python's own TLS client."""

from __future__ import annotations

import socket
import ssl

import pytest

from tiny_test_harness import TcpProxy
from tiny_test_harness.tls_hello import MAX_HELLO, HelloReader, Incomplete, NotTls, parse_client_hello


def connect(port, ca, *, maximum=None):
    context = ssl.create_default_context()
    ca.configure_trust(context)
    if maximum:
        context.maximum_version = maximum
    sock = socket.create_connection(("127.0.0.1", port), timeout=5)
    return context.wrap_socket(sock, server_hostname="localhost")


def test_server_and_proxy_record_what_the_client_offers_and_agrees(journal, ca, https_server1):
    with TcpProxy(journal, "127.0.0.1", https_server1.port, name="link") as link:
        with connect(link.port, ca) as tls:
            agreed = (tls.version(), tls.cipher()[0])
        offered = link.wait_for_client_hello()
        assert "TLS 1.3" in offered.versions
        assert "TLS_AES_256_GCM_SHA384" in offered.ciphers
        assert offered.server_name == "localhost"
        assert offered.groups and offered.signature_algorithms
        named = offered.ciphers + offered.groups + offered.signature_algorithms + offered.versions
        assert not [n for n in named if n.startswith("0x")]

        assert https_server1.wait_for_client_hello().record.attributes == offered.record.attributes
        server_hello = link.wait_for_server_hello().attributes
        assert (server_hello["version"], server_hello["cipher"]) == ("TLS 1.3", agreed[1])
        assert agreed[0] == "TLSv1.3" and server_hello["hello_retry"] is False
        assert https_server1.wait_for_connection().cipher == agreed[1]


def test_a_client_limited_to_tls_1_2(journal, ca, https_server1):
    with TcpProxy(journal, "127.0.0.1", https_server1.port, name="link") as link:
        with connect(link.port, ca, maximum=ssl.TLSVersion.TLSv1_2):
            pass
        assert link.wait_for_client_hello().versions == ["TLS 1.2"]
        server_hello = link.wait_for_server_hello().attributes
        assert server_hello["version"] == "TLS 1.2"
        assert server_hello["cipher"].startswith("TLS_ECDHE_")


def test_plain_tcp_records_no_hello(journal, http_server1):
    start = journal.last_seq
    with TcpProxy(journal, "127.0.0.1", http_server1.port, name="link") as link:
        with socket.create_connection(("127.0.0.1", link.port), timeout=5) as sock:
            sock.sendall(b"GET / HTTP/1.1\r\nHost: a\r\n\r\n")
            http_server1.wait_for_http_request().respond(204)
            sock.recv(1000)
    assert not [r for r in journal.records(start) if r.type.startswith("tls.")]


def client_hello() -> bytes:
    """The first flight of Python's TLS client: one record with a ClientHello."""
    incoming, outgoing = ssl.MemoryBIO(), ssl.MemoryBIO()
    tls = ssl.create_default_context().wrap_bio(incoming, outgoing, server_hostname="localhost")
    with pytest.raises(ssl.SSLWantReadError):
        tls.do_handshake()
    return outgoing.read()


def records(message: bytes, sizes: list[int]) -> bytes:
    """Split a handshake message into TLS records of these sizes, and one for the rest."""
    out, rest = b"", message
    for size in [*sizes, len(message)]:
        chunk, rest = rest[:size], rest[size:]
        if chunk:
            out += bytes([22, 3, 1]) + len(chunk).to_bytes(2, "big") + chunk
    return out


def test_a_hello_split_across_records_is_joined():
    # TLS allows a handshake message in any number of records. Here the first
    # one is too short even for the message's own 4-byte header.
    single = client_hello()
    message = single[5:]
    expected = parse_client_hello(single)
    assert expected["server_name"] == "localhost"
    assert parse_client_hello(records(message, [2, 100])) == expected


def test_a_hello_that_never_completes_is_given_up():
    # A hello that announces 60 KB, sent one byte per record: each byte costs
    # 6 on the wire, so the reader stops buffering at MAX_HELLO bytes, long
    # before the hello could complete.
    reader = HelloReader(parse_client_hello)
    trickle = records(bytes([1]) + (60_000).to_bytes(3, "big") + bytes(60_000), [1] * 60_004)
    for offset in range(0, len(trickle), 4096):
        assert reader.feed(trickle[offset : offset + 4096]) is None
        if reader.finished:
            break
    assert reader.finished and len(reader.buffer) <= MAX_HELLO + 4096
    assert reader.feed(client_hello()) is None  # finished: nothing more is parsed


def test_parser_needs_whole_hello_and_rejects_other_data():
    with pytest.raises(Incomplete):
        parse_client_hello(bytes([22, 3, 1, 0, 200]) + bytes(10))
    with pytest.raises(NotTls):
        parse_client_hello(b"GET / HTTP/1.1\r\n\r\n")
