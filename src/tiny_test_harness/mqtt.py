"""MQTT in client mode: a Mosquitto broker that the harness controls, and an
MQTT client that plays the cloud application.

The broker's log is recorded line by line as `log.text` on the broker's
channel, so tests and timelines can see what the broker saw, such as TLS
failures from the DUT.

The client uses MQTT 5. It subscribes with "no local", so it does not receive
its own messages, and with "retain as published", so a message's retain flag
shows whether the publisher set it.
"""

from __future__ import annotations

import getpass
import json
import signal
import socket
import ssl
import subprocess
import threading
import time
import weakref
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import IO, Any

import paho.mqtt.client as paho
from paho.mqtt.packettypes import PacketTypes
from paho.mqtt.properties import Properties
from paho.mqtt.subscribeoptions import SubscribeOptions

from .channel import DEFAULT_TIMEOUT, Channel, Codec, Compare, Differences, compare_line, decoded, encoded
from .journal import ExpectationFailed, HarnessError, Journal, Record
from .tcp_proxy import reserve, send_at_once

__all__ = ["Mosquitto", "MqttClient", "Publish"]

START_TIMEOUT = 5.0
SETUP_GUIDE = "docs/using-in-your-project.md, section 2"
# The configuration file is the harness's own, so failing to open it usually
# means the system did not let Mosquitto read it.
APPARMOR_HINT = (
    "\nThe configuration file exists, so the system probably kept Mosquitto from "
    "reading it. On Ubuntu, AppArmor confines /usr/sbin/mosquitto to the packaged "
    "service's paths, also inside containers. Run a copy at another path, such as "
    f"mosquitto-test, which Mosquitto() uses by default ({SETUP_GUIDE})."
)
SEND_TIMEOUT = 5.0


