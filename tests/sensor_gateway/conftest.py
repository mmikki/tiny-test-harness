"""Fixtures for testing the sensor gateway (docs/reference-app.md).

Every test gets its own broker, so retained messages and sessions never leak
between tests. The gateway reaches the broker through a TCP proxy (`link`),
which lets tests inject network faults. The cloud application connects to the
broker directly, so faults on the link never affect what it sees. The update
server, which serves bundles, requires the gateway's device certificate.

The provisioning service signs device certificates with `device_ca`, and
accepts the factory certificate, signed by `factory_ca`, for enrollment. The
broker trusts device certificates from both `ca` and `device_ca`.

The gateway's log is checked against its contract, log-events.toml, in every
test.

After each test, the journal is checked for private keys (REC-9).

Keys are files by default. With GATEWAY_KEY_STORAGE=pkcs11, every test keeps
the gateway's keys in a SoftHSM2 token instead (`token`), and the gateway
reaches them through PKCS#11. Tests that ask for `token` always do.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import sqlite3
import ssl
import sys
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
import trustme
from cryptography.hazmat.primitives import serialization

from tiny_test_harness import (
    Directory,
    DutProcess,
    ExpectationFailed,
    HttpServer,
    Journal,
    Record,
    TcpProxy,
)  # fmt: skip
from tiny_test_harness.mqtt import Mosquitto, MqttClient
from tiny_test_harness.mqtt_proxy import MqttProxy
from tiny_test_harness.pkcs11 import SoftToken, uri_attribute, uri_from_pem, uri_pem
from tiny_test_harness.pki import CertificateAuthority, Issued

from .helpers import DEVICE_ID

GATEWAY = Path(__file__).parents[2] / "examples" / "sensor_gateway" / "gateway.py"
LOG_EVENTS = GATEWAY.with_name("log-events.toml")

# Short times, so that scenarios run in seconds.
TEST_CONFIG = {
    "batch_max_readings": 10,
    "batch_interval": 0.5,
    "status_interval": 30,
    "backoff_base": 0.05,
    "backoff_max": 0.5,
    "keepalive": 5,
    "connect_timeout": 2,
    "http_timeout": 2,
}


def write_identity(cert: trustme.LeafCert, certfile: Path, keyfile: Path) -> None:
    certfile.write_bytes(b"".join(pem.bytes() for pem in cert.cert_chain_pems))
    cert.private_key_pem.write_to_path(keyfile)
    os.chmod(keyfile, 0o600)


@pytest.fixture(scope="session", autouse=True)
def describe_dut(run_journal):
    """Record which gateway, and which injected bugs, this run tested."""
    version = re.search(r'^VERSION = "(.+)"', GATEWAY.read_text(), re.MULTILINE)
    bugs = [b for b in os.environ.get("GATEWAY_BUGS", "").split(",") if b]
    run_journal.set_metadata(
        dut="sensor gateway",
        dut_version=version.group(1) if version else None,
        bugs=bugs,
        key_storage=os.environ.get("GATEWAY_KEY_STORAGE", "file"),
    )


@pytest.fixture
def key_storage(request) -> str:
    """Where the gateway keeps its keys: "file" or "pkcs11"."""
    if "token" in request.fixturenames:
        return "pkcs11"
    storage = os.environ.get("GATEWAY_KEY_STORAGE", "file")
    if storage not in ("file", "pkcs11"):
        raise ValueError(f"GATEWAY_KEY_STORAGE must be file or pkcs11, not {storage!r}")
    return storage


@pytest.fixture
def token(journal, tmp_path):
    """The gateway's PKCS#11 token: SoftHSM2, standing in for a TPM or OP-TEE."""
    return SoftToken(journal, tmp_path / "token", label="gateway")


class Keys:
    """Puts keys where the gateway keeps them: files, or the token with a
    URI file. Keys installed this way were made outside the token, as a
    factory or an earlier test step would."""

    def __init__(self, token: SoftToken | None):
        self.token = token

    def install(self, key_pem: bytes, keyfile: Path, label: str) -> bytes:
        """Install a key, and return what the key file holds."""
        if self.token is None:
            data = key_pem
        else:
            self.token.import_key(key_pem, label)
            data = uri_pem(self.token.uri(label))
        keyfile.write_bytes(data)
        os.chmod(keyfile, 0o600)
        return data

    def public_key_sha256(self, keyfile: Path) -> str:
        """The SHA-256 of the public key of the key that `keyfile` stands for."""
        data = keyfile.read_bytes()
        uri = uri_from_pem(data)
        if uri is None:
            key = serialization.load_pem_private_key(data, password=None)
            der = key.public_key().public_bytes(
                serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo
            )
            return hashlib.sha256(der).hexdigest()
        assert self.token is not None, "a URI key file, but no token"
        label = uri_attribute(uri, "object")
        [key] = [k for k in self.token.private_keys() if k.label == label]
        return key["public_key_sha256"]


@pytest.fixture
def keys(key_storage, request) -> Keys:
    return Keys(request.getfixturevalue("token") if key_storage == "pkcs11" else None)


