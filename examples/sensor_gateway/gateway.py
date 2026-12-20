#!/usr/bin/env python3
"""Sensor gateway: a sample IoT application for evaluating the test harness.

Stage 1: telemetry. The gateway reads sensor readings from a spool directory
and publishes them in batches over MQTT with mutual TLS.

Stage 2: commands and downloads. The gateway runs commands from the cloud,
and downloads and installs bundles over HTTPS with mutual TLS.

Stage 3: provisioning and renewal. The gateway enrolls with a factory
certificate to get its device certificate, renews it before it expires, and
goes back to the previous one if the broker rejects the new one.

See docs/reference-app.md for the specification.

Known bugs can be switched on with the GATEWAY_BUGS environment variable, a
comma-separated list of names (section 7 of the specification).
"""

from __future__ import annotations

import os
import sys


def _openssl_config() -> str | None:
    """Choose the OpenSSL configuration, and return its path.

    OpenSSL reads its configuration once, when it starts, so this runs before
    anything loads OpenSSL. The TLS policy is in tls.cnf; with the legacy-tls
    bug, the gateway uses OpenSSL's defaults instead. With keys in a PKCS#11
    token, the gateway writes a configuration that also loads pkcs11-provider,
    into its state directory.
    """
    import glob
    import json

    here = os.path.dirname(os.path.abspath(__file__))
    policy = "legacy-tls" not in os.environ.get("GATEWAY_BUGS", "").split(",")
    try:
        with open(sys.argv[sys.argv.index("--config") + 1]) as file:
            config = json.load(file)
    except (ValueError, IndexError, OSError):
        config = {}  # main() reports the problem
    if config.get("key_storage") != "pkcs11":
        return os.path.join(here, "tls.cnf") if policy else None
    if "state_dir" not in config:
        return None
    candidates = glob.glob("/usr/lib/*/ossl-modules/pkcs11.so") + glob.glob("/usr/lib*/ossl-modules/pkcs11.so")
    provider = config.get("pkcs11_provider") or (candidates[0] if candidates else "pkcs11.so")
    lines = [
        "openssl_conf = gateway_init",
        "[gateway_init]",
        "providers = gateway_providers",
        "alg_section = gateway_algorithms",
        *(["ssl_conf = gateway_ssl"] if policy else []),
        "[gateway_algorithms]",
        "# Only operations with token keys go to the token.",
        "default_properties = ?provider=default",
        "[gateway_providers]",
        "default = gateway_default",
        "pkcs11 = gateway_pkcs11",
        "[gateway_default]",
        "activate = 1",
        "[gateway_pkcs11]",
        f"module = {provider}",
        f"pkcs11-module-path = {config.get('pkcs11_module', '')}",
        f"pkcs11-module-token-pin = file:{config.get('pkcs11_pin_file', '')}",
        "pkcs11-module-encode-provider-uri-to-pem = true",
        *([f"pkcs11-module-quirks = {config['pkcs11_quirks']}"] if config.get("pkcs11_quirks") else []),
        "activate = 1",
    ]
    text = "\n".join(lines) + "\n"
    if policy:
        with open(os.path.join(here, "tls.cnf")) as file:
            policy_text = file.read()
        text += policy_text[policy_text.index("[gateway_ssl]") :]
    os.makedirs(config["state_dir"], exist_ok=True)
    path = os.path.join(config["state_dir"], "openssl.cnf")
    with open(path, "w") as file:
        file.write(text)
    return path


if (_conf := _openssl_config()) is not None:
    os.environ["OPENSSL_CONF"] = _conf

import argparse
import base64
import email.utils
import hashlib
import http.client
import json
import math
import queue
import random
import re
import signal
import ssl
import subprocess
import tempfile
import threading
import time
import uuid
import warnings
from collections import OrderedDict
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import paho.mqtt.client as mqtt
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID
from paho.mqtt.packettypes import PacketTypes
from paho.mqtt.reasoncodes import ReasonCode

VERSION = "1.0.0"

STAGE_1_BUGS = {
    "no-hostname-check",
    "delete-before-ack",
    "random-batch-id",
    "no-jitter",
    "unbounded-spool",
    "status-not-retained",
}
STAGE_2_BUGS = {
    "repeat-commands",
    "skip-hash-check",
    "non-atomic-install",
    "ignore-retry-after",
    "restart-download",
}
STAGE_3_BUGS = {
    "world-readable-key",
    "late-renewal",
    "no-rollback",
    "legacy-tls",
    "ignore-suback",
    "lose-connack-reason",
    "key-generated-outside",
    "no-connack-timeout",
    "no-puback-timeout",
    "no-http-timeout",
    "no-stop-timeout",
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
    "subscribe_attempts": 6,
    "http_timeout": 10.0,
    "renew_fraction": 0.33,
}
REQUIRED = ("device_id", "spool_dir", "state_dir", "ca_file")
# Needed when the keys are in a PKCS#11 token (key_storage "pkcs11").
PKCS11 = ("pkcs11_module", "pkcs11_token", "pkcs11_pin_file")
# Needed only if the gateway has no device certificate, or to renew it.
PROVISIONING = ("factory_cert", "factory_key", "provisioning_url")
# Settings that config.json, and so a config bundle, may change.
SETTINGS = {
    "batch_max_readings": int,
    "batch_interval": float,
    "status_interval": float,
    "max_spool_files": int,
}
LOOP_STEP = 0.05
DOWNLOAD_ATTEMPTS = 5
COMMAND_HISTORY = 100
CHUNK = 64 * 1024

