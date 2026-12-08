"""IEEE 802.1AR IDevIDs from tiny_test_harness.pki, and how the records
describe them."""

from __future__ import annotations

import http.client
import shutil
import ssl
import subprocess
from datetime import UTC, datetime, timedelta

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec, rsa
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID, ObjectIdentifier

from tiny_test_harness import HttpServer
from tiny_test_harness.http_server import describe_certificate
from tiny_test_harness.pki import (
    ID_ON_HARDWARE_MODULE_NAME,
    NO_EXPIRY,
    TEST_HARDWARE_TYPE,
    CertificateAuthority,
    HardwareModuleName,
    common_name,
    decode_hardware_module_name,
    encode_hardware_module_name,
    hardware_module_name,
    serial_number,
)


@pytest.fixture(scope="module")
def manufacturer():
    """A manufacturer's PKI: a root, and an intermediate that issues IDevIDs."""
    root = CertificateAuthority("Test Manufacturer Root CA")
    return root, CertificateAuthority("Test Manufacturer IDevID CA", issuer=root)


def _chain(pem: bytes) -> list[x509.Certificate]:
    return x509.load_pem_x509_certificates(pem)


def _der(certificate: x509.Certificate) -> bytes:
    return certificate.public_bytes(serialization.Encoding.DER)


def test_an_idevid_has_the_fields_802_1ar_uses(manufacturer):
    root, idevid_ca = manufacturer
    issued = idevid_ca.issue_idevid("SN-0001")
    cert = issued.certificate

    assert serial_number(cert.subject) == "SN-0001"
    assert common_name(cert.subject) == "SN-0001"
    assert hardware_module_name(cert) == HardwareModuleName(TEST_HARDWARE_TYPE, b"SN-0001")
    assert cert.not_valid_after_utc == NO_EXPIRY
    assert cert.not_valid_before_utc <= datetime.now(UTC)
    usage = cert.extensions.get_extension_for_class(x509.KeyUsage)
    assert usage.critical and usage.value.digital_signature and not usage.value.key_cert_sign
    assert cert.extensions.get_extension_for_class(x509.ExtendedKeyUsage).value == x509.ExtendedKeyUsage(
        [ExtendedKeyUsageOID.CLIENT_AUTH]
    )
    assert not cert.extensions.get_extension_for_class(x509.BasicConstraints).value.ca
    assert issued.key_pem is not None and issued.key_pem.startswith(b"-----BEGIN PRIVATE KEY-----")

    # The chain: the IDevID, the IDevID CA, and the root, each signed by the next.
    leaf, intermediate, top = _chain(issued.chain_pem)
    assert intermediate == idevid_ca.certificate and top == root.certificate
    leaf.verify_directly_issued_by(intermediate)
    intermediate.verify_directly_issued_by(top)
    top.verify_directly_issued_by(top)
    assert idevid_ca.chain_pem == idevid_ca.cert_pem + root.cert_pem


@pytest.mark.skipif(shutil.which("openssl") is None, reason="needs the openssl command")
def test_openssl_accepts_an_idevid_that_never_expires(manufacturer, tmp_path):
    root, idevid_ca = manufacturer
    issued = idevid_ca.issue_idevid("SN-0002", hw_serial=b"\x00\x01\x02\xff")
    (tmp_path / "root.pem").write_bytes(root.cert_pem)
    (tmp_path / "intermediate.pem").write_bytes(idevid_ca.cert_pem)
    (tmp_path / "idevid.pem").write_bytes(issued.chain_pem)
    verify = subprocess.run(
        ["openssl", "verify", "-purpose", "sslclient", "-CAfile", "root.pem", "-untrusted", "intermediate.pem",
         "idevid.pem"],
        cwd=tmp_path, capture_output=True, text=True, check=False,
    )  # fmt: skip
    assert verify.returncode == 0, verify.stderr
    text = subprocess.run(
        ["openssl", "x509", "-in", "idevid.pem", "-noout", "-text"],
        cwd=tmp_path, capture_output=True, text=True, check=True,
    ).stdout  # fmt: skip
    assert "Dec 31 23:59:59 9999 GMT" in text
    assert "serialNumber=SN-0002" in text or "serialNumber = SN-0002" in text