class Mosquitto(Channel):
    """A Mosquitto broker with one TLS listener that requires client certificates.

    Clients are identified by their certificate's common name. With
    `persistence`, sessions and retained messages survive a restart.

    With `acl`, the broker grants topics as a real server's access rules
    would: the lines of a Mosquitto ACL file (`acl_file` in
    mosquitto.conf(5)), such as `pattern readwrite devices/%u/#`, where
    `%u` is the client's user name, its certificate's common name. A
    client then may use only what the lines grant it, the harness's own
    clients too. Without `acl`, every client may use every topic.

    With `revocation_lists`, the broker refuses a client whose certificate
    is on one of them. They are PEM, such as
    `pki.CertificateAuthority.revocation_list()` makes, one from **each** CA
    that issues certificates to clients, though it has revoked none: without
    its CA's list a client is refused, also the harness's own. Only the
    client's own certificate is checked, not its CA's.

    It listens on `host`, an IPv4 address of this computer: by default only
    for programs on this computer. A board needs the address of the network
    that it is on, or "0.0.0.0" for all of them. The broker's certificate
    must name the address or host name that each client uses.
    """

    can_send = False
    can_receive = True

    def __init__(
        self,
        journal: Journal,
        workdir: str | Path,
        *,
        certfile: str | Path,
        keyfile: str | Path,
        cafile: str | Path,
        name: str = "broker",
        host: str = "127.0.0.1",
        port: int = 0,
        persistence: bool = True,
        acl: Sequence[str] | None = None,
        revocation_lists: Sequence[bytes] | None = None,
        executable: str = "mosquitto-test",
    ):
        super().__init__(journal, name)
        self.workdir = Path(workdir)
        """The folder that holds the broker's files, and what it stores."""
        self.workdir.mkdir(parents=True, exist_ok=True)
        self.host = host
        self.port = port
        self._release_port: Callable[[], object] = lambda: None
        if not port:
            # Kept until close(), or until the broker object is gone: nobody
            # else gets the port before the broker starts, or as it restarts.
            reserved = reserve(host=host)
            self.port = reserved.getsockname()[1]
            self._release_port = weakref.finalize(self, reserved.close)
        self.executable = executable
        self.config_file = self.workdir / "mosquitto.conf"
        """The broker's configuration, as the harness wrote it."""
        self.acl_file: Path | None = None
        """The access rules, or None if the broker was created without `acl`."""
        if acl is not None:
            self.acl_file = self.workdir / "acl"
            self.acl_file.write_text("".join(f"{line}\n" for line in acl))
        self.revocation_file: Path | None = None
        """The revocation lists, or None if it was created without them."""
        self._revocation_lists: list[dict[str, Any]] = []
        if revocation_lists is not None:
            self._revocation_lists = _describe_revocation_lists(revocation_lists)
            self.revocation_file = self.workdir / "revoked.pem"
            self.revocation_file.write_bytes(b"\n".join(revocation_lists))
        self.config_file.write_text(
            "\n".join([
                f"user {getpass.getuser()}",
                f"listener {self.port} {host}",
                f"cafile {cafile}",
                f"certfile {certfile}",
                f"keyfile {keyfile}",
                "require_certificate true",
                "use_identity_as_username true",
                f"persistence {'true' if persistence else 'false'}",
                f"persistence_location {self.workdir}/",
                "log_dest stdout",
                "log_type error",
                "log_type warning",
                "log_type notice",
                "log_type information",
                "log_timestamp false",
                "connection_messages true",
                "set_tcp_nodelay true",  # as send_at_once() for the harness's own sockets
                *([f"acl_file {self.acl_file}"] if self.acl_file else []),
                *([f"crlfile {self.revocation_file}"] if self.revocation_file else []),
                "",
            ])
        )  # fmt: skip
        self._process: subprocess.Popen | None = None
        self._reader: threading.Thread | None = None

    def __enter__(self) -> Mosquitto:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    @property
    def running(self) -> bool:
        """Whether the broker's process runs."""
        return self._process is not None and self._process.poll() is None

    def start(self, timeout: float = START_TIMEOUT) -> Record:
        """Start the broker, and return once it accepts connections."""
        if self.running:
            raise RuntimeError(f"{self.name} is already running")
        try:
            self._process = subprocess.Popen(
                [self.executable, "-c", str(self.config_file)],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
            )
        except FileNotFoundError as error:
            raise HarnessError(
                f"{self.name}: {self.executable!r} not found. Install Mosquitto, and copy its "
                f"executable to mosquitto-test, or pass executable= ({SETUP_GUIDE})."
            ) from error
        started = self.journal.last_seq
        self._reader = threading.Thread(target=self._read, args=(self._process.stdout,))
        self._reader.start()
        deadline = time.monotonic() + timeout
        while not self.journal.wait(_running(self.name), after=started, timeout=0.05):
            if self._process.poll() is not None or time.monotonic() > deadline:
                self._terminate()
                lines = [r.attributes["line"] for r in self.log_lines()][-10:]
                hint = APPARMOR_HINT if any("Unable to open config file" in line for line in lines) else ""
                raise HarnessError(f"{self.name} did not start:\n  " + "\n  ".join(lines) + hint)
        attributes: dict[str, Any] = {"port": self.port}
        if self.revocation_file:
            attributes["revocation_lists"] = self._revocation_lists
        return self.journal.append("lifecycle", "broker.started", channel=self.name, attributes=attributes)

    def stop(self) -> Record:
        """Stop the broker cleanly, so it saves its persistent state.

        The request is recorded first. Waiting happens outside the journal
        lock, because the broker's last log lines still need to be recorded.
        """
        process = self._process
        if process is None or process.poll() is not None:
            raise RuntimeError(f"{self.name} is not running")
        self.journal.append_after(
            process.terminate, "lifecycle", "broker.stop_requested", channel=self.name,
            direction="outbound",
        )  # fmt: skip
        self._terminate()
        return self.journal.append(
            "lifecycle", "broker.stopped", channel=self.name,
            attributes={"exit_code": process.returncode},
        )  # fmt: skip

    def restart(self) -> Record:
        """Stop the broker cleanly, then start it on the same port. It keeps its
        sessions and retained messages, unless `persistence` is false."""
        self.stop()
        return self.start()

    def reload(
        self,
        acl: Sequence[str] | None = None,
        timeout: float = START_TIMEOUT,
        *,
        revocation_lists: Sequence[bytes] | None = None,
    ) -> Record:
        """Make the running broker read its configuration again, as SIGHUP
        does, and return once it has, without closing a connection.

        With `acl`, these lines replace the ACL file first: the new rules
        apply from each client's next message on, as a real server's rules
        changed while devices are connected (MQTT-15). The broker must have
        been created with `acl` for that.

        With `revocation_lists`, these replace all the lists, if the broker
        was created with some. They apply to each client's next connection:
        one that is open stays open. Mosquitto lets everyone in if it can't
        read the lists again, so that is a HarnessError here.
        """
        process = self._process
        if process is None or process.poll() is not None:
            raise RuntimeError(f"{self.name} is not running")
        if acl is not None:
            if self.acl_file is None:
                raise RuntimeError(f"{self.name} was created without acl, so it has no access rules to change")
        attributes: dict[str, Any] = {"acl": list(acl) if acl is not None else None}
        if revocation_lists is not None:
            if self.revocation_file is None:
                raise RuntimeError(f"{self.name} was created without revocation_lists, so it has none to change")
            attributes["revocation_lists"] = self._revocation_lists = _describe_revocation_lists(revocation_lists)
            self.revocation_file.write_bytes(b"\n".join(revocation_lists))
        if acl is not None and self.acl_file is not None:
            self.acl_file.write_text("".join(f"{line}\n" for line in acl))
        requested = self.journal.append_after(
            lambda: process.send_signal(signal.SIGHUP), "lifecycle", "broker.reload_requested",
            channel=self.name, direction="outbound",
            attributes=attributes,
        )  # fmt: skip
        reloaded = self.journal.wait(_reloaded(self.name), after=requested.seq, timeout=timeout)
        if reloaded is None:
            lines = [r.attributes["line"] for r in self.log_lines()][-10:]
            raise HarnessError(f"{self.name} did not reload in {timeout} s:\n  " + "\n  ".join(lines))
        if self.revocation_file:
            self._check_revocation_lists_read(reloaded, timeout)
        return self.journal.append("lifecycle", "broker.reloaded", channel=self.name, related_to=requested.seq)

    def _check_revocation_lists_read(self, reloaded: Record, timeout: float) -> None:
        """Mosquitto says that it reloads before it reads the lists, and says
        nothing once it has. It does one thing at a time, so when it logs a
        connection made now, any error about the lists is in its log."""
        here = "127.0.0.1" if self.host == "0.0.0.0" else self.host
        with socket.create_connection((here, self.port), timeout) as probe:
            address, port = probe.getsockname()
            line = f"New connection from {address}:{port} "
            done = self.journal.wait(
                lambda r: r.channel == self.name and r.type == "log.text" and line in r.attributes["line"],
                after=reloaded.seq, timeout=timeout,
            )  # fmt: skip
        errors = [r.attributes["line"] for r in self.log_lines("certificate revocation file") if r.seq > reloaded.seq]
        if errors:
            raise HarnessError(f"{self.name} can't read its revocation lists, and lets everyone in:\n  {errors[-1]}")
        if done is None:
            raise HarnessError(f"{self.name} did not take a connection in {timeout} s after reloading")

    def log_lines(self, containing: str = "") -> list[Record]:
        """The broker's log lines so far that contain this text, without waiting."""
        return [
            r
            for r in self.journal.records(self._start)
            if r.channel == self.name and r.type == "log.text"
            and containing in r.attributes["line"]
        ]  # fmt: skip

    def wait_for_log(self, containing: str, timeout: float = DEFAULT_TIMEOUT) -> Record:
        """Return the next broker log line that contains this text."""
        what = f"broker log line containing {containing!r}"
        record = self._next(
            "log",
            what,
            lambda r: r.type == "log.text" and containing in r.attributes["line"],
            timeout,
            compare_line(containing),
        )
        self._result(True, what, record)
        return record

    def close(self) -> None:
        """Stop the broker if it runs, and give its port back."""
        try:
            if self.running:
                self.stop()
        finally:
            self._release_port()

    def _terminate(self) -> None:
        process = self._process
        assert process is not None, "only called once the broker has started"
        if process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()
        if self._reader:
            self._reader.join()

    def _read(self, stream: IO[bytes]) -> None:
        try:
            with stream:
                for line in stream:
                    self.journal.append(
                        "message", "log.text", channel=self.name, direction="inbound",
                        attributes={"line": line.decode(errors="replace").rstrip()},
                    )  # fmt: skip
        except Exception as error:
            self.journal.fail(error)


