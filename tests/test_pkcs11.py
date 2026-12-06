"""Tests of the PKCS#11 token helpers, with SoftHSM2, OpenSSL and Python's ssl."""

from __future__ import annotations

import hashlib
import os
import socket
import ssl
import subprocess
import sys
import threading

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec

from tiny_test_harness import ExpectationFailed
from tiny_test_harness.pkcs11 import SoftToken, find_provider, uri_attribute, uri_from_pem, uri_pem


def spki_sha256(public_key) -> str:
    der = public_key.public_bytes(serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo)
    return hashlib.sha256(der).hexdigest()


def openssl_config(token: SoftToken, path) -> dict[str, str]:
    """An OpenSSL configuration that reaches the token through pkcs11-provider."""
    path.write_text(f"""openssl_conf = init
[init]
providers = providers
alg_section = algorithms
[algorithms]
default_properties = ?provider=default
[providers]
default = default_section
pkcs11 = pkcs11_section
[default_section]
activate = 1
[pkcs11_section]
module = {find_provider()}
pkcs11-module-path = {token.module}
pkcs11-module-token-pin = file:{token.pin_file}
pkcs11-module-quirks = no-deinit no-operation-state
pkcs11-module-encode-provider-uri-to-pem = true
activate = 1
""")
    return {**os.environ, **token.env, "OPENSSL_CONF": str(path)}


@pytest.fixture
def token(journal, tmp_path):
    return SoftToken(journal, tmp_path / "token", label="test")


def test_uri_pem_round_trip():
    uri = "pkcs11:token=gw;object=" + "k" * 200 + ";type=private"
    pem = uri_pem(uri)
    assert pem.startswith(b"-----BEGIN PKCS#11 PROVIDER URI-----")
    assert uri_from_pem(pem) == uri
    assert uri_attribute(uri, "token") == "gw" and uri_attribute(uri, "type") == "private"
    assert uri_from_pem(b"-----BEGIN PRIVATE KEY-----\n...") is None


def test_an_imported_key_is_not_protected(token):
    key = ec.generate_private_key(ec.SECP256R1())
    pem = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                            serialization.NoEncryption())  # fmt: skip
    token.import_key(pem, "factory")
    [imported] = token.private_keys()
    assert imported.label == "factory" and imported["sensitive"] and not imported["extractable"]
    assert imported["public_key_sha256"] == spki_sha256(key.public_key())
    with pytest.raises(ExpectationFailed, match="it was not generated in the token"):
        token.expect_protected_key("factory")


def test_a_key_generated_by_openssl_is_protected_and_works_for_tls(journal, token, tmp_path, ca):
    env = openssl_config(token, tmp_path / "openssl.cnf")
    keyfile = tmp_path / "device.key"
    subprocess.run(["openssl", "genpkey", "-propquery", "?provider=pkcs11", "-algorithm", "EC",
                    "-pkeyopt", "ec_paramgen_curve:P-256", "-pkeyopt", f"pkcs11_uri:{token.uri('gw-1')}",
                    "-out", str(keyfile)], env=env, check=True)  # fmt: skip
    assert uri_from_pem(keyfile.read_bytes()) is not None  # only a URI on disk
    key = token.expect_protected_key("gw-1")

    # Python's ssl, in a child process with the provider, uses the key in a handshake.
    csr = subprocess.run(["openssl", "req", "-new", "-key", str(keyfile), "-subj", "/CN=gw-1"],
                         env=env, check=True, capture_output=True).stdout  # fmt: skip
    from datetime import timedelta

    from tiny_test_harness.pki import CertificateAuthority, load_csr

    assert spki_sha256(load_csr(csr).public_key()) == key["public_key_sha256"]
    device_ca = CertificateAuthority("Token test CA")
    (tmp_path / "device.crt").write_bytes(device_ca.sign_csr(csr, valid_for=timedelta(hours=1)).chain_pem)

    server = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
    ca.issue_cert("localhost").configure_cert(server)
    server.load_verify_locations(cadata=device_ca.cert_pem.decode())
    server.verify_mode = ssl.CERT_REQUIRED
    listener = socket.create_server(("127.0.0.1", 0))
    seen = {}

    def serve():
        sock, _ = listener.accept()
        with server.wrap_socket(sock, server_side=True) as tls:
            seen["cn"] = dict(x[0] for x in tls.getpeercert()["subject"])["commonName"]
            tls.recv(1)

    thread = threading.Thread(target=serve)
    thread.start()
    ca_file = tmp_path / "ca.pem"
    ca.cert_pem.write_to_path(ca_file)
    client = f"""
import socket, ssl
c = ssl.create_default_context(cafile={str(ca_file)!r})
c.load_cert_chain({str(tmp_path / "device.crt")!r}, {str(keyfile)!r})
sock = socket.create_connection(("127.0.0.1", {listener.getsockname()[1]}))
with c.wrap_socket(sock, server_hostname="localhost") as t:
    t.sendall(b"x")
"""
    subprocess.run([sys.executable, "-c", client], env=env, check=True, timeout=20)
    thread.join(5)
    assert seen["cn"] == "gw-1"
