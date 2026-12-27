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

A hostile peer (MQTT-16):
- `mutate(mutator, sender=, type=, seed=)` changes packets as they pass,
  with a mutator such as `flip_bits` or `any_mutation`. Each change is drawn
  from the seed and the packet's index, so `Mutation.replay()` gives the
  same bytes again. Each is recorded as `fault.mqtt_mutated`, with the
  bytes before and after.
- `pace(sender, chunk=, interval=)` passes a direction's bytes on a few at
  a time, and `stall(sender, after=)` stops them after so many bytes,
  holding the connection open. `fault.mqtt_paced` and `fault.mqtt_stalled`
  record them, `fault.mqtt_resumed` their end.
"""

from __future__ import annotations

import collections
import itertools
import random
import selectors
import socket
import ssl
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from .channel import DEFAULT_TIMEOUT, Channel, Codec, Compare, Differences, closest, decoded, differences
from .http_server import describe_certificate
from .journal import ExpectationFailed, HarnessError, Journal, Record, format_timeline
from .mqtt_codec import MAX_REMAINING_LENGTH, V311, Decoder, Packet, Session, encode, encode_varint
from .tcp_proxy import connect, listen, send_at_once
from .tls_hello import peek_client_hello

__all__ = [
    "Intercepted",
    "MqttPacket",
    "MqttProxy",
    "Mutation",
    "Mutator",
    "Pacing",
    "Rule",
    "any_mutation",
    "any_of",
    "corrupt_length",
    "drop",
    "flip_bits",
    "insert_bytes",
    "repeat",
    "truncate",
]

HANDSHAKE_TIMEOUT = 10.0
CHUNK = 16384
SENDERS = {"to_server": "client", "to_client": "server"}
DIRECTION_OF = {"client": "to_server", "server": "to_client"}
MAX_RECORDED_BYTES = 4096  # of a mutated packet, before and after

Mutator = Callable[[bytes, random.Random], "bytes | None"]
"""Changes a packet for MqttProxy.mutate(): takes its bytes and a random
source, and returns the bytes to send instead, or None to send nothing. It
must draw from that source only, so that a seed gives the same bytes again."""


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
        """The packet's type, such as "CONNECT" or "PUBLISH"."""
        return self.record.attributes["packet"]

    @property
    def sender(self) -> str:
        """Who sent it: "client" (the DUT) or "server" (the broker)."""
        return self.record.attributes["sender"]

    @property
    def fields(self) -> dict[str, Any]:
        """The packet's fields, as JSON values. A PUBLISH packet's payload is
        not among them: see `payload`."""
        return self.record.attributes["fields"]

    @property
    def violations(self) -> list[str]:
        """What in the packet breaks the MQTT specification, one text each. Empty
        if nothing does."""
        return self.record.attributes["violations"]

    @property
    def payload(self) -> bytes:
        """A PUBLISH packet's payload, with secrets removed. Empty for other types."""
        return self.record.body or b""

    def decode(self, codec: Codec) -> Any:
        """A PUBLISH packet's payload in the codec's format."""
        return decoded(self.payload, codec, f"the {self.type} packet's payload")

    def __getitem__(self, key: str) -> Any:
        return self.fields[key]


class Intercepted:
    """A packet the proxy holds until the test decides what happens to it."""

    def __init__(self, proxy: MqttProxy, link: _Link, direction: str, packet: Packet, record: Record):
        self._proxy, self._link, self._direction = proxy, link, direction
        self.packet = packet
        """The packet as received. For replace(), make a new one."""
        self.record = record
        """The packet's journal entry, `mqtt.packet`."""
        self._decision: tuple[str, bytes, str] | None = None  # (action, bytes, direction)

    @property
    def fields(self) -> dict[str, Any]:
        """The packet's fields as received, with a PUBLISH packet's payload."""
        return self.packet.fields

    def forward(self) -> Record:
        """Send the packet on, as received."""
        return self._decide("released", self.packet.raw, self._direction)

    def drop(self) -> Record:
        """Never send the packet."""
        return self._decide("dropped", b"", self._direction)

    def replace(self, packet: Packet) -> Record:
        """Send `packet` on instead."""
        return self._decide("replaced", b"", self._direction, packet)

    def answer(self, packet: Packet) -> Record:
        """Send `packet` back to the sender, and don't send this one on. For
        example, answer a CONNECT with a refusing CONNACK."""
        other = "to_client" if self._direction == "to_server" else "to_server"
        return self._decide("answered", b"", other, packet)

    def _decide(self, action: str, data: bytes, direction: str, packet: Packet | None = None) -> Record:
        with self._proxy._lock:
            if self._decision is not None:
                raise HarnessError(f"packet #{self.record.seq} has already been {self._decision[0]}")
            record = self._proxy.journal.append(
                "lifecycle", f"fault.mqtt_{action}", channel=self._proxy.name,
                connection_id=self._link.id, direction="outbound",
                attributes={"packet": self.packet.type}, related_to=self.record.seq,
            )  # fmt: skip
            if packet is not None:
                data = encode(packet, self._link.session.version or V311)
                self._proxy._record_packet(self._link, direction, packet, data, injected=True)
            self._decision = (action, data, direction)
        self._link.wake()
        return record