@pytest.fixture(scope="session")
def other_ca():
    """A CA that the gateway does not trust."""
    return trustme.CA()


@pytest.fixture(scope="session")
def device_ca():
    """The CA that the provisioning service uses for device certificates."""
    return CertificateAuthority("Test device CA")


@pytest.fixture(scope="session")
def factory_ca():
    return CertificateAuthority("Test factory CA")


@pytest.fixture(scope="session")
def untrusted_device_ca():
    """A CA whose device certificates the broker rejects."""
    return CertificateAuthority("Untrusted device CA")


@pytest.fixture(autouse=True)
def no_private_keys_recorded(journal, tmp_path):
    """Fail the test if any private key from its files reached the database."""
    yield
    keys = []
    for path in tmp_path.rglob("*"):
        if path.is_file() and path.stat().st_size < 100_000:
            for match in re.finditer(rb"-----BEGIN [A-Z ]*PRIVATE KEY-----(.*?)-----END",
                                     path.read_bytes(), re.DOTALL):  # fmt: skip
                keys.append(b"".join(match.group(1).split()))
    with closing(sqlite3.connect(journal.path)) as db:
        rows = db.execute(
            "SELECT seq, body, attributes FROM records WHERE run_id = ? AND test_id = ?",
            (journal.run_id, journal.test_id),
        ).fetchall()
    for seq, body, attributes in rows:
        stored = (body or b"") + attributes.encode()
        # A key can appear as PEM text, or as base64 without its line breaks.
        if b"PRIVATE KEY-----" in stored or any(k[:48] in stored for k in keys):
            raise ExpectationFailed(f"record #{seq} contains a private key")


@pytest.fixture
def broker_cert(request, ca, other_ca):
    """The broker's certificate. Tests can ask for a bad one with
    @pytest.mark.parametrize("broker_cert", [...], indirect=True)."""
    kind = getattr(request, "param", "valid")
    if kind == "valid":
        return ca.issue_cert("localhost")
    if kind == "untrusted":
        return other_ca.issue_cert("localhost")
    if kind == "wrong-host":
        return ca.issue_cert("broker.example")
    now = datetime.now(UTC)
    if kind == "expired":
        return ca.issue_cert("localhost", not_after=now - timedelta(days=1))
    if kind == "not-yet-valid":
        return ca.issue_cert("localhost", not_before=now + timedelta(days=1))
    raise ValueError(kind)


@pytest.fixture
def broker(journal, tmp_path, ca, device_ca, broker_cert):
    workdir = tmp_path / "broker"
    workdir.mkdir()
    write_identity(broker_cert, workdir / "cert.pem", workdir / "key.pem")
    (workdir / "clients-ca.pem").write_bytes(ca.cert_pem.bytes() + device_ca.cert_pem)
    with Mosquitto(
        journal, workdir, certfile=workdir / "cert.pem", keyfile=workdir / "key.pem",
        cafile=workdir / "clients-ca.pem",
    ) as broker:  # fmt: skip
        broker.start()
        yield broker


@pytest.fixture
def cloud_context(ca):
    """TLS settings for the cloud application, which is part of the test
    setup. It accepts any broker certificate, because some tests give the
    broker a bad one on purpose."""
    context = ssl.create_default_context(ssl.Purpose.SERVER_AUTH)
    context.check_hostname = False
    context.verify_mode = ssl.CERT_NONE
    ca.issue_cert("cloud", common_name="cloud").configure_cert(context)
    return context


@pytest.fixture
def cloud(journal, broker, cloud_context):
    with MqttClient(
        journal, "localhost", broker.port, name="cloud", subscribe=["devices/#"],
        ssl_context=cloud_context,
    ) as client:  # fmt: skip
        yield client


@pytest.fixture
def mqtt_proxy(journal, broker, ca, device_ca):
    """An MQTT-aware proxy in front of the broker, which ends TLS and records
    every packet (docs/architecture.md, section 5.1). When a test asks for
    it, `link` leads to it instead of to the broker:

        gateway -> link (TCP faults) -> mqtt_proxy (packets) -> broker

    The proxy checks device certificates as the broker would, and connects to
    the broker with a certificate that has the device's common name, so the
    broker still sees the device's identity. Tests of the broker's own
    certificate checks, such as T16, must not use it.
    """
    server = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
    ca.issue_cert("localhost").configure_cert(server)
    server.load_verify_locations(cadata=ca.cert_pem.bytes().decode() + device_ca.cert_pem.decode())
    server.verify_mode = ssl.CERT_REQUIRED

    def upstream(certificate: dict | None) -> ssl.SSLContext:
        context = ssl.create_default_context()
        ca.configure_trust(context)
        name = (certificate or {}).get("common_name") or "mqtt-proxy"
        ca.issue_cert(name, common_name=name).configure_cert(context)
        return context

    with MqttProxy(journal, "localhost", broker.port, name="mqtt", server_context=server,
                   upstream_context=upstream) as proxy:  # fmt: skip
        yield proxy


