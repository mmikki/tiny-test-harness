"""Revoked certificates (TLS-11): the lists that a CA makes, and what a real
broker does with them. docs/architecture.md, section 5.4."""

from __future__ import annotations

import signal
import socket
import ssl
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
import trustme
from cryptography import x509
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec, ed25519, rsa

from tiny_test_harness import HarnessError, HttpServer
from tiny_test_harness.mqtt import Mosquitto, MqttClient
from tiny_test_harness.mqtt_proxy import MqttProxy
from tiny_test_harness.pki import CertificateAuthority, Issued, common_name

REVOKED = "SSLV3_ALERT_CERTIFICATE_REVOKED"


@pytest.fixture(scope="module")
def pki():
    """A manufacturer with two devices, and a CA made by trustme for the
    server and the harness's own client."""
    root = CertificateAuthority("Test Manufacturer Root CA")
    idevid_ca = CertificateAuthority("Test Manufacturer IDevID CA", issuer=root)
    server = trustme.CA()
    return SimpleNamespace(
        root=root, idevid_ca=idevid_ca, server=server,
        server_ca=CertificateAuthority.load(server.cert_pem.bytes(), server.private_key_pem.bytes()),
        good=idevid_ca.issue_idevid("SN-0001"), stolen=idevid_ca.issue_idevid("SN-0002"),
    )  # fmt: skip


@pytest.fixture
def start(journal, pki, tmp_path):
    """Start a broker with these lists."""
    brokers = []
    cert = pki.server.issue_cert("localhost")
    cert.cert_chain_pems[0].write_to_path(tmp_path / "cert.pem")
    cert.private_key_pem.write_to_path(tmp_path / "key.pem")
    (tmp_path / "ca.pem").write_bytes(pki.server.cert_pem.bytes() + pki.root.cert_pem)

    def start(*lists: bytes) -> Mosquitto:
        broker = Mosquitto(journal, tmp_path / "broker", certfile=tmp_path / "cert.pem", keyfile=tmp_path / "key.pem",
                           cafile=tmp_path / "ca.pem", revocation_lists=lists)  # fmt: skip
        brokers.append(broker)
        broker.start()
        return broker

    yield start
    for broker in brokers:
        broker.close()


@pytest.fixture
def handshake(pki, tmp_path):
    """A device's TLS handshake: None if the server accepts its certificate,
    or the alert. With TLS 1.2, where the server decides before the
    handshake ends, so the alert always arrives."""

    def handshake(port: int, device: Issued) -> str | None:
        context = ssl.create_default_context(cadata=pki.server.cert_pem.bytes().decode())
        context.maximum_version = ssl.TLSVersion.TLSv1_2
        identity = tmp_path / "identity.pem"
        identity.write_bytes(device.key_pem + device.chain_pem)
        context.load_cert_chain(identity)
        with socket.create_connection(("127.0.0.1", port), 5) as sock:
            try:
                context.wrap_socket(sock, server_hostname="localhost").close()
            except ssl.SSLError as error:
                return error.reason
        return None

    return handshake


# --- The CA -----------------------------------------------------------------


def test_a_list_names_the_revoked_and_is_signed_by_the_ca(pki):
    before = datetime.now(UTC).replace(microsecond=0)
    crl = x509.load_pem_x509_crl(pki.idevid_ca.revocation_list([pki.stolen, pki.stolen.certificate]))
    assert crl.issuer == pki.idevid_ca.certificate.subject
    assert crl.is_signature_valid(pki.idevid_ca.certificate.public_key())
    assert [entry.serial_number for entry in crl] == [pki.stolen.certificate.serial_number]
    assert before <= crl.last_update_utc <= datetime.now(UTC)
    assert timedelta(hours=23) < crl.next_update_utc - datetime.now(UTC) <= timedelta(days=1)

    # The CA remembers nobody, but each list's number is higher.
    later = x509.load_pem_x509_crl(pki.idevid_ca.revocation_list())
    assert not list(later)
    numbers = [c.extensions.get_extension_for_class(x509.CRLNumber).value.crl_number for c in (crl, later)]
    assert numbers[0] < numbers[1]


def test_a_list_can_have_expired(pki):
    crl = x509.load_pem_x509_crl(pki.idevid_ca.revocation_list(valid_for=timedelta(hours=-1)))
    assert crl.last_update_utc < crl.next_update_utc < datetime.now(UTC)


def test_a_ca_revokes_only_what_it_issued(pki):
    namesake = CertificateAuthority("Test Manufacturer IDevID CA")
    for ca in (pki.root, namesake):
        with pytest.raises(ValueError, match=f"SN-0002.* was not issued by {ca.name}"):
            ca.revocation_list([pki.stolen])


def _pem(key) -> bytes:
    return key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                             serialization.NoEncryption())  # fmt: skip


