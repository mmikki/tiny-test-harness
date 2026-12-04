#!/usr/bin/env python3
"""Sensor gateway: a sample IoT application for evaluating the test harness.

Stage 1: telemetry. The gateway reads sensor readings from a spool directory
and publishes them in batches over MQTT with mutual TLS. See
docs/reference-app.md for the specification.

Known bugs can be switched on with the GATEWAY_BUGS environment variable, a
comma-separated list of names (section 7 of the specification).
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import random
import signal
import ssl
import sys
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import paho.mqtt.client as mqtt
from cryptography import x509

VERSION = "1.0.0"

STAGE_1_BUGS = {
    "no-hostname-check",
    "delete-before-ack",
    "random-batch-id",
    "no-jitter",
    "unbounded-spool",
    "status-not-retained",
}
BUGS = {name.strip() for name in os.environ.get("GATEWAY_BUGS", "").split(",") if name.strip()}

DEFAULTS = {
    "batch_max_readings": 10,
    "batch_interval": 5.0,
    "status_interval": 30.0,
    "backoff_base": 1.0,
    "backoff_max": 60.0,
    "max_spool_files": 1000,
    "keepalive": 30,
    "connect_timeout": 5.0,
}
REQUIRED = ("device_id", "spool_dir", "state_dir", "ca_file")
LOOP_STEP = 0.05


def log(event: str, level: str = "info", **fields: Any) -> None:
    """Write one event of the log contract to stderr."""
    now = datetime.now(timezone.utc).isoformat(timespec="milliseconds")
    line = {"time": now.replace("+00:00", "Z"), "level": level, "event": event, **fields}
    print(json.dumps(line), file=sys.stderr, flush=True)


def bug(name: str) -> bool:
    return name in BUGS


def write_atomic(path: Path, data: bytes, mode: int = 0o644) -> None:
    """Write a file so that a crash leaves either the old or the new content."""
    temporary = path.with_name(f".{path.name}.tmp")
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, mode)
    try:
        os.write(fd, data)
        os.fsync(fd)
    finally:
        os.close(fd)
    os.replace(temporary, path)


def _batch_id(readings: list[tuple[str, Any]]) -> str:
    """Derive a batch's ID from its file names, so a resent batch keeps it."""
    names = "\n".join(name for name, _ in readings)
    return hashlib.sha256(names.encode()).hexdigest()[:16]


class ConnectFailed(Exception):
    pass


class Spool:
    """The directory where the sensor process leaves one reading per file."""

    def __init__(self, path: Path):
        self.path = path
        self.rejected = path / "rejected"

    def names(self) -> list[str]:
        """Return the reading files in name order."""
        with os.scandir(self.path) as entries:
            return sorted(
                e.name
                for e in entries
                if e.name.endswith(".json")
                and not e.name.startswith(".")
                and e.is_file(follow_symlinks=False)
            )

    def load(self, name: str) -> dict[str, Any] | None:
        """Return a valid reading, or reject the file and return None."""
        try:
            content = (self.path / name).read_bytes()
        except FileNotFoundError:
            return None
        reason = _invalid_reason(content)
        if reason is None:
            return json.loads(content)
        self.rejected.mkdir(exist_ok=True)
        os.replace(self.path / name, self.rejected / name)
        log("reading_rejected", "warning", file=name, reason=reason)
        return None

    def delete(self, names: list[str]) -> None:
        for name in names:
            (self.path / name).unlink(missing_ok=True)


def _invalid_reason(content: bytes) -> str | None:
    try:
        reading = json.loads(content)
    except ValueError as error:
        return f"not JSON: {error}"
    if not isinstance(reading, dict):
        return "not a JSON object"
    if not isinstance(reading.get("sensor"), str) or not reading["sensor"]:
        return "sensor must be a non-empty string"
    try:
        datetime.fromisoformat(reading["time"])
    except (KeyError, TypeError, ValueError):
        return "time must be an ISO 8601 time"
    value = reading.get("value")
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        return "value must be a finite number"
    return None