def test_an_idevid_can_be_issued_for_a_key_in_the_token(manufacturer):
    _, idevid_ca = manufacturer
    key = ec.generate_private_key(ec.SECP256R1())
    issued = idevid_ca.issue_idevid("SN-0003", public_key=key.public_key(), common_name="sensor-3")
    assert issued.key_pem is None
    assert issued.certificate.public_key() == key.public_key()
    assert common_name(issued.certificate.subject) == "sensor-3"
    assert serial_number(issued.certificate.subject) == "SN-0003"


@pytest.mark.parametrize("key_type", ["P-256", "P-384", "RSA-2048"])
def test_cas_and_idevids_use_the_key_types_802_1ar_allows(key_type):
    root = CertificateAuthority("Root", key_type=key_type)
    idevid_ca = CertificateAuthority("IDevID CA", key_type=key_type, issuer=root)
    issued = idevid_ca.issue_idevid("SN-0004", key_type=key_type)
    cert = issued.certificate
    expected_key = {"P-256": ec.EllipticCurvePublicKey, "P-384": ec.EllipticCurvePublicKey,
                    "RSA-2048": rsa.RSAPublicKey}[key_type]  # fmt: skip
    assert isinstance(cert.public_key(), expected_key)
    assert isinstance(cert.signature_hash_algorithm, hashes.SHA384 if key_type == "P-384" else hashes.SHA256)
    cert.verify_directly_issued_by(idevid_ca.certificate)
    assert isinstance(root.issue("plain", key_type=key_type).certificate.public_key(), expected_key)


def test_an_unknown_key_type_is_refused():
    with pytest.raises(ValueError, match="unknown key type 'P-521': use one of P-256, P-384, RSA-2048"):
        CertificateAuthority("CA", key_type="P-521")


def test_an_idevid_can_have_a_lifetime_and_leave_out_the_hardware_module_name(manufacturer):
    _, idevid_ca = manufacturer
    cert = idevid_ca.issue_idevid("SN-0005", hw_type=None, valid_for=timedelta(minutes=5)).certificate
    assert hardware_module_name(cert) is None
    assert cert.not_valid_after_utc - cert.not_valid_before_utc == timedelta(minutes=5)
    with pytest.raises(x509.ExtensionNotFound):
        cert.extensions.get_extension_for_class(x509.SubjectAlternativeName)


def test_hardware_module_names_round_trip_with_long_values_and_large_arcs(manufacturer):
    _, idevid_ca = manufacturer
    name = HardwareModuleName("1.3.6.1.4.1.4294967295.300.0", bytes(range(256)) * 2)
    assert decode_hardware_module_name(encode_hardware_module_name(name)) == name
    cert = idevid_ca.issue_idevid("SN-0006", hw_type="2.999.70000", hw_serial="A" * 200).certificate
    assert hardware_module_name(cert) == HardwareModuleName("2.999.70000", b"A" * 200)


@pytest.mark.parametrize(
    "der",
    [
        b"",
        b"\x30",
        b"\x31\x00",  # a SET, not a SEQUENCE
        b"\x30\x00\x00",  # something after the SEQUENCE
        b"\x30\x05\x06\x03\x2b",  # truncated
        b"\x30\x84\x00\x00",  # a bad length
        b"\x30\x80",  # an indefinite length, not DER
        b"\x30\x03\x04\x01A",  # no OID
        b"\x30\x05\x06\x01\x2b\x05\x00",  # no OCTET STRING
        b"\x30\x08\x06\x01\x2b\x04\x01A\x04\x00",  # something after it
        b"\x30\x05\x06\x00\x04\x01A",  # an empty OID
        b"\x30\x05\x06\x01\x81\x04\x00",  # an OID that ends mid-arc
    ],
)
def test_a_malformed_hardware_module_name_is_refused(der):
    with pytest.raises(ValueError):
        decode_hardware_module_name(der)