# --- Mutators: functions from a packet's bytes and a random source to the
# bytes to send instead, or None to send nothing. Each keeps the packet's
# framing unless its name says otherwise.


def _split(data: bytes) -> tuple[int, bytes]:
    """The first byte and the body of one whole packet."""
    i = 1
    while i < len(data) and data[i] & 0x80:
        i += 1
    return data[0], data[i + 1 :]


def _frame(first: int, body: bytes) -> bytes:
    return bytes([first]) + encode_varint(len(body)) + body


def flip_bits(data: bytes, rng: random.Random) -> bytes:
    """Flip one to four bits of the body, or of the flags if there is none."""
    first, body = _split(data)
    if not body:
        return _frame(first ^ (1 << rng.randrange(4)), body)
    out = bytearray(body)
    for _ in range(rng.randint(1, 4)):
        out[rng.randrange(len(out))] ^= 1 << rng.randrange(8)
    return _frame(first, bytes(out))


def truncate(data: bytes, rng: random.Random) -> bytes:
    """Cut the body short, with a remaining length that says so."""
    first, body = _split(data)
    return _frame(first, body[: rng.randrange(len(body))] if body else body)


def insert_bytes(data: bytes, rng: random.Random) -> bytes:
    """Insert one to sixteen random bytes into the body."""
    first, body = _split(data)
    at = rng.randint(0, len(body))
    return _frame(first, body[:at] + rng.randbytes(rng.randint(1, 16)) + body[at:])


def corrupt_length(data: bytes, rng: random.Random) -> bytes:
    """Give the body a wrong remaining length, so the stream's framing
    breaks: too long, too short, the largest MQTT allows, or five bytes long,
    which MQTT forbids."""
    first, body = _split(data)
    choices = [len(body) + rng.randint(1, 64), MAX_REMAINING_LENGTH, -1]
    if body:
        choices.append(rng.randrange(len(body)))
    length = rng.choice(choices)
    header = b"\xff\xff\xff\xff\x7f" if length < 0 else encode_varint(length)
    return bytes([first]) + header + body


def repeat(data: bytes, rng: random.Random) -> bytes:
    """Send the packet twice."""
    return data + data


def drop(data: bytes, rng: random.Random) -> None:
    """Send nothing."""
    return None


def any_of(*mutators: Mutator) -> Mutator:
    """A mutator that picks one of `mutators` for each packet."""

    def mutator(data: bytes, rng: random.Random) -> bytes | None:
        return rng.choice(mutators)(data, rng)

    mutator.__name__ = "any_of(" + ", ".join(m.__name__ for m in mutators) + ")"
    return mutator


any_mutation = any_of(flip_bits, truncate, insert_bytes, corrupt_length, repeat)
"""Any of the mutators that send something, chosen for each packet."""


def _random(seed: int | str, index: int) -> random.Random:
    return random.Random(f"{seed}:{index}")


def _hex(data: bytes | None) -> str | None:
    return None if data is None else data[:MAX_RECORDED_BYTES].hex()