_log_lock = threading.Lock()


def log(event: str, level: str = "info", **fields: Any) -> None:
    """Write one event of the log contract to stderr, as one line."""
    now = datetime.now(UTC).isoformat(timespec="milliseconds")
    line = {"time": now.replace("+00:00", "Z"), "level": level, "event": event, **fields}
    with _log_lock:  # the installer thread logs too
        sys.stderr.write(json.dumps(line) + "\n")
        sys.stderr.flush()


def bug(name: str) -> bool:
    return name in BUGS


def client_tls_context(ca_file: str) -> ssl.SSLContext:
    """TLS settings for every connection the gateway makes. The rest of the
    TLS policy is in tls.cnf."""
    context = ssl.create_default_context(cafile=ca_file)
    context.check_hostname = not bug("no-hostname-check")
    context.minimum_version = ssl.TLSVersion.TLSv1_3
    if bug("legacy-tls"):
        # Ignores the policy: allows TLS 1.0 to 1.2, cipher suites without
        # forward secrecy, and SHA-1 signatures. Every connection still works,
        # because the servers choose TLS 1.3.
        with warnings.catch_warnings():  # Python warns that TLS 1.0 is deprecated
            warnings.simplefilter("ignore", DeprecationWarning)
            context.minimum_version = ssl.TLSVersion.TLSv1
        context.set_ciphers("DEFAULT:@SECLEVEL=0")
    return context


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


def parse_settings(settings: Any) -> dict[str, Any]:
    """Check the content of config.json, and return the settings."""
    if not isinstance(settings, dict):
        raise ValueError("not a JSON object")
    for key, value in settings.items():
        if key not in SETTINGS:
            raise ValueError(f"unknown setting {key!r}")
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ValueError(f"{key} must be a number")
        if SETTINGS[key] is int and not isinstance(value, int):
            raise ValueError(f"{key} must be a whole number")
        if not math.isfinite(value) or value <= 0:
            raise ValueError(f"{key} must be positive")
    return settings


class ConnectFailed(Exception):
    pass


class InstallFailed(Exception):
    """The bundle cannot be installed. The reason goes in the reply."""


class DownloadInterrupted(Exception):
    """A download attempt failed, and can be tried again after `delay`."""

    def __init__(self, reason: str, delay: float | None = None):
        super().__init__(reason)
        self.delay = delay  # None means: use backoff


class ProvisioningFailed(Exception):
    """Enrollment or renewal failed, and can be tried again with backoff."""


class ProvisioningRejected(ProvisioningFailed):
    """The provisioning service refused the request with a 4xx status."""

    def __init__(self, status: int, reason: str):
        super().__init__(f"{status} {reason}")
        self.status = status


class Identity:
    """The device's key, certificate chain and broker address."""

    FILES = ("device.key", "device.crt", "mqtt.json")

    def __init__(self, path: Path):
        self.path = path
        self.previous = path / "previous"
        self.not_before = self.not_after = None

    def exists(self) -> bool:
        return all((self.path / name).exists() for name in self.FILES)

    def load(self) -> None:
        """Read the certificate's validity, for deciding when to renew."""
        cert = x509.load_pem_x509_certificate((self.path / "device.crt").read_bytes())
        self.not_before = cert.not_valid_before_utc.timestamp()
        self.not_after = cert.not_valid_after_utc.timestamp()

    def store(self, key: NewKey, chain: bytes, broker: dict | None) -> None:
        self.path.mkdir(parents=True, exist_ok=True)
        mode = 0o644 if bug("world-readable-key") else 0o600
        write_atomic(self.path / "device.key", key.pem, mode)
        write_atomic(self.path / "device.crt", chain)
        if broker is not None:
            write_atomic(self.path / "mqtt.json", json.dumps(broker).encode())
        self.load()

    def back_up(self) -> None:
        self.previous.mkdir(exist_ok=True)
        for name in self.FILES:
            write_atomic(self.previous / name, (self.path / name).read_bytes(), 0o600)

    def restore(self) -> None:
        for name in self.FILES:
            write_atomic(self.path / name, (self.previous / name).read_bytes(), 0o600)
        self.load()


# Keys (specification, "Key storage")


@dataclass
class NewKey:
    """A new private key and its certificate request.

    `pem` is what device.key holds: the key itself, or for a key in a token,
    a PEM file with the key's PKCS#11 URI, which OpenSSL loads like a key.
    """

    pem: bytes
    public_der: bytes  # SubjectPublicKeyInfo
    csr: bytes


class FileKeys:
    """Keys as PEM files (key_storage "file")."""

    def new(self, device_id: str) -> NewKey:
        key = ec.generate_private_key(ec.SECP256R1())
        csr = (
            x509.CertificateSigningRequestBuilder()
            .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, device_id)]))
            .sign(key, hashes.SHA256())
        )
        pem = key.private_bytes(
            serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )  # fmt: skip
        return NewKey(pem, _spki(key.public_key()), csr.public_bytes(serialization.Encoding.PEM))

    def discard(self, key_pem: bytes) -> None:
        """Nothing to do: the file is replaced."""


