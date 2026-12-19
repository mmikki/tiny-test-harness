"""An MQTT-aware proxy between the DUT and a broker: it ends TLS, records
every MQTT packet in both directions, and lets tests hold, drop, replace or
answer single packets.

    DUT --TLS--> MqttProxy --TLS--> Mosquitto

The broker still does all broker work: sessions, retained messages, wills
and routing. The proxy only sees and changes packets (docs/architecture.md,
section 5.1, step 2).

TLS. The proxy is a man in the middle, so it works only because the harness
controls the CA that the DUT trusts.
- `server_context` is the proxy's server side, with the certificate the DUT
  sees. If it requires client certificates, the proxy checks the DUT's
  certificate. The broker can no longer do that check itself.
- `upstream_context` is the proxy's client side towards the broker. It can be
  a function that takes the DUT's certificate (see describe_certificate) and
  returns a context, for example with a certificate that has the DUT's common
  name, so a broker that uses certificate names as user names still sees the
  DUT's identity.
- Without contexts, the proxy speaks plain TCP on that side.

Records:
- `mqtt.packet` for each packet: `inbound` from the DUT, `outbound` to it.
  The attributes hold the packet type, its fields, its violations of the
  specification (mqtt_codec.py) and its size. A PUBLISH payload is the body.
  Passwords are never recorded.
- `fault.mqtt_held`, then `fault.mqtt_released`, `fault.mqtt_dropped`,
  `fault.mqtt_replaced` or `fault.mqtt_answered`, for packets a test
  intercepts. `fault.mqtt_injected` for a packet a test sends unprompted.
  Packets that a test sends are `mqtt.packet` records with `injected` set.

Holding a packet also holds every later packet in the same direction,
because MQTT runs over one ordered stream. The other direction keeps
flowing.
"""

from __future__ import annotations

import collections
import itertools
import selectors
import socket
import ssl
import threading
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from .channel import DEFAULT_TIMEOUT, Channel
from .http_server import describe_certificate
from .journal import ExpectationFailed, HarnessError, Journal, Record, format_timeline
from .mqtt_codec import V311, Decoder, Packet, Session, encode
from .tls_hello import peek_client_hello

HANDSHAKE_TIMEOUT = 10.0
CHUNK = 16384
SENDERS = {"to_server": "client", "to_client": "server"}
DIRECTION_OF = {"client": "to_server", "server": "to_client"}


def jsonable(value: Any) -> Any:
    """Packet fields as JSON values: bytes become text if they are UTF-8,
    otherwise hex with a 0x prefix."""
    if isinstance(value, bytes):
        try:
            text = value.decode("utf-8")
            if text.isprintable():
                return text
        except UnicodeDecodeError:
            pass
        return "0x" + value.hex()
    if isinstance(value, dict):
        return {k: jsonable(v) for k, v in value.items()}
    if isinstance(value, list | tuple):
        return [jsonable(v) for v in value]
    return value


@dataclass(frozen=True)
class MqttPacket:
    """A recorded packet. `record` is its journal entry."""

    record: Record

    @property
    def type(self) -> str:
        return self.record.attributes["packet"]

    @property
    def sender(self) -> str:
        return self.record.attributes["sender"]

    @property
    def fields(self) -> dict[str, Any]:
        return self.record.attributes["fields"]

    @property
    def violations(self) -> list[str]:
        return self.record.attributes["violations"]

    @property
    def payload(self) -> bytes:
        return self.record.body or b""

    def __getitem__(self, key: str) -> Any:
        return self.fields[key]


class Intercepted:
    """A packet the proxy holds until the test decides what happens to it."""

    def __init__(self, proxy: MqttProxy, link: _Link, direction: str, packet: Packet, record: Record):
        self.proxy, self.link, self.direction = proxy, link, direction
        self.packet = packet
        self.record = record
        self.decision: tuple[str, bytes, str] | None = None  # (action, bytes, direction)

    @property
    def fields(self) -> dict[str, Any]:
        return self.packet.fields

    def forward(self) -> Record:
        """Send the packet on, as received."""
        return self._decide("released", self.packet.raw, self.direction)

    def drop(self) -> Record:
        """Never send the packet."""
        return self._decide("dropped", b"", self.direction)

    def replace(self, packet: Packet) -> Record:
        """Send `packet` on instead."""
        return self._decide("replaced", b"", self.direction, packet)

    def answer(self, packet: Packet) -> Record:
        """Send `packet` back to the sender, and don't send this one on. For
        example, answer a CONNECT with a refusing CONNACK."""
        other = "to_client" if self.direction == "to_server" else "to_server"
        return self._decide("answered", b"", other, packet)

    def _decide(self, action: str, data: bytes, direction: str, packet: Packet | None = None) -> Record:
        with self.proxy._lock:
            if self.decision is not None:
                raise HarnessError(f"packet #{self.record.seq} has already been {self.decision[0]}")
            record = self.proxy.journal.append(
                "lifecycle", f"fault.mqtt_{action}", channel=self.proxy.name,
                connection_id=self.link.id, direction="outbound",
                attributes={"packet": self.packet.type}, related_to=self.record.seq,
            )  # fmt: skip
            if packet is not None:
                data = encode(packet, self.link.session.version or V311)
                self.proxy._record_packet(self.link, direction, packet, data, injected=True)
            self.decision = (action, data, direction)
        self.link.wake()
        return record


