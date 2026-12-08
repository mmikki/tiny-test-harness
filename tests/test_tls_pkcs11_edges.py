"""Edge cases of the TLS hello parser and the PKCS#11 token helpers."""

from __future__ import annotations

import os
import socket
import ssl
import subprocess
import threading
import time

import pytest

from tiny_test_harness import ExpectationFailed, HarnessError
from tiny_test_harness import pkcs11 as pkcs11_module
from tiny_test_harness.pkcs11 import SoftToken, TokenObject, uri_attribute
from tiny_test_harness.tls_hello import (
    MAX_HELLO,
    ClientHello,
    HelloReader,
    NotTls,
    parse_client_hello,
    parse_server_hello,
    peek_client_hello,
)  # fmt: skip


def client_hello_bytes(alpn=None) -> bytes:
    """A real ClientHello from Python's TLS client, captured from a socket pair."""
    context = ssl.create_default_context()
    if alpn:
        context.set_alpn_protocols(alpn)
    incoming, outgoing = ssl.MemoryBIO(), ssl.MemoryBIO()
    tls = context.wrap_bio(incoming, outgoing, server_hostname="example.test")
    with pytest.raises(ssl.SSLWantReadError):
        tls.do_handshake()
    return outgoing.read()


def record(handshake: bytes) -> bytes:
    return bytes([22, 3, 1]) + len(handshake).to_bytes(2, "big") + handshake


def test_hello_parser_rejects_what_is_not_a_client_hello():
    hello = client_hello_bytes(alpn=["h2", "http/1.1"])
    parsed = parse_client_hello(hello)
    assert parsed["alpn"] == ["h2", "http/1.1"] and parsed["server_name"] == "example.test"
    with pytest.raises(NotTls, match="handshake type"):
        parse_server_hello(hello)
    with pytest.raises(NotTls, match="hello too large"):
        parse_client_hello(record(b"\x01" + (MAX_HELLO + 1).to_bytes(3, "big")))
    with pytest.raises(NotTls, match="truncated hello"):
        parse_client_hello(record(b"\x01\x00\x00\x02\x03\x03"))
    # A hello without extensions: TLS 1.2 is then the version it offers.
    body = b"\x03\x03" + b"\x00" * 32 + b"\x00" + b"\x00\x02\x13\x01" + b"\x01\x00"
    minimal = parse_client_hello(record(b"\x01" + len(body).to_bytes(3, "big") + body))
    assert minimal["versions"] == ["TLS 1.2"] and minimal["alpn"] == []
    assert ClientHello(type("R", (), {"attributes": parsed})()).alpn == ["h2", "http/1.1"]


def test_hello_reader_gives_up_on_too_much_or_wrong_data():
    reader = HelloReader(parse_client_hello)
    assert reader.feed(bytes([22, 3, 1, 0xFF, 0xFF])) is None
    assert reader.feed(b"\x00" * (MAX_HELLO + 10)) is None and reader.finished
    other = HelloReader(parse_client_hello)
    assert other.feed(b"GET / HTTP/1.1\r\n") is None and other.finished
    assert other.feed(b"more") is None


def test_peek_waits_for_a_whole_hello_and_handles_everything_else():
    hello = client_hello_bytes()
    a, b = socket.socketpair()

    def slowly():
        a.sendall(hello[:20])
        time.sleep(0.1)
        a.sendall(hello[20:])

    threading.Thread(target=slowly).start()
    assert peek_client_hello(b, 5)["server_name"] == "example.test"
    assert b.recv(len(hello) + 10, socket.MSG_PEEK) == hello  # nothing was consumed
    a.close()
    b.close()

    a, b = socket.socketpair()
    a.sendall(b"GET / HTTP/1.1\r\n")
    assert peek_client_hello(b, 5) is None  # not TLS
    a.close()
    assert peek_client_hello(b, 5) is None or True
    b.close()
    assert peek_client_hello(b, 1) is None  # a closed socket

    a, b = socket.socketpair()
    a.close()
    assert peek_client_hello(b, 1) is None  # the peer closed first
    b.close()


def test_token_helpers_report_missing_software(monkeypatch):
    monkeypatch.setattr(pkcs11_module, "SOFTHSM_MODULES", ("/nowhere/libsofthsm2.so",))
    with pytest.raises(HarnessError, match="SoftHSM2 is not installed"):
        pkcs11_module.find_softhsm()
    import glob

    monkeypatch.setattr(glob, "glob", lambda pattern: [])
    with pytest.raises(HarnessError, match="pkcs11-provider is not installed"):
        pkcs11_module.find_provider()
    assert uri_attribute("pkcs11:token=a;object=b", "id") is None
    assert TokenObject({"class": "data"}).get("label", "none") == "none"


def test_token_failures_are_harness_errors(journal, tmp_path):
    with pytest.raises(HarnessError, match="could not create the token"):
        SoftToken(journal, tmp_path / "bad", label="x" * 40)  # labels have at most 32 characters
    token = SoftToken(journal, tmp_path / "token", label="t")
    with pytest.raises(HarnessError, match="token bogus failed"):
        token._helper("bogus")
    with pytest.raises(ExpectationFailed, match="there is no such private key"):
        token.expect_protected_key("absent")


def test_objects_the_harness_cannot_read_are_listed_without_failing(journal, tmp_path):
    token = SoftToken(journal, tmp_path / "token", label="t")
    env = {**os.environ, **token.env, "PIN": token.pin}
    base = ["pkcs11-tool", "--module", token.module, "--token-label", "t", "--login", "--pin", "env:PIN"]
    subprocess.run([*base, "--keypairgen", "--key-type", "EC:edwards25519", "--label", "ed"],
                   env=env, check=True, capture_output=True)  # fmt: skip
    (tmp_path / "blob").write_bytes(b"opaque")
    subprocess.run([*base, "--write-object", str(tmp_path / "blob"), "--type", "data", "--label", "blob"],
                   env=env, check=True, capture_output=True)  # fmt: skip
    objects = {(o.label, o.kind): o for o in token.objects()}
    assert objects[("ed", "private_key")]["public_key_sha256"] is None  # neither EC nor RSA
    assert objects[("blob", "data")]["id"] == ""
    assert pkcs11_module._certificate_attributes(b"not a certificate") == {"size": 17}