@dataclass(frozen=True)
class Publish:
    """A message that the client received. `record` is its journal entry."""

    record: Record

    @property
    def topic(self) -> str:
        """The topic it was published on."""
        return self.record.attributes["topic"]

    @property
    def qos(self) -> int:
        """The quality of service it arrived with: 0, 1 or 2."""
        return self.record.attributes["qos"]

    @property
    def retain(self) -> bool:
        """The retain flag as the sender set it, also on a message that arrives
        as it is published. So it doesn't tell a kept message from a new one."""
        return self.record.attributes["retain"]

    @property
    def payload(self) -> bytes:
        """The payload, with secrets removed. Empty if the message had none."""
        return self.record.body or b""

    @property
    def content_type(self) -> str | None:
        """The MQTT 5 content type, or None if the message has none."""
        return self.record.attributes.get("content_type")

    @property
    def payload_format(self) -> int | None:
        """The MQTT 5 payload format indicator (0 bytes, 1 UTF-8), or None."""
        return self.record.attributes.get("payload_format")

    @property
    def message_expiry(self) -> int | None:
        """The seconds left of the message's expiry interval when the broker
        sent it, or None if the message does not expire."""
        return self.record.attributes.get("message_expiry")

    @property
    def user_properties(self) -> list[tuple[str, str]]:
        """The MQTT 5 user properties, in order. Empty if there are none."""
        return [tuple(pair) for pair in self.record.attributes.get("user_properties", [])]

    def json(self) -> Any:
        """The payload read as JSON. Fails the test if it isn't JSON."""
        try:
            return json.loads(self.payload)
        except ValueError as error:
            raise ExpectationFailed(f"{self.topic}: payload is not valid JSON: {error}") from error

    def decode(self, codec: Codec) -> Any:
        """The payload in another format than JSON."""
        return decoded(self.payload, codec, f"{self.topic}: payload")