class Rule:
    """Which packets to intercept. Returned by MqttProxy.intercept()."""

    def __init__(self, proxy: MqttProxy, type: str, sender: str | None, where: Any, count: int):
        self.proxy, self.type, self.sender, self.where = proxy, type, sender, where
        self.remaining = count
        self.caught: collections.deque[Intercepted] = collections.deque()

    def matches(self, packet: Packet, direction: str) -> bool:
        if self.remaining <= 0 or packet.type != self.type:
            return False
        if self.sender and SENDERS[direction] != self.sender:
            return False
        if callable(self.where):
            return bool(self.where(packet))
        return all(packet.fields.get(k) == v for k, v in (self.where or {}).items())

    def wait(self, timeout: float = DEFAULT_TIMEOUT) -> Intercepted:
        """Return the next packet this rule caught, waiting if needed."""
        what = f"an intercepted {self.type}"
        with self.proxy._lock:
            if not self.proxy._lock.wait_for(lambda: self.caught, timeout):
                self.proxy._result(False, what, None)
                raise ExpectationFailed(
                    f"{self.proxy.name}: no {self.type} to intercept within {timeout:g} s\n"
                    f"Latest records:\n{format_timeline(self.proxy.journal.records()[-20:])}"
                )
            caught = self.caught.popleft()
        self.proxy._result(True, what, caught.record)
        return caught

    def cancel(self) -> None:
        self.remaining = 0


class _Link:
    """One DUT connection and its broker connection, run by one thread."""

    def __init__(self, id: str, client: socket.socket):
        self.id = id
        self.client = client
        self.server: socket.socket | None = None
        self.session = Session()
        self.decoders = {d: Decoder(self.session) for d in SENDERS}
        self.queues: dict[str, collections.deque[tuple[bytes, Intercepted | None]]] = {
            d: collections.deque() for d in SENDERS
        }
        self.out = {d: bytearray() for d in SENDERS}
        self.inflight: dict[str, bytes | None] = {d: None for d in SENDERS}
        self.eof: set[str] = set()
        self.write_failed: set[str] = set()  # directions whose receiver had gone
        self.held: list[Intercepted] = []  # packets held on this connection
        self.closed = False
        self.counts = {d: 0 for d in SENDERS}
        self._wake_r, self._wake_w = socket.socketpair()
        self._wake_r.setblocking(False)

    def reader(self, direction: str) -> socket.socket:
        sock = self.client if direction == "to_server" else self.server
        assert sock is not None  # only used once both sides are connected
        return sock

    def writer(self, direction: str) -> socket.socket:
        sock = self.server if direction == "to_server" else self.client
        assert sock is not None
        return sock

    def wake(self) -> None:
        try:
            self._wake_w.send(b"x")
        except OSError:
            pass


