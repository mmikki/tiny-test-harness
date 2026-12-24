"""Fixtures for the comparison suite: gateway tests written without the harness.

They use only pytest, paho-mqtt, subprocess and direct file checks, as a
competent engineer would without the harness. See docs/history/evaluation.md.
"""

from __future__ import annotations

import getpass
import json
import os
import queue
import socket
import ssl
import subprocess
import sys
import time
from pathlib import Path

import paho.mqtt.client as mqtt
import pytest
import trustme

GATEWAY = Path(__file__).parents[2] / "examples" / "sensor_gateway" / "gateway.py"
DEVICE_ID = "gw-001"
TELEMETRY = f"devices/{DEVICE_ID}/telemetry"
STATUS = f"devices/{DEVICE_ID}/status"
COMMANDS = f"devices/{DEVICE_ID}/commands"
RESPONSES = f"devices/{DEVICE_ID}/responses"


def reserve_port() -> socket.socket:
    """Keep a free port for a server until the socket is closed: nobody else
    gets it, and the server can still listen on it (SO_REUSEADDR)."""
    sock = socket.socket()
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.bind(("127.0.0.1", 0))
    return sock


def write_pem(cert: trustme.LeafCert, certfile: Path, keyfile: Path) -> None:
    certfile.write_bytes(b"".join(pem.bytes() for pem in cert.cert_chain_pems))
    cert.private_key_pem.write_to_path(keyfile)
    os.chmod(keyfile, 0o600)


class Broker:
    def __init__(self, workdir: Path, ca: trustme.CA):
        self.reserved = reserve_port()
        self.port = self.reserved.getsockname()[1]
        write_pem(ca.issue_cert("localhost"), workdir / "cert.pem", workdir / "key.pem")
        ca.cert_pem.write_to_path(workdir / "ca.pem")
        self.config = workdir / "mosquitto.conf"
        self.config.write_text(
            f"user {getpass.getuser()}\n"
            f"listener {self.port} 127.0.0.1\n"
            f"cafile {workdir}/ca.pem\ncertfile {workdir}/cert.pem\nkeyfile {workdir}/key.pem\n"
            "require_certificate true\nuse_identity_as_username true\n"
            f"persistence true\npersistence_location {workdir}/\n"
            f"log_dest file {workdir}/mosquitto.log\n"
        )
        self.process: subprocess.Popen | None = None

    def start(self) -> None:
        self.process = subprocess.Popen(["mosquitto-test", "-c", str(self.config)])
        deadline = time.monotonic() + 5
        while True:
            try:
                socket.create_connection(("127.0.0.1", self.port), timeout=0.1).close()
                return
            except OSError:
                if time.monotonic() > deadline:
                    raise
                time.sleep(0.02)

    def stop(self) -> None:
        if self.process and self.process.poll() is None:
            self.process.terminate()
            self.process.wait(timeout=5)


class Subscriber:
    """Collects every message in a queue. Keeps its session across reconnects."""

    def __init__(self, port: int, ca: trustme.CA):
        self.messages: queue.Queue[mqtt.MQTTMessage] = queue.Queue()
        self.client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id="cloud", protocol=mqtt.MQTTv5)
        context = ssl.create_default_context()
        ca.configure_trust(context)
        ca.issue_cert("cloud", common_name="cloud").configure_cert(context)
        self.client.tls_set_context(context)
        self.client.reconnect_delay_set(0.05, 0.5)
        subscribed = queue.Queue()
        self.client.on_connect = lambda c, u, f, rc, p: c.subscribe(
            "devices/#", options=mqtt.SubscribeOptions(qos=2, retainAsPublished=True)
        )
        self.client.on_subscribe = lambda *args: subscribed.put(True)
        self.client.on_message = lambda c, u, message: self.messages.put(message)
        from paho.mqtt.packettypes import PacketTypes
        from paho.mqtt.properties import Properties

        properties = Properties(PacketTypes.CONNECT)
        properties.SessionExpiryInterval = 3600
        self.client.connect(
            "localhost", port, properties=properties,
            clean_start=mqtt.MQTT_CLEAN_START_FIRST_ONLY,
        )  # fmt: skip
        self.client.loop_start()
        subscribed.get(timeout=5)

    def next(self, topic: str, timeout: float = 5) -> mqtt.MQTTMessage:
        """Return the next message on `topic`, skipping others."""
        deadline = time.monotonic() + timeout
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise AssertionError(f"no message on {topic} within {timeout} s")
            try:
                message = self.messages.get(timeout=remaining)
            except queue.Empty:
                continue
            if message.topic == topic:
                return message

    def close(self) -> None:
        self.client.disconnect()
        self.client.loop_stop()


class Gateway:
    def __init__(self, root: Path, port: int, ca: trustme.CA, spool: Path):
        identity = root / "state" / "identity"
        identity.mkdir(parents=True)
        write_pem(
            ca.issue_cert(DEVICE_ID, common_name=DEVICE_ID),
            identity / "device.crt",
            identity / "device.key",
        )
        (identity / "mqtt.json").write_text(json.dumps({"host": "localhost", "port": port}))
        ca.cert_pem.write_to_path(root / "ca.pem")
        self.config = root / "gateway.json"
        self.config.write_text(json.dumps({
            "device_id": DEVICE_ID, "spool_dir": str(spool), "state_dir": str(root / "state"),
            "ca_file": str(root / "ca.pem"), "batch_interval": 0.5, "backoff_base": 0.05,
            "backoff_max": 0.5, "keepalive": 5, "connect_timeout": 2, "http_timeout": 2,
        }))  # fmt: skip
        self.log = root / "gateway.log"
        self.process: subprocess.Popen | None = None

    def start(self) -> None:
        self.process = subprocess.Popen(
            [sys.executable, str(GATEWAY), "--config", str(self.config)],
            stderr=self.log.open("ab"),
        )

    def events(self, name: str) -> list[dict]:
        lines = self.log.read_text().splitlines()
        return [e for e in map(json.loads, lines) if e["event"] == name]

    def wait_for_event(self, name: str, count: int = 1, timeout: float = 5) -> None:
        deadline = time.monotonic() + timeout
        while len(self.events(name)) < count:
            assert time.monotonic() < deadline, f"no {name} in the gateway log"
            time.sleep(0.02)

    def stop(self) -> None:
        if self.process and self.process.poll() is None:
            self.process.terminate()
            self.process.wait(timeout=5)


@pytest.fixture(scope="session")
def comparison_ca():
    return trustme.CA()


@pytest.fixture
def broker(tmp_path, comparison_ca):
    workdir = tmp_path / "broker"
    workdir.mkdir()
    broker = Broker(workdir, comparison_ca)
    broker.start()
    yield broker
    broker.stop()
    broker.reserved.close()


@pytest.fixture
def subscriber(broker, comparison_ca):
    subscriber = Subscriber(broker.port, comparison_ca)
    yield subscriber
    subscriber.close()


@pytest.fixture
def spool_dir(tmp_path):
    path = tmp_path / "spool"
    path.mkdir()
    return path


@pytest.fixture
def gateway(tmp_path, broker, comparison_ca, spool_dir):
    gateway = Gateway(tmp_path, broker.port, comparison_ca, spool_dir)
    yield gateway
    gateway.stop()