@pytest.mark.parametrize("key_type", ["P-256", "P-384", "RSA-2048"])
def test_a_loaded_ca_does_what_the_original_does(key_type):
    root = CertificateAuthority("Root", key_type=key_type)
    original = CertificateAuthority("Issuing", key_type=key_type, issuer=root)
    loaded = CertificateAuthority.load(original.chain_pem, _pem(original._key))
    assert (loaded.name, loaded.key_type) == ("Issuing", key_type)
    assert (loaded.cert_pem, loaded.chain_pem) == (original.cert_pem, original.chain_pem)
    issued = loaded.issue("device")
    issued.certificate.verify_directly_issued_by(original.certificate)
    assert list(x509.load_pem_x509_crl(original.revocation_list([issued])))


def test_a_ca_without_a_common_name_has_a_name(pki):
    assert common_name(pki.server_ca.certificate.subject) is None
    assert pki.server_ca.name == pki.server_ca.certificate.subject.rfc4514_string()


def test_a_ca_is_not_loaded_with_a_wrong_key(pki):
    with pytest.raises(ValueError, match="not the certificate's"):
        CertificateAuthority.load(pki.root.cert_pem, _pem(ec.generate_private_key(ec.SECP256R1())))


@pytest.mark.parametrize(
    ("key", "name"),
    [
        (ec.generate_private_key(ec.SECP521R1()), "secp521r1"),
        (rsa.generate_private_key(65537, 3072), "RSA-3072"),
        (ed25519.Ed25519PrivateKey.generate(), "Ed25519PrivateKey"),
    ],
)
def test_a_ca_with_another_key_type_is_not_loaded(pki, key, name):
    now = datetime.now(UTC)
    certificate = (
        x509.CertificateBuilder().subject_name(pki.root.certificate.subject).issuer_name(pki.root.certificate.subject)
        .public_key(key.public_key()).serial_number(1).not_valid_before(now).not_valid_after(now + timedelta(days=1))
        .sign(pki.root._key, pki.root._hash())
    )  # fmt: skip
    with pytest.raises(ValueError, match=f"unknown key type '{name}'"):
        CertificateAuthority.load(certificate.public_bytes(serialization.Encoding.PEM), _pem(key))


# --- The broker ---------------------------------------------------------------


def test_the_broker_refuses_a_revoked_device_until_it_is_let_in_again(journal, pki, start, handshake):
    ours = pki.server_ca.revocation_list()
    broker = start(pki.idevid_ca.revocation_list([pki.stolen]), ours)
    assert handshake(broker.port, pki.good) is None
    assert handshake(broker.port, pki.stolen) == REVOKED

    broker.reload(revocation_lists=[pki.idevid_ca.revocation_list(), ours])
    assert handshake(broker.port, pki.stolen) is None
    broker.reload(revocation_lists=[pki.idevid_ca.revocation_list([pki.stolen, pki.good]), ours])
    assert handshake(broker.port, pki.good) == handshake(broker.port, pki.stolen) == REVOKED
    broker.restart()  # with the lists it had last
    assert handshake(broker.port, pki.good) == REVOKED


def test_the_records_say_who_is_revoked(journal, pki, start):
    lists = [pki.idevid_ca.revocation_list([pki.stolen]), pki.server_ca.revocation_list()]
    mark = journal.last_seq
    broker = start(*lists)
    serial = f"{pki.stolen.certificate.serial_number:x}"
    started = next(r for r in journal.records(mark) if r.type == "broker.started")
    theirs, ours = started.attributes["revocation_lists"]
    assert (theirs["issuer"], theirs["revoked"]) == ("CN=Test Manufacturer IDevID CA", [serial])
    assert (ours["issuer"], ours["revoked"]) == (pki.server_ca.name, [])
    expires = x509.load_pem_x509_crl(lists[0]).next_update_utc
    assert datetime.fromisoformat(theirs["expires"]) == expires

    reloaded = broker.reload(revocation_lists=[pki.idevid_ca.revocation_list(), lists[1]])
    requested = next(r for r in journal.records() if r.seq == reloaded.related_to)
    now = requested.attributes["revocation_lists"][0]
    assert now["revoked"] == [] and now["number"] > theirs["number"]
    # A reload that changes nothing says nothing of the lists.
    reloaded = broker.reload()
    requested = next(r for r in journal.records() if r.seq == reloaded.related_to)
    assert "revocation_lists" not in requested.attributes


def test_an_open_connection_outlives_its_certificate(journal, pki, start, tmp_path):
    ours = pki.server_ca.revocation_list()
    broker = start(pki.idevid_ca.revocation_list(), ours)
    context = ssl.create_default_context(cadata=pki.server.cert_pem.bytes().decode())
    (tmp_path / "device.pem").write_bytes(pki.stolen.key_pem + pki.stolen.chain_pem)
    context.load_cert_chain(tmp_path / "device.pem")
    mark = journal.last_seq
    with MqttClient(journal, "localhost", broker.port, name="device", subscribe=["t"], ssl_context=context) as device:
        broker.reload(revocation_lists=[pki.idevid_ca.revocation_list([pki.stolen]), ours])
        device.publish("t", "still here")
        assert not [r for r in journal.records(mark) if r.type == "mqtt.disconnected"]