class TokenKeys:
    """Keys in a PKCS#11 token (key_storage "pkcs11").

    OpenSSL's pkcs11-provider generates each key in the token and signs with
    it there; only the key's URI is ever on disk. OpenSC's pkcs11-tool deletes
    keys that are no longer needed.
    """

    def __init__(self, config: dict[str, Any]):
        self.module = config["pkcs11_module"]
        self.token = config["pkcs11_token"]
        self.pin_file = config["pkcs11_pin_file"]

    def new(self, device_id: str) -> NewKey:
        label = f"{device_id}-{uuid.uuid4().hex[:8]}"
        uri = f"pkcs11:token={self.token};object={label};type=private"
        with tempfile.TemporaryDirectory() as tmp:
            keyfile = Path(tmp) / "key.pem"
            if bug("key-generated-outside"):
                self._import_software_key(label, Path(tmp))
                keyfile.write_bytes(uri_pem(uri))
            else:
                _openssl("genpkey", "-propquery", "?provider=pkcs11", "-algorithm", "EC",
                         "-pkeyopt", "ec_paramgen_curve:P-256", "-pkeyopt", f"pkcs11_uri:{uri}",
                         "-out", str(keyfile))  # fmt: skip
            csr = _openssl("req", "-new", "-key", str(keyfile), "-subj", f"/CN={device_id}")
            public_der = _openssl("pkey", "-in", str(keyfile), "-pubout", "-outform", "DER")
            return NewKey(keyfile.read_bytes(), public_der, csr)

    def discard(self, key_pem: bytes) -> None:
        """Delete a key that is no longer needed from the token."""
        uri = uri_from_pem(key_pem)
        label = uri_attribute(uri, "object") if uri else None
        if label is None:
            return
        for kind in ("privkey", "pubkey"):
            self._tool("--delete-object", "--type", kind, "--label", label)

    def _import_software_key(self, label: str, tmp: Path) -> None:
        """The key-generated-outside bug: make the key in memory, then put it
        into the token. It works, but the key existed outside the token."""
        key = ec.generate_private_key(ec.SECP256R1())
        (tmp / "key.der").write_bytes(key.private_bytes(
            serialization.Encoding.DER, serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption()))  # fmt: skip
        (tmp / "pub.der").write_bytes(_spki(key.public_key()))
        key_id = hashlib.sha1(_spki(key.public_key())).hexdigest()
        self._tool("--write-object", str(tmp / "key.der"), "--type", "privkey", "--label", label,
                   "--id", key_id, "--usage-sign", "--sensitive")  # fmt: skip
        self._tool("--write-object", str(tmp / "pub.der"), "--type", "pubkey", "--label", label,
                   "--id", key_id)  # fmt: skip

    def _tool(self, *arguments: str) -> None:
        # pkcs11-tool loads the token library itself, so it must not load
        # pkcs11-provider too. The PIN goes through the environment, not the
        # command line, where other processes could see it.
        env = {k: v for k, v in os.environ.items() if k != "OPENSSL_CONF"}
        env["GATEWAY_TOKEN_PIN"] = Path(self.pin_file).read_text().strip()
        subprocess.run(
            ["pkcs11-tool", "--module", self.module, "--token-label", self.token, "--login",
             "--pin", "env:GATEWAY_TOKEN_PIN", *arguments],
            env=env, check=True, capture_output=True, timeout=30,
        )  # fmt: skip


def _openssl(*arguments: str) -> bytes:
    """Run the openssl command with the gateway's configuration, and return its output."""
    return subprocess.run(["openssl", *arguments], check=True, capture_output=True, timeout=30).stdout


def _spki(public_key: Any) -> bytes:
    return public_key.public_bytes(serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo)


URI_BEGIN, URI_END = "-----BEGIN PKCS#11 PROVIDER URI-----", "-----END PKCS#11 PROVIDER URI-----"


def uri_pem(uri: str) -> bytes:
    """pkcs11-provider's PEM file for a token key: SEQUENCE { VisibleString
    description, UTF8String uri }."""

    def der(tag: int, body: bytes) -> bytes:
        n = len(body)
        size = (n.bit_length() + 7) // 8
        return bytes([tag]) + (bytes([n]) if n < 128 else bytes([0x80 | size]) + n.to_bytes(size, "big")) + body

    blob = der(0x30, der(0x1A, b"PKCS#11 Provider URI v1.0") + der(0x0C, uri.encode()))
    return f"{URI_BEGIN}\n{base64.encodebytes(blob).decode()}{URI_END}\n".encode()


def uri_from_pem(pem: bytes) -> str | None:
    text = pem.decode("ascii", "replace")
    if URI_BEGIN not in text or URI_END not in text:
        return None
    blob = base64.b64decode(text.split(URI_BEGIN)[1].split(URI_END)[0])
    marker = blob.rfind(b"pkcs11:")
    return blob[marker:].decode() if marker >= 0 else None


def uri_attribute(uri: str, name: str) -> str | None:
    for part in uri.removeprefix("pkcs11:").split("?")[0].split(";"):
        key, _, value = part.partition("=")
        if key == name:
            return value
    return None