class MqttClient(Channel):
    """An MQTT 5 client that records every message it receives.

    The client keeps its session in the broker between connections, so with a
    persistent broker it misses nothing while the broker restarts.
    """

    can_send = True
    can_receive = True

    def __init__(
        self,
        journal: Journal,
        host: str,
        port: int,
        *,
        name: str = "cloud",
        subscribe: Iterable[str] = ("#",),
        ssl_context: ssl.SSLContext | None = None,
        client_id: str | None = None,
        timeout: float = START_TIMEOUT,
    ):
        super().__init__(journal, name)
        self._topics = list(subscribe)
        self._subscribed = threading.Event()  # or refused
        self._refused: str | None = None
        self._client = paho.Client(
            paho.CallbackAPIVersion.VERSION2,
            client_id=client_id or f"harness-{name}",
            protocol=paho.MQTTv5,
        )
        if ssl_context:
            self._client.tls_set_context(ssl_context)
        # The stubs say int, but paho takes fractions of a second, and tests need them.
        self._client.reconnect_delay_set(min_delay=0.05, max_delay=0.5)  # type: ignore[arg-type]
        self._client.on_socket_open = self._guard(self._on_socket_open)
        self._client.on_connect = self._guard(self._on_connect)
        self._client.on_subscribe = self._guard(self._on_subscribe)
        self._client.on_message = self._guard(self._on_message)
        self._client.on_disconnect = self._guard(self._on_disconnect)
        properties = Properties(PacketTypes.CONNECT)
        properties.SessionExpiryInterval = 3600
        try:
            # A clean session the first time only, so reconnects keep the session.
            self._client.connect(
                host, port, keepalive=10, properties=properties,
                clean_start=paho.MQTT_CLEAN_START_FIRST_ONLY,
            )  # fmt: skip
        except (OSError, ssl.SSLError) as error:
            raise HarnessError(f"{name} could not connect to {host}:{port}: {error}") from error
        self._client.loop_start()
        if not self._subscribed.wait(timeout):
            self._client.loop_stop()
            raise HarnessError(f"{name} did not subscribe within {timeout:g} s")
        if self._refused:
            self._client.loop_stop()
            raise HarnessError(f"{name}: the broker refused the connection: {self._refused}")

    def __enter__(self) -> MqttClient:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    def publish(
        self,
        topic: str,
        payload: bytes | str | Any,
        *,
        qos: int = 1,
        retain: bool = False,
        content_type: str | None = None,
        payload_format: int | None = None,
        message_expiry: int | None = None,
        user_properties: Sequence[tuple[str, str]] = (),
        codec: Codec | None = None,
    ) -> Record:
        """Publish a message, and wait until the broker has it.

        A payload that is not bytes or text is sent as JSON. With `codec`, any
        payload is sent in its format. The content type is still sent only
        when given, as it changes what the DUT receives.

        The MQTT 5 properties are sent only when given, and are recorded in
        the same attributes as a received message's.

        The message is recorded when it is handed to the MQTT library, before
        it is written to the socket. Waiting for the broker happens after the
        record, so that the journal is free for any reaction.
        """
        data = encoded(payload, codec)
        recorded = _properties(content_type, payload_format, message_expiry, user_properties)
        attributes: dict[str, Any] = {"topic": topic, "qos": qos, "retain": retain, **recorded}
        properties = None
        if recorded:
            properties = Properties(PacketTypes.PUBLISH)
            if content_type is not None:
                properties.ContentType = content_type
            if payload_format is not None:
                properties.PayloadFormatIndicator = payload_format
            if message_expiry is not None:
                properties.MessageExpiryInterval = message_expiry
            if user_properties:
                properties.UserProperty = [tuple(pair) for pair in user_properties]
        sent: list[paho.MQTTMessageInfo] = []

        def send() -> None:
            info = self._client.publish(topic, data, qos=qos, retain=retain, properties=properties)
            if info.rc != paho.MQTT_ERR_SUCCESS:
                raise HarnessError(f"{self.name} could not publish: {paho.error_string(info.rc)}")
            sent.append(info)

        record = self.journal.append_after(
            send, "message", "mqtt.publish", channel=self.name, direction="outbound",
            attributes=attributes, body=data,
        )  # fmt: skip
        # send() accepted only a queued message, so waiting cannot raise.
        info = sent[0]
        info.wait_for_publish(timeout=SEND_TIMEOUT)
        if not info.is_published():
            self.journal.append("lifecycle", "mqtt.publish_failed", channel=self.name, related_to=record.seq)
            raise HarnessError(f"{self.name}: the broker did not take the message to {topic}")
        return record

    def wait_for_publish(self, topic: str = "#", timeout: float = DEFAULT_TIMEOUT) -> Publish:
        """Return the next received message whose topic matches the filter `topic`.

        Each topic filter has its own position: this returns the first
        matching message after the one that the last wait with the same
        filter returned. Waiting on one topic never skips messages on another,
        so a test can follow a device's status and its telemetry separately.
        """
        what = f"message on {topic}"
        record = self._next(f"publish:{topic}", what, _on_topic(topic), timeout, _compare_topic(topic))
        # The latest message any wait has returned, for expect_no_publish().
        self._positions["publish"] = max(record.seq, self._positions.get("publish", self._start))
        self._result(True, what, record)
        return Publish(record)

    def expect_no_publish(self, topic: str = "#", *, duration: float) -> None:
        """Fail if a message on `topic` arrives within `duration` seconds.

        Messages that arrived after the latest one any wait_for_publish() has
        returned also count, whatever its topic filter.
        """
        self._absent("publish", f"no message on {topic}", _on_topic(topic), duration)

    def close(self) -> None:
        """Disconnect from the broker. Later messages are not received."""
        self._client.disconnect()
        self._client.loop_stop()

    def _guard(self, callback: Callable[..., None]) -> Callable[..., None]:
        """Report failures in callbacks, which run in the MQTT library's thread."""

        def guarded(*args: Any) -> None:
            try:
                callback(*args)
            except Exception as error:
                self.journal.fail(error)

        return guarded

    def _on_socket_open(self, client, userdata, sock) -> None:
        send_at_once(sock)

    def _on_connect(self, client, userdata, flags, reason_code, properties) -> None:
        self.journal.append(
            "lifecycle", "mqtt.connected", channel=self.name,
            attributes={"reason": str(reason_code), "session_present": flags.session_present},
        )  # fmt: skip
        if reason_code.is_failure:
            self._refused = str(reason_code)
            self._subscribed.set()
            return
        options = SubscribeOptions(qos=2, noLocal=True, retainAsPublished=True)
        client.subscribe([(topic, options) for topic in self._topics])

    def _on_subscribe(self, client, userdata, mid, reason_codes, properties) -> None:
        self.journal.append(
            "lifecycle", "mqtt.subscribed", channel=self.name,
            attributes={"topics": self._topics, "granted": [str(c) for c in reason_codes]},
        )  # fmt: skip
        self._subscribed.set()

    def _on_message(self, client, userdata, message: paho.MQTTMessage) -> None:
        attributes: dict[str, Any] = {"topic": message.topic, "qos": message.qos, "retain": bool(message.retain)}
        props = getattr(message, "properties", None)
        attributes.update(_properties(
            getattr(props, "ContentType", None), getattr(props, "PayloadFormatIndicator", None),
            getattr(props, "MessageExpiryInterval", None), getattr(props, "UserProperty", None) or (),
        ))  # fmt: skip
        self.journal.append(
            "message", "mqtt.publish", channel=self.name, direction="inbound",
            attributes=attributes, body=message.payload,
        )  # fmt: skip

    def _on_disconnect(self, client, userdata, flags, reason_code, properties) -> None:
        self.journal.append(
            "lifecycle", "mqtt.disconnected", channel=self.name,
            attributes={"reason": str(reason_code)},
        )  # fmt: skip