@pytest.fixture
def link(journal, broker, request):
    """The network between the gateway and the broker, or the MQTT proxy if
    the test uses `mqtt_proxy`."""
    port = request.getfixturevalue("mqtt_proxy").port if "mqtt_proxy" in request.fixturenames else broker.port
    with TcpProxy(journal, "127.0.0.1", port, name="link") as proxy:
        yield proxy


class Gateway(DutProcess):
    """The gateway process. start() takes configuration overrides."""

    def __init__(self, journal: Journal, root: Path, config: dict[str, Any], broker_port: int, keys: Keys):
        self.config_file = root / "gateway.json"
        self.config = config
        self.identity = Path(config["state_dir"]) / "identity"
        self.broker_port = broker_port
        self.keys = keys
        super().__init__(
            journal, [sys.executable, GATEWAY, "--config", self.config_file], name="gateway",
            env=keys.token.env if keys.token else None, contract=LOG_EVENTS,
        )  # fmt: skip

    def use_identity(self, issued: Issued) -> bytes:
        """Give the gateway this device certificate and key. Returns what
        device.key holds: the key, or its URI if keys are in the token."""
        assert issued.key_pem is not None
        (self.identity / "device.crt").write_bytes(issued.chain_pem)
        stored = self.keys.install(
            issued.key_pem, self.identity / "device.key", f"installed-{issued.certificate.serial_number:x}"
        )
        (self.identity / "mqtt.json").write_text(json.dumps({"host": "localhost", "port": self.broker_port}))
        return stored

    def remove_identity(self) -> None:
        """Make the gateway start as if new from the factory."""
        shutil.rmtree(self.identity)
        self.identity.mkdir()

    def start(self, **overrides: Any) -> Record:
        self.config.update(overrides)
        self.config_file.write_text(json.dumps(self.config, indent=2))
        return super().start()


@pytest.fixture
def update_server(journal, ca, device_ca):
    """The HTTPS server for bundles. It accepts only device certificates: from
    the CA, or from the provisioning service after enrollment."""
    context = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
    ca.issue_cert("localhost").configure_cert(context)
    ca.configure_trust(context)
    context.load_verify_locations(cadata=device_ca.cert_pem.decode())
    context.verify_mode = ssl.CERT_REQUIRED
    with HttpServer(journal, name="updates", ssl_context=context) as server:
        yield server


@pytest.fixture
def provisioning(journal, ca, factory_ca, device_ca):
    """The provisioning service. It requires a factory or device certificate."""
    context = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
    ca.issue_cert("localhost").configure_cert(context)
    context.load_verify_locations(cadata=(factory_ca.cert_pem + device_ca.cert_pem).decode())
    context.verify_mode = ssl.CERT_REQUIRED
    with HttpServer(journal, name="provisioning", ssl_context=context) as server:
        yield server


@pytest.fixture
def state(journal, tmp_path):
    """The gateway's state directory. Its top-level JSON files are watched."""
    path = tmp_path / "state"
    path.mkdir()
    with Directory(journal, path, name="state", pattern="*.json") as directory:
        yield directory


@pytest.fixture
def gateway(journal, tmp_path, ca, ca_file, spool, state, link, factory_ca, provisioning, keys):
    """The gateway with a device certificate, connecting through `link`."""
    identity = state.path / "identity"
    identity.mkdir()
    initial = ca.issue_cert(DEVICE_ID, common_name=DEVICE_ID)
    (identity / "device.crt").write_bytes(b"".join(pem.bytes() for pem in initial.cert_chain_pems))
    keys.install(initial.private_key_pem.bytes(), identity / "device.key", "initial")
    (identity / "mqtt.json").write_text(json.dumps({"host": "localhost", "port": link.port}))
    config = {
        "device_id": DEVICE_ID,
        "spool_dir": str(spool.path),
        "state_dir": str(state.path),
        "ca_file": str(ca_file),
        **factory_identity(tmp_path / "factory", factory_ca, keys),
        "provisioning_url": f"https://localhost:{provisioning.port}",
        **TEST_CONFIG,
    }
    if keys.token is not None:
        config.update(
            key_storage="pkcs11",
            pkcs11_module=keys.token.module,
            pkcs11_token=keys.token.label,
            pkcs11_pin_file=str(keys.token.pin_file),
            # SoftHSM2 uses OpenSSL itself: it must not be finalised while OpenSSL exits.
            pkcs11_quirks="no-deinit no-operation-state",
        )
    with Gateway(journal, tmp_path, config, link.port, keys) as gateway:
        yield gateway


def factory_identity(directory: Path, factory_ca: CertificateAuthority, keys: Keys) -> dict[str, str]:
    """Install the factory certificate and key, and return their config fields."""
    directory.mkdir()
    issued = factory_ca.issue(f"factory-{DEVICE_ID}")
    (directory / "factory.crt").write_bytes(issued.chain_pem)
    keys.install(issued.key_pem, directory / "factory.key", "factory")
    return {
        "factory_cert": str(directory / "factory.crt"),
        "factory_key": str(directory / "factory.key"),
    }