class Mutation:
    """Packets to change as they pass. Returned by MqttProxy.mutate()."""

    def __init__(
        self, proxy: MqttProxy, mutator: Mutator, type: str | None, sender: str, where: Any,
        count: int | None, rate: float, seed: int | str,
    ):  # fmt: skip
        self._proxy, self._mutator, self._type, self._sender, self._where = proxy, mutator, type, sender, where
        self._remaining, self._rate, self.seed = count, rate, seed
        self._index = 0  # how many packets have matched so far
        self.records: list[Record] = []
        """The changes made so far, as `fault.mqtt_mutated` records."""

    def _matches(self, packet: Packet, direction: str) -> bool:
        if self._remaining is not None and self._remaining <= 0:
            return False
        if SENDERS[direction] != self._sender or packet.type == "MALFORMED":
            return False
        if self._type is not None and packet.type != self._type:
            return False
        if callable(self._where):
            return bool(self._where(packet))
        return all(packet.fields.get(k) == v for k, v in (self._where or {}).items())

    def replay(self, data: bytes, index: int) -> bytes | None:
        """What this mutation sent, or would send, for the packet `data` at
        `index`: the same bytes each time, for the same seed."""
        rng = _random(self.seed, index)
        if rng.random() >= self._rate:
            return data
        return self._mutator(data, rng)

    def cancel(self) -> None:
        """Change no more packets."""
        self._remaining = 0

    def _apply(self, link: _Link, packet: Packet, record: Record) -> bytes | None:
        """The bytes to send for `packet`. Called with the proxy's lock held."""
        index = self._index
        self._index += 1
        data = self.replay(packet.raw, index)
        if data == packet.raw:
            return data
        if self._remaining is not None:
            self._remaining -= 1
        self.records.append(self._proxy.journal.append(
            "lifecycle", "fault.mqtt_mutated", channel=self._proxy.name, connection_id=link.id,
            direction="outbound", related_to=record.seq,
            attributes={"packet": packet.type, "sender": self._sender, "mutator": self._mutator.__name__,
                        "seed": self.seed, "index": index, "size": len(packet.raw),
                        "mutated_size": None if data is None else len(data),
                        "original": _hex(packet.raw), "mutated": _hex(data)},
        ))  # fmt: skip
        return data


class Pacing:
    """A direction's bytes slowed or stopped. Returned by MqttProxy.pace() and
    MqttProxy.stall(). It holds for every connection, until cancelled."""

    def __init__(self, proxy: MqttProxy, sender: str, chunk: int | None, interval: float, after: int | None):
        if sender not in DIRECTION_OF:
            raise ValueError("sender must be 'client' or 'server'")
        self._proxy, self._sender, self._direction = proxy, sender, DIRECTION_OF[sender]
        self._chunk, self._interval, self._after = chunk, interval, after
        self._sent: dict[str, int] = {}  # bytes passed on, by connection
        self._due: dict[str, float] = {}  # when the next chunk may go, by connection

    def cancel(self) -> None:
        """Let the bytes flow freely again."""
        with self._proxy._lock:
            if self._proxy._pacing.get(self._direction) is not self:
                return
            del self._proxy._pacing[self._direction]
            links = list(self._proxy._links.values())
        self._proxy.journal.append(
            "lifecycle", "fault.mqtt_resumed", channel=self._proxy.name, direction="outbound",
            attributes={"sender": self._sender},
        )  # fmt: skip
        for link in links:
            link.wake()

    def _allowance(self, link: _Link) -> tuple[int, float | None]:
        """How many bytes may go now, and if none, how long until some may
        (None: not until cancelled)."""
        limit = CHUNK
        if self._after is not None:
            limit = min(limit, max(0, self._after - self._sent.get(link.id, 0)))
            if limit == 0:
                return 0, None
        if self._chunk is not None:
            wait = self._due.get(link.id, 0.0) - time.monotonic()
            if wait > 0:
                return 0, wait
            limit = min(limit, self._chunk)
        return limit, None

    def _passed(self, link: _Link, sent: int) -> None:
        self._sent[link.id] = self._sent.get(link.id, 0) + sent
        if self._chunk is not None:
            self._due[link.id] = time.monotonic() + self._interval


