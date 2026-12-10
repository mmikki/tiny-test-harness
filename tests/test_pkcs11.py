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
from tiny_test_harness.tpm import TpmToken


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


@pytest.fixture(params=["softhsm", "tpm"])
def token(request, journal, tmp_path):
    """Each test runs with SoftHSM2 and with tpm2-pkcs11 on a software TPM."""
    if request.param == "softhsm":
        yield SoftToken(journal, tmp_path / "token", label="test")
    else:
        with TpmToken(journal, tmp_path / "token", label="test") as token:
            yield token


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


# --- A token as a factory leaves it (TLS-10) -----------------------------------


@pytest.fixture
def manufacturer():
    from tiny_test_harness.pki import CertificateAuthority

    root = CertificateAuthority("Test Manufacturer Root CA")
    return root, CertificateAuthority("Test Manufacturer IDevID CA", issuer=root)


def verify(certificate, signature: bytes, data: bytes) -> None:
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.asymmetric import padding, rsa

    public_key = certificate.public_key()
    if isinstance(public_key, rsa.RSAPublicKey):
        public_key.verify(signature, data, padding.PKCS1v15(), hashes.SHA256())
    else:
        public_key.verify(signature, data, ec.ECDSA(hashes.SHA256()))


@pytest.mark.parametrize("key_type", ["P-256", "P-384", "RSA-2048"])
def test_a_factory_leaves_an_idevid_whose_key_never_left_the_token(journal, token, tmp_path, manufacturer, key_type):
    from cryptography import x509

    from tiny_test_harness.pki import serial_number

    root, idevid_ca = manufacturer
    start = journal.last_seq
    issued = token.provision_idevid(idevid_ca, "SN-0001", key_type=key_type)
    assert issued.key_pem is None
    key = token.expect_protected_key("idevid")
    assert key["key_type"] == ("RSA" if key_type == "RSA-2048" else "EC")

    objects = {(o.kind, o.label): o for o in token.objects()}
    idevid, ca = objects[("certificate", "idevid")], objects[("certificate", "idevid-ca")]
    assert idevid["id"] == key["id"] == objects[("public_key", "idevid")]["id"] != ""
    assert idevid["subject"] == "CN=SN-0001,2.5.4.5=SN-0001"
    assert ca["subject"] == "CN=Test Manufacturer IDevID CA" and ca["id"] == ""
    assert [o.label for o in token.objects() if o.kind == "certificate"] == ["idevid", "idevid-ca"]  # no root

    certificate = issued.certificate
    assert serial_number(certificate.subject) == "SN-0001"
    assert spki_sha256(certificate.public_key()) == key["public_key_sha256"]
    assert [c.subject for c in x509.load_pem_x509_certificates(issued.chain_pem)][1:] == [
        idevid_ca.certificate.subject, root.certificate.subject]  # fmt: skip

    # The key in the token signs, and the IDevID's public key verifies it.
    env = openssl_config(token, tmp_path / "openssl.cnf")
    keyfile, data = tmp_path / "idevid.key", tmp_path / "data"
    keyfile.write_bytes(uri_pem(token.uri("idevid")))
    data.write_bytes(b"to be signed")
    signature = subprocess.run(["openssl", "dgst", "-sha256", "-sign", str(keyfile), str(data)],
                               env=env, check=True, capture_output=True).stdout  # fmt: skip
    verify(certificate, signature, b"to be signed")

    [provisioned] = [r for r in journal.records(after=start) if r.type == "token.idevid_provisioned"]
    assert provisioned.attributes == {"label": "idevid", "key_type": key_type, "serial_number": "SN-0001",
                                      "ca_labels": ["idevid-ca"]}  # fmt: skip


def test_every_ca_below_the_root_is_stored_and_issue_options_pass_through(token, manufacturer):
    from tiny_test_harness.pki import CertificateAuthority, hardware_module_name

    root, idevid_ca = manufacturer
    line_ca = CertificateAuthority("Test Production Line CA", issuer=idevid_ca)
    issued = token.provision_idevid(line_ca, "SN-0002", object_label="device", common_name="sensor-2",
                                    hw_type=None)  # fmt: skip
    certificates = {o.label: o for o in token.objects() if o.kind == "certificate"}
    assert certificates["device"]["subject"] == "CN=sensor-2,2.5.4.5=SN-0002"
    assert certificates["device-ca"]["subject"] == "CN=Test Production Line CA"
    assert certificates["device-ca-2"]["subject"] == "CN=Test Manufacturer IDevID CA"
    assert len(certificates) == 3
    assert hardware_module_name(issued.certificate) is None


def test_keys_and_certificates_can_be_stored_one_by_one(journal, token, manufacturer):
    root, _ = manufacturer
    start = journal.last_seq
    public_key = token.generate_key("op", object_id=b"\x01")
    key = token.expect_protected_key("op")
    assert key["id"] == "01" and spki_sha256(public_key) == key["public_key_sha256"]

    record = token.write_certificate(root.cert_pem, "root-pem")
    token.write_certificate(root.certificate.public_bytes(serialization.Encoding.DER), "root-der", object_id=b"\x02")
    assert record.attributes == {"label": "root-pem", "id": "", "subject": "CN=Test Manufacturer Root CA",
                                 "size": len(root.certificate.public_bytes(serialization.Encoding.DER))}  # fmt: skip
    certificates = {o.label: o for o in token.objects() if o.kind == "certificate"}
    assert certificates["root-der"]["id"] == "02"
    assert certificates["root-pem"]["issuer"] == certificates["root-der"]["subject"] == "CN=Test Manufacturer Root CA"
    with pytest.raises(ValueError, match="unknown key type"):
        token.generate_key("bad", "P-521")
    [generated] = [r for r in journal.records(after=start) if r.type == "token.key_generated"]
    assert generated.attributes["key_type"] == "P-256" and generated.attributes["id"] == "01"