def test_an_expired_list_shuts_out_everyone_of_its_ca(pki, start, handshake):
    broker = start(pki.idevid_ca.revocation_list(valid_for=timedelta(hours=-1)), pki.server_ca.revocation_list())
    assert handshake(broker.port, pki.good) == "SSLV3_ALERT_CERTIFICATE_EXPIRED"


def test_without_its_cas_list_a_client_is_refused(pki, start, handshake):
    broker = start(pki.server_ca.revocation_list())
    assert handshake(broker.port, pki.good) == "TLSV1_ALERT_UNKNOWN_CA"


def test_lists_that_the_broker_can_not_read_again_are_an_error(pki, start, handshake):
    broker = start(pki.idevid_ca.revocation_list([pki.stolen]), pki.server_ca.revocation_list())
    broker.reload()
    assert handshake(broker.port, pki.stolen) == REVOKED
    broker.revocation_file.unlink()
    with pytest.raises(HarnessError, match="(?s)can't read its revocation lists, and lets everyone in.*revoked.pem"):
        broker.reload()
    assert handshake(broker.port, pki.stolen) is None  # why it is an error


def test_a_broker_that_hangs_after_a_reload_is_an_error(pki, start):
    broker = start(pki.idevid_ca.revocation_list(), pki.server_ca.revocation_list())
    reloaded = broker.reload()
    broker._process.send_signal(signal.SIGSTOP)
    try:
        with pytest.raises(HarnessError, match="did not take a connection in 0.2 s after reloading"):
            broker._check_revocation_lists_read(reloaded, 0.2)
    finally:
        broker._process.send_signal(signal.SIGCONT)


def test_lists_that_would_not_do_what_they_say_are_refused(journal, pki, start, tmp_path):
    ours, theirs = pki.server_ca.revocation_list(), pki.idevid_ca.revocation_list()
    broker = start(ours, theirs)
    before = broker.revocation_file.read_bytes()
    for lists, message in (
        ([], "no revocation lists"),
        ([ours, theirs, pki.idevid_ca.revocation_list([pki.stolen])], "two revocation lists from CN=Test Manufacturer"),
        ([ours + theirs], "is one CRL in PEM"),
        ([pki.root.cert_pem], "is one CRL in PEM"),
    ):
        with pytest.raises(ValueError, match=message):
            broker.reload(revocation_lists=lists)
        with pytest.raises(ValueError, match=message):
            start(*lists)
    assert broker.revocation_file.read_bytes() == before

    # Two CAs may have the same name.
    broker.reload(revocation_lists=[ours, theirs, CertificateAuthority(pki.idevid_ca.name).revocation_list()])


def test_a_list_from_another_program_is_enough(pki, start):
    now = datetime.now(UTC)
    bare = (
        x509.CertificateRevocationListBuilder().issuer_name(pki.idevid_ca.certificate.subject)
        .last_update(now).next_update(now + timedelta(days=1)).sign(pki.idevid_ca._key, pki.idevid_ca._hash())
    )  # fmt: skip
    broker = start(bare.public_bytes(serialization.Encoding.PEM), pki.server_ca.revocation_list())
    assert broker._revocation_lists[0]["number"] is None


def test_a_broker_without_lists_has_none_to_change(journal, pki, tmp_path):
    cert = pki.server.issue_cert("localhost")
    cert.cert_chain_pems[0].write_to_path(tmp_path / "cert.pem")
    cert.private_key_pem.write_to_path(tmp_path / "key.pem")
    pki.server.cert_pem.write_to_path(tmp_path / "ca.pem")
    with Mosquitto(journal, tmp_path / "b", certfile=tmp_path / "cert.pem", keyfile=tmp_path / "key.pem",
                   cafile=tmp_path / "ca.pem") as broker:  # fmt: skip
        started = broker.start()
        assert "revocation_lists" not in started.attributes
        assert "crlfile" not in broker.config_file.read_text()
        with pytest.raises(RuntimeError, match="created without revocation_lists"):
            broker.reload(revocation_lists=[pki.server_ca.revocation_list()])


# --- The harness's own servers (docs/device-identity.md) --------------------


@pytest.mark.parametrize("kind", ["http", "mqtt proxy"])
def test_a_server_of_the_harness_checks_a_list_too(journal, pki, handshake, tmp_path, kind):
    context = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH, cadata=pki.root.cert_pem.decode())
    pki.server.issue_cert("localhost").configure_cert(context)
    context.verify_mode = ssl.CERT_REQUIRED
    (tmp_path / "revoked.pem").write_bytes(pki.idevid_ca.revocation_list([pki.stolen]))
    context.load_verify_locations(tmp_path / "revoked.pem")
    context.verify_flags |= ssl.VERIFY_CRL_CHECK_LEAF

    server = (
        HttpServer(journal, ssl_context=context)
        if kind == "http"
        else MqttProxy(journal, "127.0.0.1", 1, server_context=context)
    )
    with server:
        assert handshake(server.port, pki.stolen) == REVOKED
        assert handshake(server.port, pki.good) is None