class MqttProxy(Channel):
    def __init__(
        self,
        journal: Journal,
        upstream_host: str,
        upstream_port: int,
        *,
        name: str = "mqtt",
        server_context: ssl.SSLContext | None = None,
        upstream_context: ssl.SSLContext | Callable[[dict | None], ssl.SSLContext] | None = None,
        upstream_server_name: str | None = None,
        host: str = "127.0.0.1",
        port: int = 0,
    ):
        super().__init__(journal, name)
        self.upstream = (upstream_host, upstream_port)
        self.upstream_server_name = upstream_server_name or upstream_host
        self.server_context = server_context
        self.upstream_context = upstream_context
        self._listener = socket.create_server((host, port))
        self.host, self.port = self._listener.getsockname()[:2]
        self._lock = threading.Condition()
        self._links: dict[str, _Link] = {}
        self._rules: list[Rule] = []
        self._ids = itertools.count(1)
        self._threads: list[threading.Thread] = []
        self._stopped = False
        journal.append(
            "lifecycle", "proxy.listening", channel=name,
            attributes={"port": self.port, "upstream": f"{upstream_host}:{upstream_port}",
                        "mqtt": True, "tls": server_context is not None},
        )  # fmt: skip
        self._accepter = threading.Thread(target=self._accept, name=f"{name}-accept")
        self._accepter.start()

    def __enter__(self) -> MqttProxy:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    # --- What tests call ------------------------------------------------------

    def wait_for_packet(
        self, type: str, *, sender: str | None = None, where: dict[str, Any] | None = None,
        timeout: float = DEFAULT_TIMEOUT,
    ) -> MqttPacket:  # fmt: skip
        """Return the next packet of this type, from "client" (the DUT) or
        "server" (the broker), whose fields match `where`."""
        what = f"MQTT {type}" + (f" from the {sender}" if sender else "")
        record = self._next(f"packet:{type}:{sender}", what, lambda r: _is_packet(r, type, sender, where), timeout)
        self._result(True, what, record)
        return MqttPacket(record)

    def packets(self, type: str | None = None, sender: str | None = None) -> list[MqttPacket]:
        """All packets recorded so far, without waiting."""
        return [
            MqttPacket(r)
            for r in self.journal.records(self._start)
            if r.channel == self.name and _is_packet(r, type, sender, None)
        ]

    def expect_no_packet(self, type: str, *, sender: str | None = None, duration: float) -> None:
        """Fail if such a packet arrives within `duration` seconds."""
        what = f"no MQTT {type}" + (f" from the {sender}" if sender else "")
        self._absent(f"packet:{type}:{sender}", what, lambda r: _is_packet(r, type, sender, None), duration)

    def intercept(self, type: str, *, sender: str | None = None, where: Any = None, count: int = 1) -> Rule:
        """Hold the next `count` packets of this type until the test decides.

        `where` is a dictionary of field values, or a function that takes a
        mqtt_codec.Packet. Use rule.wait() to get each held packet.
        """
        rule = Rule(self, type, sender, where, count)
        with self._lock:
            self._rules.append(rule)
        self.journal.append(
            "lifecycle", "fault.mqtt_intercepting", channel=self.name, direction="outbound",
            attributes={"packet": type, "sender": sender, "count": count},
        )  # fmt: skip
        return rule

    def inject(self, packet: Packet, *, to: str = "client", connection: str | None = None) -> Record:
        """Send a packet unprompted, to the client (the DUT) or the server.

        It goes on the newest open connection, or on `connection` (its ID).
        It queues behind any held packet in the same direction, as it would
        in the stream. Returns the packet's record.
        """
        if to not in ("client", "server"):
            raise ValueError("to must be 'client' or 'server'")
        direction = DIRECTION_OF["server" if to == "client" else "client"]
        with self._lock:
            links = [link for link in self._links.values() if not link.closed]
            if connection is not None:
                links = [link for link in links if link.id == connection]
            if not links:
                raise HarnessError(f"{self.name}: no open connection to inject into")
            link = links[-1]
            data = encode(packet, link.session.version or V311)
            self.journal.append(
                "lifecycle", "fault.mqtt_injected", channel=self.name, connection_id=link.id,
                direction="outbound", attributes={"packet": packet.type, "to": to},
            )  # fmt: skip
            record = self._record_packet(link, direction, packet, data, injected=True)
            link.queues[direction].append((data, None))
        link.wake()
        return record

    def drop_connections(self) -> Record:
        """Close all open connections, on both sides."""
        with self._lock:
            links = list(self._links.values())
        record = self.journal.append(
            "lifecycle", "fault.connections_dropped", channel=self.name, direction="outbound",
            attributes={"connections": [link.id for link in links]},
        )  # fmt: skip
        for link in links:
            self._close(link, "harness")
        return record

    def close(self) -> None:
        with self._lock:
            self._stopped = True
            links = list(self._links.values())
        for link in links:
            self._close(link, "harness")
        try:
            self._listener.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        self._listener.close()
        self._accepter.join()
        for thread in self._threads:
            thread.join(HANDSHAKE_TIMEOUT + 1)

    # --- Connections ----------------------------------------------------------

    def _accept(self) -> None:
        try:
            while True:
                try:
                    sock, address = self._listener.accept()
                except OSError:
                    return  # closed
                with self._lock:
                    if self._stopped:
                        sock.close()
                        return
                link = _Link(f"{self.name}-{next(self._ids)}", sock)
                thread = threading.Thread(target=self._serve, args=(link, address), name=link.id)
                self._threads.append(thread)
                thread.start()
        except Exception as error:
            self.journal.fail(error)

    def _log(self, link: _Link, type: str, **fields: Any) -> Record:
        return self.journal.append("lifecycle", type, channel=self.name, connection_id=link.id, **fields)

    def _serve(self, link: _Link, address: tuple) -> None:
        try:
            self._log(link, "tcp.accepted", attributes={"peer": f"{address[0]}:{address[1]}"})
            certificate = None
            if self.server_context is not None:
                hello = peek_client_hello(link.client, HANDSHAKE_TIMEOUT, lambda: link.closed)
                if hello is not None:
                    self._log(link, "tls.client_hello", direction="inbound", attributes=hello)
                try:
                    tls = self.server_context.wrap_socket(link.client, server_side=True,
                                                          do_handshake_on_connect=False)  # fmt: skip
                    link.client = tls
                    tls.settimeout(HANDSHAKE_TIMEOUT)
                    tls.do_handshake()
                except OSError as error:
                    self._log(link, "tls.handshake_failed", attributes={"error": str(error)})
                    link.client.close()
                    return
                der = tls.getpeercert(binary_form=True)
                certificate = describe_certificate(der) if der else None
                cipher = tls.cipher()
                self._log(link, "tls.handshake", attributes={
                    "version": tls.version(), "cipher": cipher[0] if cipher else None,
                    "peer_certificate": certificate})  # fmt: skip
            try:
                server = socket.create_connection(self.upstream, timeout=HANDSHAKE_TIMEOUT)
                context = self.upstream_context
                if callable(context) and not isinstance(context, ssl.SSLContext):
                    context = context(certificate)
                if context is not None:
                    server = context.wrap_socket(server, server_hostname=self.upstream_server_name)
                link.server = server
            except OSError as error:
                self._log(link, "tcp.upstream_failed", attributes={"error": str(error)})
                link.client.close()
                return
            with self._lock:
                if self._stopped:
                    link.client.close()
                    server.close()
                    return
                self._links[link.id] = link
            self._log(link, "tcp.connected", attributes={"peer": f"{address[0]}:{address[1]}"})
            for sock in (link.client, link.server):
                sock.settimeout(None)
                sock.setblocking(False)
            self._loop(link)
        except Exception as error:
            self.journal.fail(error)
            self._close(link, "harness error")
        finally:
            link._wake_r.close()
            if not link.closed:  # never connected: _close() did not run
                link._wake_w.close()

    def _loop(self, link: _Link) -> None:
        assert link.server is not None
        selector = selectors.DefaultSelector()
        selector.register(link.client, selectors.EVENT_READ, "to_server")
        selector.register(link.server, selectors.EVENT_READ, "to_client")
        selector.register(link._wake_r, selectors.EVENT_READ, "wake")
        try:
            while not link.closed:
                try:
                    self._step(link, selector)
                except (OSError, ValueError):
                    if link.closed:  # closed by the test or the other side meanwhile
                        break
                    raise
        finally:
            selector.close()

    def _step(self, link: _Link, selector: selectors.BaseSelector) -> None:
        pending = [d for d in SENDERS if _pending(link.reader(d))]
        events = selector.select(0 if pending else 0.5)
        readable = set(pending)
        for key, mask in events:
            if key.data == "wake":
                try:
                    link._wake_r.recv(4096)
                except OSError:
                    pass
            elif mask & selectors.EVENT_READ:
                readable.add(key.data)
        for direction in readable:
            self._read(link, direction)
        self._advance(link)
        self._flush(link)
        if link.closed:
            return
        for direction in SENDERS:
            sock = link.writer(direction)
            writing = link.out[direction] and direction not in link.write_failed
            want = selectors.EVENT_READ | (selectors.EVENT_WRITE if writing else 0)
            reader_direction = "to_server" if sock is link.client else "to_client"
            selector.modify(sock, want, reader_direction)
        # MQTT never half-closes, so when one side closes, whatever could be
        # sent has been sent above, and held packets are dropped.
        for direction in list(link.eof):
            self._close(link, SENDERS[direction])
            return

    def _read(self, link: _Link, direction: str) -> None:
        sock = link.reader(direction)
        while not link.closed:
            try:
                data = sock.recv(65536)
            except (ssl.SSLWantReadError, ssl.SSLWantWriteError, BlockingIOError):
                return
            except OSError:
                link.eof.add(direction)
                return
            if not data:
                link.eof.add(direction)
                return
            decoder = link.decoders[direction]
            if decoder.broken:  # after an unreadable frame, pass the bytes on unread
                link.queues[direction].append((data, None))
                continue
            for packet in decoder.feed(data):
                self._received(link, direction, packet)

    def _received(self, link: _Link, direction: str, packet: Packet) -> None:
        link.counts[direction] += 1
        record = self._record_packet(link, direction, packet, packet.raw)
        held = None
        with self._lock:
            rule = next((r for r in self._rules if r.matches(packet, direction)), None)
            if rule is not None:
                rule.remaining -= 1
                held = Intercepted(self, link, direction, packet, record)
                link.held.append(held)
                self._log(link, "fault.mqtt_held", direction="outbound",
                          attributes={"packet": packet.type}, related_to=record.seq)  # fmt: skip
                rule.caught.append(held)
                self._lock.notify_all()
        link.queues[direction].append((packet.raw, held))

    def _record_packet(
        self, link: _Link, direction: str, packet: Packet, data: bytes, injected: bool = False
    ) -> Record:
        fields = dict(packet.fields)
        body = fields.pop("payload", None) if packet.type == "PUBLISH" else None
        if fields.get("password") is not None:
            fields["password"] = "[removed: password]"
        attributes: dict[str, Any] = {
            "packet": packet.type,
            "sender": SENDERS[direction] if not injected else ("server" if direction == "to_client" else "client"),
            "version": link.session.version,
            "fields": jsonable(fields),
            "violations": list(packet.violations),
            "size": len(data),
        }
        if injected:
            attributes["injected"] = True
        return self.journal.append(
            "message", "mqtt.packet", channel=self.name, connection_id=link.id,
            direction="inbound" if direction == "to_server" else "outbound",
            attributes=attributes, body=body,
        )  # fmt: skip

    def _advance(self, link: _Link) -> None:
        """Move packets that may go on into the send buffers, in order."""
        with self._lock:
            for direction, queue in link.queues.items():
                while queue:
                    data, held = queue[0]
                    if held is not None:
                        if held.decision is None:
                            break
                        _, data, target = held.decision
                        link.out[target] += data
                    else:
                        link.out[direction] += data
                    queue.popleft()

    def _flush(self, link: _Link) -> None:
        for direction in SENDERS:
            out = link.out[direction]
            sock = link.writer(direction)
            if direction in link.write_failed:
                out.clear()  # its receiver has gone
                continue
            while out and not link.closed:
                # After a TLS "want write", OpenSSL needs the same data again.
                chunk = link.inflight[direction] or bytes(out[:CHUNK])
                try:
                    sent = sock.send(chunk)
                except (ssl.SSLWantReadError, ssl.SSLWantWriteError, BlockingIOError):
                    link.inflight[direction] = chunk
                    return
                except OSError:
                    # The receiver has gone, but what it sent before may
                    # still be unread, such as a client's last packet sent
                    # as the server was still answering it: the reading
                    # side passes it on, then sees the end and closes.
                    link.write_failed.add(direction)
                    link.inflight[direction] = None
                    out.clear()
                    break
                link.inflight[direction] = None
                del out[:sent]

    def _close(self, link: _Link, closed_by: str) -> None:
        with self._lock:
            if link.closed:
                return
            link.closed = True
            self._links.pop(link.id, None)
            # Held packets go with the connection, whether or not the test has
            # taken them from their rule yet.
            for held in link.held:
                if held.decision is None:
                    held.decision = ("dropped", b"", held.direction)
        for sock in (link.client, link.server):
            if sock is None:
                continue
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            sock.close()
        link.wake()
        link._wake_w.close()
        self._log(link, "tcp.closed", attributes={
            "closed_by": closed_by, "packets_from_client": link.counts["to_server"],
            "packets_from_server": link.counts["to_client"]})  # fmt: skip


def _pending(sock: socket.socket | None) -> bool:
    """Whether a TLS socket holds decrypted data that select() can't see."""
    return isinstance(sock, ssl.SSLSocket) and sock.pending() > 0


def _is_packet(r: Record, type: str | None, sender: str | None, where: dict[str, Any] | None) -> bool:
    if r.type != "mqtt.packet":
        return False
    a = r.attributes
    if type and a["packet"] != type:
        return False
    if sender and a["sender"] != sender:
        return False
    return all(a["fields"].get(k) == v for k, v in (where or {}).items())