class CommandResults:
    """Results of the last COMMAND_HISTORY commands, kept in commands.json."""

    def __init__(self, path: Path):
        self.path = path
        self._lock = threading.Lock()
        self._results: OrderedDict[str, dict[str, Any]] = OrderedDict()
        try:
            stored = json.loads(path.read_text())
        except FileNotFoundError:
            stored = []
        for result in stored:
            if result["status"] == "accepted":
                # The gateway stopped before finishing it.
                result = {**result, "status": "failed", "detail": "interrupted by a restart"}
            self._results[result["request_id"]] = result
        if stored:
            self._save()

    def get(self, request_id: str) -> dict[str, Any] | None:
        with self._lock:
            return self._results.get(request_id)

    def put(self, result: dict[str, Any]) -> None:
        with self._lock:
            self._results.pop(result["request_id"], None)
            self._results[result["request_id"]] = result
            while len(self._results) > COMMAND_HISTORY:
                self._results.popitem(last=False)
            self._save()

    def _save(self) -> None:
        write_atomic(self.path, json.dumps(list(self._results.values())).encode())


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
                if e.name.endswith(".json") and not e.name.startswith(".") and e.is_file(follow_symlinks=False)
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
        self.started = time.monotonic()
        self.device_id: str = config["device_id"]
        self.spool = Spool(Path(config["spool_dir"]))
        self.state = Path(config["state_dir"])
        self.settings_file = self.state / "config.json"
        self.settings_lock = threading.Lock()
        self.base_config = {**DEFAULTS, **config}
        self.config = {**self.base_config, **self._load_settings()}
        self.identity = Identity(self.state / "identity")
        storage = self.config.get("key_storage", "file")
        if storage == "pkcs11":
            missing_pkcs11 = [key for key in PKCS11 if key not in config]
            if missing_pkcs11:
                raise ValueError(f"key_storage pkcs11 needs: {missing_pkcs11}")
            self.keys: FileKeys | TokenKeys = TokenKeys(config)
        elif storage == "file":
            self.keys = FileKeys()
        else:
            raise ValueError(f"key_storage must be file or pkcs11, not {storage!r}")
        missing = [key for key in PROVISIONING if key not in config]
        if missing and not self.identity.exists():
            raise ValueError(f"no device certificate, and missing fields to enroll: {missing}")
        self.can_renew = not missing
        self.renew_attempt = 0
        self.next_renewal = 0.0  # monotonic time of the next renewal attempt
        self.just_renewed = False
        self.pending_file = self.state / "pending_batch.json"
        self.topics = {
            "telemetry": f"devices/{self.device_id}/telemetry",
            "status": f"devices/{self.device_id}/status",
            "commands": f"devices/{self.device_id}/commands",
            "responses": f"devices/{self.device_id}/responses",
        }
        self.state.mkdir(parents=True, exist_ok=True)
        self.results = CommandResults(self.state / "commands.json")
        self.commands: queue.Queue[bytes] = queue.Queue()  # received, not yet handled
        self.replies: queue.Queue[dict[str, Any]] = queue.Queue()  # not yet published
        self.installs: queue.Queue[tuple[str, dict[str, Any]]] = queue.Queue()
        self.installer = threading.Thread(target=self._install_loop, daemon=True)
        self.stopping = False
        self.commands_state = "pending"  # of the command subscription
        self.dropped = self._load_dropped()
        self.first_seen: dict[str, float] = {}  # file name -> when it was first seen
        self.acked: set[int] = set()
        self.disconnected = False

    def run(self) -> int:
        log("started", device_id=self.device_id, version=VERSION, bugs=sorted(BUGS))
        self.installer.start()
        attempt = 0
        while not self.stopping:
            if not self.identity.exists():
                self.enroll()
                continue
            try:
                client = self.connect()
            except ConnectFailed as error:
                if self.just_renewed and not isinstance(error.__cause__, ConnectionRefusedError):
                    self.roll_back(str(error))
                    continue
                cap = min(self.config["backoff_max"], self.config["backoff_base"] * 2**attempt)
                delay = cap if bug("no-jitter") else random.uniform(0, cap)
                log("mqtt_connect_failed", "warning", reason=str(error), attempt=attempt,
                    delay=round(delay, 3))  # fmt: skip
                attempt += 1
                self.offline(delay)
                continue
            attempt = 0
            self.just_renewed = False
            reason = self.serve(client)
            if reason == "renewed":
                continue  # connect again at once, with the new certificate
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
        identity = self.identity.path
        try:
            broker = json.loads((identity / "mqtt.json").read_text())
            context = client_tls_context(self.config["ca_file"])
            context.load_cert_chain(identity / "device.crt", identity / "device.key")
            self.identity.load()
        except (OSError, ValueError, ssl.SSLError) as error:
            raise ConnectFailed(f"no usable identity: {error}") from error

        client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id=self.device_id, protocol=mqtt.MQTTv5)
        client.tls_set_context(context)
        client.connect_timeout = self.config["connect_timeout"]
        client.will_set(self.topics["status"], json.dumps({"state": "offline"}), qos=1, retain=True)
        result: dict[str, Any] = {}
        client.on_connect = lambda c, u, flags, code, p: result.update(code=code)
        client.on_publish = lambda c, u, mid, code, p: self.acked.add(mid)
        client.on_disconnect = lambda c, u, flags, code, p: self._lost(str(code))
        client.on_message = lambda c, u, message: self.commands.put(message.payload)
        self.subacks: dict[int, list[ReasonCode]] = {}
        client.on_subscribe = lambda c, u, mid, codes, p: self.subacks.update({mid: codes})
        try:
            client.connect(broker["host"], broker["port"], keepalive=self.config["keepalive"])
        except ssl.SSLCertVerificationError as error:
            raise ConnectFailed(f"certificate verification failed: {error.verify_message}") from error
        except (OSError, ssl.SSLError) as error:
            raise ConnectFailed(f"{type(error).__name__}: {error}") from error

        deadline = time.monotonic() + self.config["connect_timeout"]
        self.disconnected = False
        while "code" not in result:
            status = client.loop(LOOP_STEP)
            # A refusing CONNACK also closes the connection, in the same
            # loop() call. Its reason matters more than the closed connection.
            if "code" in result and not bug("lose-connack-reason"):
                break
            if status != mqtt.MQTT_ERR_SUCCESS or self.disconnected:
                raise ConnectFailed("connection closed before CONNACK")
            if time.monotonic() > deadline and not bug("no-connack-timeout"):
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
        self.online_published = False
        self.start_subscription(client)
        # The first status says whether commands are available, so it waits
        # for the first SUBACK, at most connect_timeout.
        while self.commands_state == "pending" and not self.stopping:
            if client.loop(LOOP_STEP) != mqtt.MQTT_ERR_SUCCESS or self.disconnected:
                return self.lost_reason
            if reason := self.check_subscription(client):
                return reason
        self.publish_status(client, "online")
        self.online_published = True
        next_status = time.monotonic() + self.config["status_interval"]
        in_flight: tuple[int, str, list[str]] | None = None  # mid, batch ID, files
        ack_deadline = 0.0

        while not self.stopping:
            if client.loop(LOOP_STEP) != mqtt.MQTT_ERR_SUCCESS or self.disconnected:
                return self.lost_reason
            if in_flight and in_flight[0] not in self.acked and time.monotonic() > ack_deadline:
                if not bug("no-puback-timeout"):
                    # The connection is alive, but the batch is stuck: only a
                    # new connection sends it again. Disconnect as after failed
                    # subscriptions, so that the cloud sees the gateway offline.
                    client.disconnect(reasoncode=ReasonCode(PacketTypes.DISCONNECT, identifier=4))
                    return f"no PUBACK within {self.config['connect_timeout']:g} s"
            if reason := self.check_subscription(client):
                return reason
            self.handle_commands()
            self.publish_replies(client)
            if self.renewal_due() and self.renew():
                client.disconnect()
                return "renewed"
            if in_flight and in_flight[0] in self.acked:
                mid, batch_id, names = in_flight
                self.spool.delete(names)
                self.pending_file.unlink(missing_ok=True)
                log("batch_published", batch_id=batch_id, readings=len(names))
                in_flight = None
            if in_flight is None:
                in_flight = self.publish_batch(client)
                ack_deadline = time.monotonic() + self.config["connect_timeout"]
            if time.monotonic() >= next_status:
                self.publish_status(client, "online")
                next_status = time.monotonic() + self.config["status_interval"]

        # Stopping: say so, as the will would, then disconnect cleanly.
        info = self.publish_status(client, "offline")
        deadline = time.monotonic() + self.config["connect_timeout"]
        while info.mid not in self.acked and (time.monotonic() < deadline or bug("no-stop-timeout")):
            if client.loop(LOOP_STEP) != mqtt.MQTT_ERR_SUCCESS:
                break
        client.disconnect()
        return "stopping"

    # The command subscription (specification, stage 2)

    def start_subscription(self, client: mqtt.Client) -> None:
        self.commands_state = "pending"
        self.sub_attempt = 0
        self.send_subscribe(client)

    def send_subscribe(self, client: mqtt.Client) -> None:
        _, mid = client.subscribe(self.topics["commands"], qos=1)
        self.sub_mid: int | None = mid
        self.sub_deadline = time.monotonic() + self.config["connect_timeout"]
        self.sub_retry_at: float | None = None
        if bug("ignore-suback"):
            self.sub_mid = None  # assume the broker granted it
            self.commands_state = "available"

    def check_subscription(self, client: mqtt.Client) -> str | None:
        """Follow the command subscription: its SUBACK, retries after a
        failure, and reconnecting after too many. Return a reason to end the
        connection, or None."""
        now = time.monotonic()
        if self.sub_retry_at is not None:
            if now >= self.sub_retry_at:
                self.sub_attempt += 1
                self.send_subscribe(client)
            return None
        if self.sub_mid is None:  # granted
            return None
        codes = self.subacks.pop(self.sub_mid, None)
        if codes is None and now < self.sub_deadline:
            return None  # still waiting for the SUBACK
        self.sub_mid = None
        if codes and not codes[0].is_failure:
            log("subscribed", topic=self.topics["commands"], qos=codes[0].value, attempt=self.sub_attempt)
            self.set_commands(client, "available")
            return None
        reason = str(codes[0]) if codes else f"no SUBACK within {self.config['connect_timeout']:g} s"
        attempt = self.sub_attempt
        if attempt + 1 >= self.config["subscribe_attempts"]:
            log("subscription_failed", "error", reason=reason, attempt=attempt, action="reconnect")
            # Reason code 0x04 asks the broker to publish the will, so the
            # cloud sees the gateway offline while it reconnects.
            client.disconnect(reasoncode=ReasonCode(PacketTypes.DISCONNECT, identifier=4))
            return f"command subscription failed {attempt + 1} times: {reason}"
        cap = min(self.config["backoff_max"], self.config["backoff_base"] * 2**attempt)
        delay = cap if bug("no-jitter") else random.uniform(0, cap)
        log("subscription_failed", "warning", reason=reason, attempt=attempt, delay=round(delay, 3))
        self.sub_retry_at = now + delay
        self.set_commands(client, "unavailable")
        return None

    def set_commands(self, client: mqtt.Client, state: str) -> None:
        """Record whether commands can arrive, and tell the cloud if that changed."""
        changed = state != self.commands_state
        self.commands_state = state
        if changed and self.online_published:
            self.publish_status(client, "online")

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
                commands=self.commands_state,
            )
        retain = not bug("status-not-retained")
        return client.publish(self.topics["status"], json.dumps(status), qos=1, retain=retain)

    # Provisioning

    def enroll(self) -> None:
        """Get a device certificate with the factory identity. Returns once
        enrolled, or when the gateway stops."""
        key = self.keys.new(self.device_id)
        attempt = 0
        while not self.stopping:
            try:
                response = self.provision(
                    "/v1/enroll", key.csr, self.config["factory_cert"], self.config["factory_key"]
                )
                chain, broker = self.check_provisioned(response, key, need_broker=True)
            except ProvisioningRejected as error:
                delay = self.config["backoff_max"]
                log("enrollment_rejected", "warning", reason=str(error), status=error.status,
                    delay=delay)  # fmt: skip
                self.offline(delay)
                continue
            except ProvisioningFailed as error:
                cap = min(self.config["backoff_max"], self.config["backoff_base"] * 2**attempt)
                delay = cap if bug("no-jitter") else random.uniform(0, cap)
                log("enrollment_failed", "warning", reason=str(error), attempt=attempt,
                    delay=round(delay, 3))  # fmt: skip
                attempt += 1
                self.offline(delay)
                continue
            self.identity.store(key, chain, broker)
            log("enrolled", certificate_expires=self._certificate_expires())
            return

    def renewal_due(self) -> bool:
        if not self.can_renew or self.identity.not_after is None:
            return False
        if time.monotonic() < self.next_renewal:
            return False
        now = time.time()
        if bug("late-renewal"):
            return now >= self.identity.not_after
        lifetime = self.identity.not_after - self.identity.not_before
        return self.identity.not_after - now < self.config["renew_fraction"] * lifetime

    def renew(self) -> bool:
        """Get a new certificate with a new key. Return True if it is stored."""
        log("renewal_started", attempt=self.renew_attempt)
        key = self.keys.new(self.device_id)
        identity = self.identity.path
        try:
            response = self.provision("/v1/renew", key.csr, identity / "device.crt", identity / "device.key")
            chain, broker = self.check_provisioned(response, key, need_broker=False)
        except ProvisioningFailed as error:
            self.keys.discard(key.pem)
            cap = min(self.config["backoff_max"],
                      self.config["backoff_base"] * 2**self.renew_attempt)  # fmt: skip
            delay = random.uniform(0, cap)
            log("renewal_failed", "warning", reason=str(error), attempt=self.renew_attempt,
                delay=round(delay, 3))  # fmt: skip
            self.renew_attempt += 1
            self.next_renewal = time.monotonic() + delay
            return False
        oldest = self.identity.previous / "device.key"
        oldest_pem = oldest.read_bytes() if oldest.exists() else None
        self.identity.back_up()
        self.identity.store(key, chain, broker)
        if oldest_pem is not None:  # only the current and previous keys are kept
            self.keys.discard(oldest_pem)
        self.renew_attempt = 0
        self.just_renewed = True
        log("renewed", certificate_expires=self._certificate_expires())
        return True

    def roll_back(self, reason: str) -> None:
        """The broker rejected the new certificate: use the previous one."""
        self.just_renewed = False
        if bug("no-rollback"):
            return
        rejected = (self.identity.path / "device.key").read_bytes()
        self.identity.restore()
        self.keys.discard(rejected)
        # The previous certificate still needs renewing, but not at once.
        self.next_renewal = time.monotonic() + self.config["backoff_max"]
        log("renewal_rolled_back", "warning", reason=reason,
            certificate_expires=self._certificate_expires())  # fmt: skip

    def provision(self, path: str, csr: bytes, certfile: Any, keyfile: Any) -> dict[str, Any]:
        """Send a CSR to the provisioning service, and return its JSON reply."""
        parts = urlsplit(self.config["provisioning_url"].rstrip("/") + path)
        try:
            context = client_tls_context(self.config["ca_file"])
            context.load_cert_chain(certfile, keyfile)
            connection = http.client.HTTPSConnection(
                parts.hostname, parts.port or 443, context=context,
                timeout=self.http_timeout(),
            )  # fmt: skip
            try:
                connection.request("POST", parts.path, body=csr, headers={"Content-Type": "application/pkcs10"})
                response = connection.getresponse()
                body = response.read()
            finally:
                connection.close()
        except ssl.SSLCertVerificationError as error:
            raise ProvisioningFailed(f"certificate verification failed: {error.verify_message}") from error
        except (OSError, http.client.HTTPException) as error:
            raise ProvisioningFailed(f"{type(error).__name__}: {error}") from error
        if 400 <= response.status < 500:
            raise ProvisioningRejected(response.status, response.reason)
        if response.status != 200:
            raise ProvisioningFailed(f"{response.status} {response.reason}")
        try:
            reply = json.loads(body)
            if not isinstance(reply, dict):
                raise ValueError("not a JSON object")
        except ValueError as error:
            raise ProvisioningFailed(f"invalid reply: {error}") from error
        return reply

    def check_provisioned(
        self, reply: dict[str, Any], key: NewKey, *, need_broker: bool
    ) -> tuple[bytes, dict[str, Any] | None]:
        """Check that the certificate is for this key and device."""
        try:
            chain = reply["certificate"].encode()
            cert = x509.load_pem_x509_certificate(chain)
        except (KeyError, AttributeError, ValueError) as error:
            raise ProvisioningFailed(f"no usable certificate in the reply: {error}") from error
        if _spki(cert.public_key()) != key.public_der:
            raise ProvisioningFailed("the certificate is not for the gateway's key")
        names = cert.subject.get_attributes_for_oid(NameOID.COMMON_NAME)
        if not names or names[0].value != self.device_id:
            raise ProvisioningFailed(f"the certificate is not for {self.device_id}")
        broker = reply.get("mqtt")
        if broker is None and not need_broker:
            return chain, None
        if (
            not isinstance(broker, dict)
            or not isinstance(broker.get("host"), str)
            or not isinstance(broker.get("port"), int)
        ):
            raise ProvisioningFailed("the reply has no valid broker address")
        return chain, {"host": broker["host"], "port": broker["port"]}

    # Commands

    def handle_commands(self) -> None:
        while True:
            try:
                payload = self.commands.get_nowait()
            except queue.Empty:
                return
            self.handle_command(payload)

    def handle_command(self, payload: bytes) -> None:
        try:
            command = json.loads(payload)
            request_id, name = command["request_id"], command["command"]
            args = command.get("args", {})
            if not isinstance(request_id, str) or not isinstance(name, str):
                raise ValueError("request_id and command must be strings")
            if not isinstance(args, dict):
                raise ValueError("args must be an object")
        except (ValueError, KeyError, TypeError) as error:
            log("command_invalid", "warning", reason=f"{type(error).__name__}: {error}")
            return

        stored = None if bug("repeat-commands") else self.results.get(request_id)
        if stored is not None:
            log("command_repeated", request_id=request_id, status=stored["status"])
            self.replies.put(stored)
            return

        log("command_received", request_id=request_id, command=name)
        if name == "set_batch_interval":
            seconds = args.get("seconds")
            try:
                parse_settings({"batch_interval": seconds})
            except ValueError as error:
                self.finish(request_id, name, "failed", str(error))
                return
            self.save_setting("batch_interval", seconds)
            self.finish(request_id, name, "done", f"batch interval is {seconds} s")
        elif name == "get_diagnostics":
            diagnostics = {
                "spool_files": len(self.spool.names()),
                "dropped": self.dropped,
                "certificate_expires": self._certificate_expires(),
                "uptime": round(time.monotonic() - self.started, 3),
            }
            self.finish(request_id, name, "done", "diagnostics", diagnostics=diagnostics)
        elif name == "install_bundle":
            problem = _bundle_problem(args)
            if problem:
                self.finish(request_id, name, "failed", problem)
                return
            self.finish(request_id, name, "accepted", "download queued")
            self.installs.put((request_id, args))
        else:
            self.finish(request_id, name, "failed", f"unknown command {name!r}")

    def finish(self, request_id: str, name: str, status: str, detail: str, **extra: Any) -> None:
        """Store a command's result and queue the reply."""
        result = {"request_id": request_id, "status": status, "detail": detail, **extra}
        self.results.put(result)
        self.replies.put(result)
        if status != "accepted":
            log("command_finished", request_id=request_id, command=name, status=status,
                detail=detail)  # fmt: skip

    def publish_replies(self, client: mqtt.Client) -> None:
        """Publish queued replies. A reply lost with the connection is not
        sent again, but the cloud can repeat the request to get it."""
        while True:
            try:
                reply = self.replies.get_nowait()
            except queue.Empty:
                return
            client.publish(self.topics["responses"], json.dumps(reply), qos=1)

    def save_setting(self, key: str, value: Any) -> None:
        with self.settings_lock:
            settings = self._load_settings()
            settings[key] = value
            write_atomic(self.settings_file, json.dumps(settings).encode())
            self.config = {**self.base_config, **settings}

    def _load_settings(self) -> dict[str, Any]:
        try:
            content = self.settings_file.read_bytes()
        except FileNotFoundError:
            return {}
        try:
            return parse_settings(json.loads(content))
        except ValueError as error:
            raise ValueError(f"{self.settings_file}: {error}") from error

    # Downloads

    def _install_loop(self) -> None:
        """Install bundles one at a time, in the installer thread."""
        while True:
            request_id, args = self.installs.get()
            try:
                detail = self.install(args)
            except InstallFailed as error:
                self.finish(request_id, "install_bundle", "failed", str(error))
            except Exception as error:  # a bug in the gateway
                log("internal_error", "error", reason=f"{type(error).__name__}: {error}")
                self.finish(request_id, "install_bundle", "failed", f"internal error: {error}")
            else:
                self.finish(request_id, "install_bundle", "done", detail)

    def install(self, args: dict[str, Any]) -> str:
        sha256, size, target = args["sha256"], args["size"], args["target"]
        downloads = self.state / "downloads"
        downloads.mkdir(exist_ok=True)
        part = downloads / f"{sha256}.part"

        attempt = 0
        while True:
            attempt += 1
            try:
                self.download(args["url"], part)
                break
            except DownloadInterrupted as error:
                if attempt == DOWNLOAD_ATTEMPTS:
                    raise InstallFailed(f"download failed after {attempt} attempts: {error}") from error
                if error.delay is None:
                    cap = min(self.config["backoff_max"],
                              self.config["backoff_base"] * 2 ** (attempt - 1))  # fmt: skip
                    delay = random.uniform(0, cap)
                else:
                    delay = 0.0 if bug("ignore-retry-after") else error.delay
                log("download_retry", "warning", url=args["url"], attempt=attempt,
                    reason=str(error), delay=round(delay, 3))  # fmt: skip
                self.wait(delay)

        content = part.read_bytes()
        if len(content) != size:
            part.unlink()
            raise InstallFailed(f"size is {len(content)} bytes, expected {size}")
        actual = hashlib.sha256(content).hexdigest()
        if actual != sha256 and not bug("skip-hash-check"):
            part.unlink()
            raise InstallFailed(f"SHA-256 is {actual}, expected {sha256}")

        if target == "config":
            try:
                settings = parse_settings(json.loads(content))
            except ValueError as error:
                part.unlink()
                raise InstallFailed(f"invalid config bundle: {error}") from error
            with self.settings_lock:
                if bug("non-atomic-install"):
                    self.settings_file.write_bytes(content)
                else:
                    write_atomic(self.settings_file, content)
                self.config = {**self.base_config, **settings}
            part.unlink()
        else:
            firmware = self.state / "firmware"
            firmware.mkdir(exist_ok=True)
            os.replace(part, firmware / f"{sha256}.bin")
        log("bundle_installed", target=target, sha256=sha256, size=size)
        return f"installed {target} bundle {sha256[:12]}"

    def download(self, url: str, part: Path) -> None:
        """Download `url` into `part`, continuing a partial download if possible."""
        start = part.stat().st_size if part.exists() else 0
        if bug("restart-download"):
            start = 0
        parts = urlsplit(url)
        path = parts.path + (f"?{parts.query}" if parts.query else "")
        connection = http.client.HTTPSConnection(
            parts.hostname, parts.port or 443, context=self.https_context(),
            timeout=self.http_timeout(),
        )  # fmt: skip
        try:
            connection.request("GET", path, headers={"Range": f"bytes={start}-"} if start else {})
            response = connection.getresponse()
            status = f"{response.status} {response.reason}"
            if response.status == 429:
                raise DownloadInterrupted(status, _retry_after(response.getheader("Retry-After")))
            if response.status >= 500:
                raise DownloadInterrupted(status)
            if response.status == 206 and start and _range_start(response) == start:
                mode = "ab"
            elif response.status == 200:
                mode = "wb"
            elif response.status == 206:
                part.unlink(missing_ok=True)  # not the range asked for: start again
                raise DownloadInterrupted(f"{status} with Content-Range "
                                          f"{response.getheader('Content-Range')}")  # fmt: skip
            else:
                raise InstallFailed(f"download refused: {status}")

            expected = response.getheader("Content-Length")
            received = 0
            with open(part, mode) as file:
                while chunk := response.read(CHUNK):
                    file.write(chunk)
                    received += len(chunk)
            if expected is not None and received < int(expected):
                raise DownloadInterrupted(f"connection closed after {received} of {expected} bytes")
        except ssl.SSLCertVerificationError as error:
            raise DownloadInterrupted(f"certificate verification failed: {error.verify_message}") from error
        except (OSError, http.client.HTTPException) as error:
            raise DownloadInterrupted(f"{type(error).__name__}: {error}") from error
        finally:
            connection.close()

    def http_timeout(self) -> float | None:
        """The limit for each HTTPS connection and read. None waits forever."""
        return None if bug("no-http-timeout") else self.config["http_timeout"]

    def https_context(self) -> ssl.SSLContext:
        context = client_tls_context(self.config["ca_file"])
        context.load_cert_chain(self.identity.path / "device.crt", self.identity.path / "device.key")
        return context

    def wait(self, delay: float) -> None:
        deadline = time.monotonic() + delay
        while not self.stopping and time.monotonic() < deadline:
            time.sleep(min(LOOP_STEP, deadline - time.monotonic()))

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
            pem = (self.identity.path / "device.crt").read_bytes()
        except FileNotFoundError:
            return None
        expires = x509.load_pem_x509_certificate(pem).not_valid_after_utc
        return expires.isoformat().replace("+00:00", "Z")