class Rule:
    """Which packets to intercept. Returned by MqttProxy.intercept()."""

    def __init__(self, proxy: MqttProxy, type: str, sender: str | None, where: Any, count: int):
        self._proxy, self._type, self._sender, self._where = proxy, type, sender, where
        self._remaining = count
        self._after = proxy.journal.last_seq
        self._caught: collections.deque[Intercepted] = collections.deque()

    def _matches(self, packet: Packet, direction: str) -> bool:
        if self._remaining <= 0 or packet.type != self._type:
            return False
        if self._sender and SENDERS[direction] != self._sender:
            return False
        if callable(self._where):
            return bool(self._where(packet))
        return all(packet.fields.get(k) == v for k, v in (self._where or {}).items())

    def wait(self, timeout: float = DEFAULT_TIMEOUT) -> Intercepted:
        """Return the next packet this rule caught, waiting if needed."""
        what = f"an intercepted {self._type}"
        began = time.monotonic()
        with self._proxy._lock:
            if not self._proxy._lock.wait_for(lambda: self._caught, timeout):
                self._proxy._result(False, what, None)
                near = "" if callable(self._where) else closest(
                    self._proxy.journal,
                    [r for r in self._proxy.journal.records(self._proxy._start) if r.channel == self._proxy.name],
                    _compare_packet(self._type, self._sender, self._where),
                    after=self._after, began=began, before="it matches, but passed before intercept() was called",
                    late=None,
                )  # fmt: skip
                raise ExpectationFailed(
                    f"{self._proxy.name}: no {self._type} to intercept within {timeout:g} s{near}\n"
                    f"Latest records:\n{format_timeline(self._proxy.journal.records()[-20:])}"
                )
            caught = self._caught.popleft()
        self._proxy._result(True, what, caught.record)
        return caught

    def cancel(self) -> None:
        """Intercept no more packets. Those already caught stay held until the
        test decides what happens to them."""
        self._remaining = 0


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
    """An MQTT proxy to the broker at `upstream_host` and `upstream_port`,
    which records every packet, and can hold, change and answer them.

    It listens from when it is created until close(). Point the DUT at its
    `host` and `port`: with `port=0` it chooses a free one. Without
    `server_context` the DUT's side is plain TCP, and without
    `upstream_context` the broker's side is."""

    can_send = True
    can_receive = True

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
        self._upstream = (upstream_host, upstream_port)
        self.upstream_server_name = upstream_server_name or upstream_host
        self.server_context = server_context
        self.upstream_context = upstream_context
        self._listener = listen(host, port, self._upstream)
        self.host, self.port = self._listener.getsockname()[:2]
        """Where it listens. With `port=0`, `port` is the free one it was given."""
        self._lock = threading.Condition()
        self._links: dict[str, _Link] = {}
        self._rules: list[Rule] = []
        self._mutations: list[Mutation] = []
        self._pacing: dict[str, Pacing] = {}  # by direction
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
        record = self._next(
            f"packet:{type}:{sender}", what, lambda r: _is_packet(r, type, sender, where), timeout,
            _compare_packet(type, sender, where),
        )  # fmt: skip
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

    def mutate(
        self, mutator: Mutator = any_mutation, *, sender: str = "server", type: str | None = None,
        where: Any = None, count: int | None = None, rate: float = 1.0, seed: int | str = 0,
    ) -> Mutation:  # fmt: skip
        """Change the packets this sender sends, of this type or of any, as
        they pass: each with probability `rate`, at most `count` of them.

        `mutator` takes a packet's bytes and a random.Random, and returns the
        bytes to send instead, or None to send nothing: one of this module's
        mutators, or the test's own. The random source is drawn from `seed`
        and the packet's index, so a run with the same seed and the same
        packets sends the same bytes. A packet a test intercepts isn't
        mutated.
        """
        if sender not in DIRECTION_OF:
            raise ValueError("sender must be 'client' or 'server'")
        if not 0.0 <= rate <= 1.0:
            raise ValueError("rate must be between 0 and 1")
        mutation = Mutation(self, mutator, type, sender, where, count, rate, seed)
        with self._lock:
            self._mutations.append(mutation)
        self.journal.append(
            "lifecycle", "fault.mqtt_mutating", channel=self.name, direction="outbound",
            attributes={"packet": type, "sender": sender, "mutator": mutator.__name__, "seed": seed,
                        "rate": rate, "count": count},
        )  # fmt: skip
        return mutation

    def pace(self, sender: str = "server", *, chunk: int = 1, interval: float = 0.05) -> Pacing:
        """Pass on this sender's bytes `chunk` at a time, one chunk each
        `interval` seconds, on every connection, until cancelled."""
        if chunk < 1 or interval < 0:
            raise ValueError("chunk must be at least 1, and interval not negative")
        return self._set_pacing(Pacing(self, sender, chunk, interval, None), "fault.mqtt_paced",
                                {"chunk": chunk, "interval": interval})  # fmt: skip

    def stall(self, sender: str = "server", *, after: int = 0) -> Pacing:
        """Stop passing on this sender's bytes after `after` more of them on
        each connection, keeping the connections open, until cancelled.
        What the sender sends meanwhile waits in the proxy."""
        if after < 0:
            raise ValueError("after must not be negative")
        return self._set_pacing(Pacing(self, sender, None, 0.0, after), "fault.mqtt_stalled", {"after": after})

    def _set_pacing(self, pacing: Pacing, type: str, attributes: dict[str, Any]) -> Pacing:
        with self._lock:
            self._pacing[pacing._direction] = pacing  # replaces any earlier one
            links = list(self._links.values())
        self.journal.append("lifecycle", type, channel=self.name, direction="outbound",
                            attributes={"sender": pacing._sender, **attributes})  # fmt: skip
        for link in links:
            link.wake()
        return pacing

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
        """Close all connections, and stop listening."""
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
                send_at_once(sock)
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
                server = connect(self._upstream, timeout=HANDSHAKE_TIMEOUT)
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
            try:
                for sock in (link.client, link.server):
                    sock.setblocking(False)
                self._loop(link)
            except (OSError, ValueError):
                if not link.closed:  # else by the test or the other side, since it was registered
                    raise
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
        try:
            selector.register(link.client, selectors.EVENT_READ, "to_server")
            selector.register(link.server, selectors.EVENT_READ, "to_client")
            selector.register(link._wake_r, selectors.EVENT_READ, "wake")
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
        timeout = 0.0 if pending else 0.5
        for direction in SENDERS:
            if link.out[direction]:
                _, wait = self._allowance(link, direction)
                timeout = min(timeout, wait if wait is not None else timeout)
        events = selector.select(timeout)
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
            writing = (
                link.out[direction]
                and direction not in link.write_failed
                and (link.inflight[direction] is not None or self._allowance(link, direction)[0] > 0)
            )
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
            rule = next((r for r in self._rules if r._matches(packet, direction)), None)
            if rule is not None:
                rule._remaining -= 1
                held = Intercepted(self, link, direction, packet, record)
                link.held.append(held)
                self._log(link, "fault.mqtt_held", direction="outbound",
                          attributes={"packet": packet.type}, related_to=record.seq)  # fmt: skip
                rule._caught.append(held)
                self._lock.notify_all()
            data: bytes | None = packet.raw
            if held is None:
                mutation = next((m for m in self._mutations if m._matches(packet, direction)), None)
                if mutation is not None:
                    data = mutation._apply(link, packet, record)
        if data is not None:
            link.queues[direction].append((data, held))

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
                        if held._decision is None:
                            break
                        _, data, target = held._decision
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
                chunk = link.inflight[direction]
                if chunk is None:
                    limit, _ = self._allowance(link, direction)
                    if limit == 0:
                        break  # paced or stalled
                    chunk = bytes(out[:limit])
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
                pacing = self._pacing.get(direction)
                if pacing is not None:
                    pacing._passed(link, sent)

    def _allowance(self, link: _Link, direction: str) -> tuple[int, float | None]:
        pacing = self._pacing.get(direction)
        return (CHUNK, None) if pacing is None else pacing._allowance(link)

    def _close(self, link: _Link, closed_by: str) -> None:
        with self._lock:
            if link.closed:
                return
            link.closed = True
            self._links.pop(link.id, None)
            # Held packets go with the connection, whether or not the test has
            # taken them from their rule yet.
            for held in link.held:
                if held._decision is None:
                    held._decision = ("dropped", b"", held._direction)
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


def _compare_packet(type: str, sender: str | None, where: dict[str, Any] | None) -> Compare:
    """Close: a packet of this type, from the other side or with other fields."""

    def compare(r: Record) -> Differences | None:
        if r.type != "mqtt.packet" or r.attributes["packet"] != type:
            return None
        differing = differences(where or {}, r.attributes["fields"])
        return differing | (differences({"sender": sender}, r.attributes) if sender else {})

    return compare


def _is_packet(r: Record, type: str | None, sender: str | None, where: dict[str, Any] | None) -> bool:
    if r.type != "mqtt.packet":
        return False
    a = r.attributes
    if type and a["packet"] != type:
        return False
    if sender and a["sender"] != sender:
        return False
    return all(a["fields"].get(k) == v for k, v in (where or {}).items())