def _properties(
    content_type: str | None,
    payload_format: int | None,
    message_expiry: int | None,
    user_properties: Sequence[tuple[str, str]],
) -> dict[str, Any]:
    """The attributes that record a message's MQTT 5 properties: only those it has."""
    found: dict[str, Any] = {}
    if content_type is not None:
        found["content_type"] = content_type
    if payload_format is not None:
        found["payload_format"] = payload_format
    if message_expiry is not None:
        found["message_expiry"] = message_expiry
    if user_properties:
        found["user_properties"] = [list(pair) for pair in user_properties]
    return found


def _on_topic(topic_filter: str) -> Callable[[Record], bool]:
    return lambda r: (
        r.type == "mqtt.publish"
        and r.direction == "inbound"
        and paho.topic_matches_sub(topic_filter, r.attributes["topic"])
    )


def _compare_topic(topic_filter: str) -> Compare:
    """A topic is close to the filter if only one of its levels differs."""
    wanted = topic_filter.split("/")

    def compare(r: Record) -> Differences | None:
        if r.type != "mqtt.publish" or r.direction != "inbound":
            return None
        topic = r.attributes["topic"]
        if paho.topic_matches_sub(topic_filter, topic):
            return {}
        levels = topic.split("/")
        differing = sum(want not in ("+", have) for want, have in zip(wanted, levels, strict=False))
        return {"topic": (topic_filter, topic)} if len(levels) == len(wanted) and differing == 1 else None

    return compare