def _bundle_problem(args: dict[str, Any]) -> str | None:
    """Return what is wrong with install_bundle's arguments, if anything."""
    url = args.get("url")
    if not isinstance(url, str) or urlsplit(url).scheme != "https":
        return "url must be an https URL"
    sha256 = args.get("sha256")
    if not isinstance(sha256, str) or not re.fullmatch(r"[0-9a-f]{64}", sha256):
        return "sha256 must be 64 lowercase hex digits"
    size = args.get("size")
    if isinstance(size, bool) or not isinstance(size, int) or size < 0:
        return "size must be a whole number of bytes"
    if args.get("target") not in ("config", "firmware"):
        return "target must be config or firmware"
    return None


def _retry_after(value: str | None) -> float | None:
    """Return the delay that a Retry-After header asks for, in seconds."""
    if value is None:
        return None
    if value.strip().isdigit():
        return min(float(value), 3600.0)
    try:
        when = email.utils.parsedate_to_datetime(value)
    except (TypeError, ValueError):
        return None
    return min(max(0.0, when.timestamp() - time.time()), 3600.0)


def _range_start(response: http.client.HTTPResponse) -> int | None:
    match = re.fullmatch(r"bytes (\d+)-\d+/(\d+|\*)", response.getheader("Content-Range") or "")
    return int(match.group(1)) if match else None


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--config", required=True, type=Path)
    args = parser.parse_args()

    unknown = BUGS - STAGE_1_BUGS - STAGE_2_BUGS - STAGE_3_BUGS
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

    try:
        gateway = Gateway(config)
    except (OSError, ValueError) as error:
        log("config_invalid", "error", reason=str(error))
        return 2

    def stop(signum: int, frame: object) -> None:
        gateway.stopping = True

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    return gateway.run()


if __name__ == "__main__":
    sys.exit(main())