@pytest.mark.parametrize("oid", ["", "1", "3.1", "1.40", "1.x.3", "1.-2"])
def test_an_invalid_hardware_type_is_refused(oid):
    with pytest.raises(ValueError, match="not an OID"):
        encode_hardware_module_name(HardwareModuleName(oid, b"x"))


def test_the_records_describe_an_idevid(manufacturer):
    _, idevid_ca = manufacturer
    printable = describe_certificate(_der(idevid_ca.issue_idevid("SN-0007").certificate))
    assert printable["serial_number"] == "SN-0007"
    assert printable["hardware_module_name"] == {"hw_type": TEST_HARDWARE_TYPE, "hw_serial": "SN-0007"}
    assert printable["not_after"] == "9999-12-31T23:59:59+00:00"

    binary = describe_certificate(_der(idevid_ca.issue_idevid("SN-0008", hw_serial=b"\x01\xfe").certificate))
    assert binary["hardware_module_name"] == {"hw_type": TEST_HARDWARE_TYPE, "hw_serial_hex": "01fe"}

    plain = describe_certificate(_der(idevid_ca.issue("gw-1").certificate))
    assert "serial_number" not in plain and "hardware_module_name" not in plain


def _self_signed(*alt_names: x509.GeneralName) -> x509.Certificate:
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "self")])
    return (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(1)
        .not_valid_before(datetime.now(UTC))
        .not_valid_after(datetime.now(UTC) + timedelta(days=1))
        .add_extension(x509.SubjectAlternativeName(list(alt_names)), critical=False)
        .sign(key, hashes.SHA256())
    )


def test_other_alt_names_are_not_taken_for_a_hardware_module_name():
    upn = x509.OtherName(ObjectIdentifier("1.3.6.1.4.1.311.20.2.3"), b"\x0c\x03a@b")  # a Microsoft UPN
    assert hardware_module_name(_self_signed(x509.DNSName("x"), upn)) is None
    hmn = x509.OtherName(ObjectIdentifier(ID_ON_HARDWARE_MODULE_NAME), b"\x30\x06\x06\x01\x2b\x04\x01A")
    assert hardware_module_name(_self_signed(upn, hmn)) == HardwareModuleName("1.3", b"A")


def test_the_records_show_a_malformed_hardware_module_name():
    other = x509.OtherName(ObjectIdentifier(ID_ON_HARDWARE_MODULE_NAME), b"\x30\x03\x04\x01A")
    summary = describe_certificate(_der(_self_signed(x509.DNSName("x"), other)))
    assert summary["hardware_module_name"] == {"error": "HardwareModuleName: hwType is not an OBJECT IDENTIFIER"}


def test_a_device_s_idevid_is_recorded_with_its_handshake(journal, manufacturer, ca, tmp_path):
    """The device sends its IDevID and the IDevID CA. The server trusts only
    the manufacturer's root, as a cloud service trusts a registered CA."""
    root, idevid_ca = manufacturer
    issued = idevid_ca.issue_idevid("SN-0009")
    (tmp_path / "idevid.pem").write_bytes(issued.chain_pem)
    (tmp_path / "idevid.key").write_bytes(issued.key_pem or b"")

    server_context = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
    ca.issue_cert("localhost").configure_cert(server_context)
    server_context.load_verify_locations(cadata=root.cert_pem.decode())
    server_context.verify_mode = ssl.CERT_REQUIRED
    device = ssl.create_default_context()
    ca.configure_trust(device)
    device.load_cert_chain(tmp_path / "idevid.pem", tmp_path / "idevid.key")

    with HttpServer(journal, ssl_context=server_context) as server:
        connection = http.client.HTTPSConnection("localhost", server.port, context=device)
        connection.request("GET", "/")
        request = server.wait_for_http_request()
        assert request.peer_certificate["serial_number"] == "SN-0009"
        assert request.peer_certificate["hardware_module_name"]["hw_serial"] == "SN-0009"
        assert request.peer_certificate["issuer"] == "CN=Test Manufacturer IDevID CA"
        request.respond(204)
        connection.getresponse()
        connection.close()