def _describe_revocation_lists(lists: Sequence[bytes]) -> list[dict[str, Any]]:
    """What the records say of each list. Raises ValueError for lists that
    would make the broker refuse to start, or skip one of them."""
    from cryptography import x509

    if not lists:
        raise ValueError("no revocation lists: give one from each CA of the clients, though it has revoked none")
    described: list[dict[str, Any]] = []
    seen = set()
    for pem in lists:
        if pem.count(b"-----BEGIN X509 CRL-----") != 1:
            raise ValueError("a revocation list is one CRL in PEM, as CertificateAuthority.revocation_list() makes")
        crl = x509.load_pem_x509_crl(pem)
        issuer = crl.issuer.rfc4514_string()
        number = key = None
        for extension in crl.extensions:
            if isinstance(extension.value, x509.CRLNumber):
                number = extension.value.crl_number
            elif isinstance(extension.value, x509.AuthorityKeyIdentifier):
                key = extension.value.key_identifier  # two CAs may have the same name
        if (issuer, key) in seen:
            raise ValueError(f"two revocation lists from {issuer}: the broker would use only one of them")
        seen.add((issuer, key))
        described.append({
            "issuer": issuer,
            "number": number,
            "expires": crl.next_update_utc.isoformat() if crl.next_update_utc else None,
            "revoked": [f"{entry.serial_number:x}" for entry in crl],
        })  # fmt: skip
    return described


def _reloaded(channel: str) -> Callable[[Record], bool]:
    """Match Mosquitto's log line that says it read its configuration again."""
    return lambda r: r.channel == channel and r.type == "log.text" and "Reloading config" in r.attributes["line"]


def _running(channel: str) -> Callable[[Record], bool]:
    """Match Mosquitto's log line that says it accepts connections."""
    return lambda r: r.channel == channel and r.type == "log.text" and r.attributes["line"].endswith(" running")
