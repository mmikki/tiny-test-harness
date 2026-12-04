"""Fixtures for testing the sensor gateway (docs/reference-app.md).

Every test gets its own broker, so retained messages and sessions never leak
between tests. The gateway reaches the broker through a TCP proxy (`link`),
which lets tests inject network faults. The cloud application connects to the
broker directly, so faults on the link never affect what it sees. The update
server, which serves bundles, requires the gateway's device certificate.
"""

from __future__ import annotations

import json
import os
import ssl
import sys
from pathlib import Path
from typing import Any

import pytest
import trustme

from tiny_test_harness import Directory, DutProcess, HttpServer, Journal, Record, TcpProxy
from tiny_test_harness.mqtt import Mosquitto, MqttClient

from .helpers import DEVICE_ID

GATEWAY = Path(__file__).parents[2] / "examples" / "sensor_gateway" / "gateway.py"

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


@pytest.fixture(scope="session")
def other_ca():
    """A CA that the gateway does not trust."""
    return trustme.CA()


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
    raise ValueError(kind)


@pytest.fixture
def broker(journal, tmp_path, ca, broker_cert):
    workdir = tmp_path / "broker"
    workdir.mkdir()
    write_identity(broker_cert, workdir / "cert.pem", workdir / "key.pem")
    ca.cert_pem.write_to_path(workdir / "clients-ca.pem")
    with Mosquitto(
        journal, workdir, certfile=workdir / "cert.pem", keyfile=workdir / "key.pem",
        cafile=workdir / "clients-ca.pem",
    ) as broker:  # fmt: skip
        broker.start()
        yield broker


@pytest.fixture
def cloud_context(ca, other_ca):
    """TLS settings for the cloud application, which is part of the test
    setup. It accepts any broker certificate from either CA, because some
    tests give the broker a bad one on purpose."""
    context = ssl.create_default_context(ssl.Purpose.SERVER_AUTH)
    ca.configure_trust(context)
    other_ca.configure_trust(context)
    context.check_hostname = False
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
def link(journal, broker):
    """The network between the gateway and the broker."""
    with TcpProxy(journal, "127.0.0.1", broker.port, name="link") as proxy:
        yield proxy


class Gateway(DutProcess):
    """The gateway process. start() takes configuration overrides."""

    def __init__(self, journal: Journal, root: Path, config: dict[str, Any]):
        self.config_file = root / "gateway.json"
        self.config = config
        super().__init__(
            journal, [sys.executable, GATEWAY, "--config", self.config_file], name="gateway"
        )

    def start(self, **overrides: Any) -> Record:
        self.config.update(overrides)
        self.config_file.write_text(json.dumps(self.config, indent=2))
        return super().start()


@pytest.fixture
def update_server(journal, ca):
    """The HTTPS server for bundles. It accepts only clients that the CA signed."""
    context = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
    ca.issue_cert("localhost").configure_cert(context)
    ca.configure_trust(context)
    context.verify_mode = ssl.CERT_REQUIRED
    with HttpServer(journal, name="updates", ssl_context=context) as server:
        yield server


@pytest.fixture
def state(journal, tmp_path):
    """The gateway's state directory. Its top-level JSON files are watched."""
    path = tmp_path / "state"
    path.mkdir()
    with Directory(journal, path, name="state", pattern="*.json") as directory:
        yield directory


@pytest.fixture
def gateway(journal, tmp_path, ca, ca_file, spool, state, link):
    """The gateway with a device certificate, connecting through `link`."""
    identity = state.path / "identity"
    identity.mkdir()
    write_identity(
        ca.issue_cert(DEVICE_ID, common_name=DEVICE_ID),
        identity / "device.crt",
        identity / "device.key",
    )
    (identity / "mqtt.json").write_text(json.dumps({"host": "localhost", "port": link.port}))
    config = {
        "device_id": DEVICE_ID,
        "spool_dir": str(spool.path),
        "state_dir": str(state.path),
        "ca_file": str(ca_file),
        **TEST_CONFIG,
    }
    with Gateway(journal, tmp_path, config) as gateway:
        yield gateway