class Gateway:
    def __init__(self, config: dict[str, Any]):
        self.config = {**DEFAULTS, **config}
        self.device_id: str = config["device_id"]
        self.spool = Spool(Path(config["spool_dir"]))
        self.state = Path(config["state_dir"])
        self.identity = self.state / "identity"
        self.pending_file = self.state / "pending_batch.json"
        self.topics = {
            "telemetry": f"devices/{self.device_id}/telemetry",
            "status": f"devices/{self.device_id}/status",
        }
        self.stopping = False
        self.dropped = self._load_dropped()
        self.first_seen: dict[str, float] = {}  # file name -> when it was first seen
        self.acked: set[int] = set()
        self.disconnected = False

    def run(self) -> int:
        log("started", device_id=self.device_id, version=VERSION, bugs=sorted(BUGS))
        self.state.mkdir(parents=True, exist_ok=True)
        attempt = 0
        while not self.stopping:
            try:
                client = self.connect()
            except ConnectFailed as error:
                cap = min(self.config["backoff_max"], self.config["backoff_base"] * 2**attempt)
                delay = cap if bug("no-jitter") else random.uniform(0, cap)
                log("mqtt_connect_failed", "warning", reason=str(error), attempt=attempt,
                    delay=round(delay, 3))  # fmt: skip
                attempt += 1
                self.offline(delay)
                continue
            attempt = 0
            reason = self.serve(client)
            if not self.stopping:
                # Wait a little before reconnecting, so that a broker that
                # accepts and then drops every connection is not flooded.
                delay = random.uniform(0, self.config["backoff_base"])
                log("mqtt_disconnected", "warning", reason=reason, delay=round(delay, 3))
                self.offline(delay)
        log("stopping")
        return 0

    # Connecting

    def connect(self) -> mqtt.Client:
        """Connect to the broker, and return once it has accepted the connection."""
        self.trim_spool()
        try:
            broker = json.loads((self.identity / "mqtt.json").read_text())
            context = ssl.create_default_context(cafile=self.config["ca_file"])
            context.check_hostname = not bug("no-hostname-check")
            context.load_cert_chain(self.identity / "device.crt", self.identity / "device.key")
        except (OSError, ValueError, ssl.SSLError) as error:
            raise ConnectFailed(f"no usable identity: {error}") from error

        client = mqtt.Client(
            mqtt.CallbackAPIVersion.VERSION2, client_id=self.device_id, protocol=mqtt.MQTTv5
        )
        client.tls_set_context(context)
        client.connect_timeout = self.config["connect_timeout"]
        client.will_set(self.topics["status"], json.dumps({"state": "offline"}), qos=1, retain=True)
        result: dict[str, Any] = {}
        client.on_connect = lambda c, u, flags, code, p: result.update(code=code)
        client.on_publish = lambda c, u, mid, code, p: self.acked.add(mid)
        client.on_disconnect = lambda c, u, flags, code, p: self._lost(str(code))
        try:
            client.connect(broker["host"], broker["port"], keepalive=self.config["keepalive"])
        except ssl.SSLCertVerificationError as error:
            raise ConnectFailed(f"certificate verification failed: {error.verify_message}") from error
        except (OSError, ssl.SSLError) as error:
            raise ConnectFailed(f"{type(error).__name__}: {error}") from error

        deadline = time.monotonic() + self.config["connect_timeout"]
        self.disconnected = False
        while "code" not in result:
            if client.loop(LOOP_STEP) != mqtt.MQTT_ERR_SUCCESS or self.disconnected:
                raise ConnectFailed("connection closed before CONNACK")
            if time.monotonic() > deadline:
                client.disconnect()
                raise ConnectFailed("no CONNACK")
        if result["code"].is_failure:
            raise ConnectFailed(f"broker refused the connection: {result['code']}")
        log("mqtt_connected", host=broker["host"], port=broker["port"])
        return client

    def _lost(self, reason: str) -> None:
        self.disconnected = True
        self.lost_reason = reason

    # Connected

    def serve(self, client: mqtt.Client) -> str:
        """Publish readings and status until the connection is lost or the
        gateway stops. Return why the connection ended."""
        self.acked.clear()
        self.lost_reason = "unknown"
        self.publish_status(client, "online")
        next_status = time.monotonic() + self.config["status_interval"]
        in_flight: tuple[int, str, list[str]] | None = None  # mid, batch ID, files

        while not self.stopping:
            if client.loop(LOOP_STEP) != mqtt.MQTT_ERR_SUCCESS or self.disconnected:
                return self.lost_reason
            if in_flight and in_flight[0] in self.acked:
                mid, batch_id, names = in_flight
                self.spool.delete(names)
                self.pending_file.unlink(missing_ok=True)
                log("batch_published", batch_id=batch_id, readings=len(names))
                in_flight = None
            if in_flight is None:
                in_flight = self.publish_batch(client)
            if time.monotonic() >= next_status:
                self.publish_status(client, "online")
                next_status = time.monotonic() + self.config["status_interval"]

        # Stopping: say so, as the will would, then disconnect cleanly.
        info = self.publish_status(client, "offline")
        deadline = time.monotonic() + 2
        while info.mid not in self.acked and time.monotonic() < deadline:
            if client.loop(LOOP_STEP) != mqtt.MQTT_ERR_SUCCESS:
                break
        client.disconnect()
        return "stopping"

    def publish_batch(self, client: mqtt.Client) -> tuple[int, str, list[str]] | None:
        """Publish the next batch if it is due. Return what is in flight.

        A batch that was sent but not acknowledged is sent again first, with
        the same files and ID, so the cloud can recognise the duplicate.
        """
        batch = self.unacknowledged_batch() or self.next_batch()
        if batch is None:
            return None
        batch_id, readings = batch
        files = [name for name, _ in readings]
        if bug("random-batch-id"):
            batch_id = uuid.uuid4().hex[:16]
        # Remember the batch before sending it, in case the gateway restarts.
        write_atomic(self.pending_file, json.dumps({"batch_id": batch_id, "files": files}).encode())
        payload = {"batch_id": batch_id, "readings": [reading for _, reading in readings]}
        info = client.publish(self.topics["telemetry"], json.dumps(payload), qos=1)
        log("batch_sent", batch_id=batch_id, readings=len(files), files=files)
        if bug("delete-before-ack"):
            self.spool.delete(files)
        return info.mid, batch_id, files

    def unacknowledged_batch(self) -> tuple[str, list[tuple[str, dict[str, Any]]]] | None:
        try:
            pending = json.loads(self.pending_file.read_text())
        except FileNotFoundError:
            return None
        readings = []
        for name in pending["files"]:
            reading = self.spool.load(name)
            if reading is not None:
                readings.append((name, reading))
        if not readings:
            self.pending_file.unlink(missing_ok=True)
            return None
        # If some files are gone, the content changed, so the ID must too.
        if len(readings) < len(pending["files"]):
            return _batch_id(readings), readings
        return pending["batch_id"], readings

    def next_batch(self) -> tuple[str, list[tuple[str, dict[str, Any]]]] | None:
        """Return the next batch of new readings, if it is due."""
        now = time.monotonic()
        names = self.spool.names()
        self.first_seen = {name: self.first_seen.get(name, now) for name in names}
        readings: list[tuple[str, dict[str, Any]]] = []
        for name in names:
            reading = self.spool.load(name)
            if reading is not None:
                readings.append((name, reading))
            if len(readings) == self.config["batch_max_readings"]:
                break
        if not readings:
            return None
        oldest = self.first_seen[readings[0][0]]
        full = len(readings) == self.config["batch_max_readings"]
        if not full and now - oldest < self.config["batch_interval"]:
            return None
        return _batch_id(readings), readings

    def publish_status(self, client: mqtt.Client, state: str) -> mqtt.MQTTMessageInfo:
        status: dict[str, Any] = {"state": state}
        if state == "online":
            status.update(
                version=VERSION,
                dropped=self.dropped,
                certificate_expires=self._certificate_expires(),
            )
        retain = not bug("status-not-retained")
        return client.publish(self.topics["status"], json.dumps(status), qos=1, retain=retain)

    # Offline

    def offline(self, delay: float) -> None:
        """Wait before the next connection attempt, keeping the spool bounded."""
        deadline = time.monotonic() + delay
        while not self.stopping:
            self.trim_spool()
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return
            time.sleep(min(LOOP_STEP, remaining))

    def trim_spool(self) -> None:
        """Delete the oldest readings beyond max_spool_files, and count them."""
        if bug("unbounded-spool"):
            return
        names = self.spool.names()
        excess = len(names) - self.config["max_spool_files"]
        if excess <= 0:
            return
        oldest = names[:excess]
        self.spool.delete(oldest)
        self.dropped += excess
        write_atomic(self.state / "dropped.json", json.dumps({"dropped": self.dropped}).encode())
        log("readings_dropped", "warning", count=excess, total=self.dropped, files=oldest)

    # State

    def _load_dropped(self) -> int:
        try:
            return json.loads((self.state / "dropped.json").read_text())["dropped"]
        except FileNotFoundError:
            return 0

    def _certificate_expires(self) -> str | None:
        try:
            pem = (self.identity / "device.crt").read_bytes()
        except FileNotFoundError:
            return None
        expires = x509.load_pem_x509_certificate(pem).not_valid_after_utc
        return expires.isoformat().replace("+00:00", "Z")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--config", required=True, type=Path)
    args = parser.parse_args()

    unknown = BUGS - STAGE_1_BUGS
    if unknown:
        log("config_invalid", "error", reason=f"unknown bugs: {sorted(unknown)}")
        return 2
    try:
        config = json.loads(args.config.read_text())
        missing = [key for key in REQUIRED if key not in config]
        if missing:
            raise ValueError(f"missing fields: {missing}")
    except (OSError, ValueError) as error:
        log("config_invalid", "error", reason=str(error))
        return 2

    gateway = Gateway(config)

    def stop(signum: int, frame: object) -> None:
        gateway.stopping = True

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    return gateway.run()


if __name__ == "__main__":
    sys.exit(main())
