"""MQTT 3.1.1 and 5.0 packets: decoding and encoding, without any I/O.

A test harness needs a different codec from a client or a broker:

- Decoding is permissive. A packet that breaks the specification is still
  decoded as far as possible, and each problem is listed in its
  `violations`, so a test can check the DUT's protocol use instead of losing
  the packet. Only a broken frame (a remaining length that can't be read)
  stops a stream.
- Encoding takes any fields, including invalid ones, so tests can send
  packets that a correct peer would never send. `flags`, `body` and
  `remaining_length` override the encoded parts of a packet.

Fields use the specification's names in snake case. Properties (5.0) are a
dictionary from name to value. `user_property` and `subscription_identifier`
can repeat, so their values are lists.

    decoder = Decoder(Session())
    for packet in decoder.feed(data):
        print(packet.type, packet.fields, packet.violations)

    encode(Packet("CONNACK", {"session_present": False, "reason_code": 0}), version=5)

MQTT 3.1 (protocol level 3) is decoded as 3.1.1. Architecture decision:
docs/architecture.md, section 5.1.
"""

from __future__ import annotations

import struct
from dataclasses import dataclass, field
from typing import Any

__all__ = ["Packet"]

V311, V5 = 4, 5
MAX_REMAINING_LENGTH = 268_435_455

TYPES = {
    1: "CONNECT", 2: "CONNACK", 3: "PUBLISH", 4: "PUBACK", 5: "PUBREC", 6: "PUBREL",
    7: "PUBCOMP", 8: "SUBSCRIBE", 9: "SUBACK", 10: "UNSUBSCRIBE", 11: "UNSUBACK",
    12: "PINGREQ", 13: "PINGRESP", 14: "DISCONNECT", 15: "AUTH",
}  # fmt: skip
NUMBERS = {name: number for number, name in TYPES.items()}
# The fixed header flags that every packet type except PUBLISH must have.
FIXED_FLAGS = {name: 0b0010 if name in ("PUBREL", "SUBSCRIBE", "UNSUBSCRIBE") else 0 for name in NUMBERS}
ACKS = ("PUBACK", "PUBREC", "PUBREL", "PUBCOMP")

# Property identifier: (name, data type, where it may appear). "WILL" means
# the will properties in CONNECT.
_ACK_LIKE = {"CONNACK", "PUBACK", "PUBREC", "PUBREL", "PUBCOMP", "SUBACK", "UNSUBACK",
             "DISCONNECT", "AUTH"}  # fmt: skip
_ALL = set(NUMBERS) | {"WILL"}
PROPERTIES: dict[int, tuple[str, str, set[str]]] = {
    0x01: ("payload_format_indicator", "byte", {"PUBLISH", "WILL"}),
    0x02: ("message_expiry_interval", "u32", {"PUBLISH", "WILL"}),
    0x03: ("content_type", "string", {"PUBLISH", "WILL"}),
    0x08: ("response_topic", "string", {"PUBLISH", "WILL"}),
    0x09: ("correlation_data", "binary", {"PUBLISH", "WILL"}),
    0x0B: ("subscription_identifier", "varint", {"PUBLISH", "SUBSCRIBE"}),
    0x11: ("session_expiry_interval", "u32", {"CONNECT", "CONNACK", "DISCONNECT"}),
    0x12: ("assigned_client_identifier", "string", {"CONNACK"}),
    0x13: ("server_keep_alive", "u16", {"CONNACK"}),
    0x15: ("authentication_method", "string", {"CONNECT", "CONNACK", "AUTH"}),
    0x16: ("authentication_data", "binary", {"CONNECT", "CONNACK", "AUTH"}),
    0x17: ("request_problem_information", "byte", {"CONNECT"}),
    0x18: ("will_delay_interval", "u32", {"WILL"}),
    0x19: ("request_response_information", "byte", {"CONNECT"}),
    0x1A: ("response_information", "string", {"CONNACK"}),
    0x1C: ("server_reference", "string", {"CONNACK", "DISCONNECT"}),
    0x1F: ("reason_string", "string", _ACK_LIKE),
    0x21: ("receive_maximum", "u16", {"CONNECT", "CONNACK"}),
    0x22: ("topic_alias_maximum", "u16", {"CONNECT", "CONNACK"}),
    0x23: ("topic_alias", "u16", {"PUBLISH"}),
    0x24: ("maximum_qos", "byte", {"CONNACK"}),
    0x25: ("retain_available", "byte", {"CONNACK"}),
    0x26: ("user_property", "pair", _ALL),
    0x27: ("maximum_packet_size", "u32", {"CONNECT", "CONNACK"}),
    0x28: ("wildcard_subscription_available", "byte", {"CONNACK"}),
    0x29: ("subscription_identifier_available", "byte", {"CONNACK"}),
    0x2A: ("shared_subscription_available", "byte", {"CONNACK"}),
}
PROPERTY_IDS = {name: (number, kind) for number, (name, kind, _) in PROPERTIES.items()}
REPEATABLE = {"user_property", "subscription_identifier"}

REASONS_V5 = {
    0x00: "Success", 0x01: "Granted QoS 1", 0x02: "Granted QoS 2",
    0x04: "Disconnect with Will Message", 0x10: "No matching subscribers",
    0x11: "No subscription existed", 0x18: "Continue authentication", 0x19: "Re-authenticate",
    0x80: "Unspecified error", 0x81: "Malformed Packet", 0x82: "Protocol Error",
    0x83: "Implementation specific error", 0x84: "Unsupported Protocol Version",
    0x85: "Client Identifier not valid", 0x86: "Bad User Name or Password",
    0x87: "Not authorized", 0x88: "Server unavailable", 0x89: "Server busy", 0x8A: "Banned",
    0x8B: "Server shutting down", 0x8C: "Bad authentication method",
    0x8D: "Keep Alive timeout", 0x8E: "Session taken over", 0x8F: "Topic Filter invalid",
    0x90: "Topic Name invalid", 0x91: "Packet Identifier in use",
    0x92: "Packet Identifier not found", 0x93: "Receive Maximum exceeded",
    0x94: "Topic Alias invalid", 0x95: "Packet too large", 0x96: "Message rate too high",
    0x97: "Quota exceeded", 0x98: "Administrative action", 0x99: "Payload format invalid",
    0x9A: "Retain not supported", 0x9B: "QoS not supported", 0x9C: "Use another server",
    0x9D: "Server moved", 0x9E: "Shared Subscriptions not supported",
    0x9F: "Connection rate exceeded", 0xA0: "Maximum connect time",
    0xA1: "Subscription Identifiers not supported",
    0xA2: "Wildcard Subscriptions not supported",
}  # fmt: skip
CONNACK_V311 = {
    0: "Connection Accepted", 1: "Unacceptable protocol version", 2: "Identifier rejected",
    3: "Server unavailable", 4: "Bad user name or password", 5: "Not authorized",
}  # fmt: skip
SUBACK_V311 = {0: "Granted QoS 0", 1: "Granted QoS 1", 2: "Granted QoS 2", 0x80: "Failure"}


def reason_name(packet_type: str, code: int, version: int = V5) -> str:
    """The specification's name for a reason or return code."""
    if version < V5:
        table = CONNACK_V311 if packet_type == "CONNACK" else SUBACK_V311
        return table.get(code, f"unknown code 0x{code:02X}")
    if code == 0 and packet_type == "DISCONNECT":
        return "Normal disconnection"
    if code == 0 and packet_type == "SUBACK":
        return "Granted QoS 0"
    return REASONS_V5.get(code, f"unknown code 0x{code:02X}")


@dataclass
class Packet:
    """One MQTT control packet.

    When decoding, `flags` is the fixed header's low four bits as received,
    `raw` is the whole packet, and `violations` lists what breaks the
    specification. When encoding, `flags`, `body` and `remaining_length`
    replace the parts the encoder would build from `fields`.
    """

    type: str
    fields: dict[str, Any] = field(default_factory=dict)
    flags: int | None = None
    violations: list[str] = field(default_factory=list)
    raw: bytes = b""
    body: bytes | None = None
    remaining_length: int | None = None

    def __getitem__(self, key: str) -> Any:
        return self.fields[key]

    def get(self, key: str, default: Any = None) -> Any:
        """Return the field `key`, or `default` if the packet has none."""
        return self.fields.get(key, default)


@dataclass
class Session:
    """What both directions of one connection share: the protocol version,
    which the client's CONNECT sets."""

    version: int | None = None


# --- Decoding -----------------------------------------------------------------


class _Truncated(Exception):
    pass


class _Reader:
    def __init__(self, data: bytes, violations: list[str]):
        self.data, self.pos, self.violations = data, 0, violations

    def left(self) -> int:
        return len(self.data) - self.pos

    def take(self, n: int, what: str) -> bytes:
        if self.pos + n > len(self.data):
            raise _Truncated(what)
        chunk = self.data[self.pos : self.pos + n]
        self.pos += n
        return chunk

    def u8(self, what: str) -> int:
        return self.take(1, what)[0]

    def u16(self, what: str) -> int:
        return int.from_bytes(self.take(2, what), "big")

    def u32(self, what: str) -> int:
        return int.from_bytes(self.take(4, what), "big")

    def varint(self, what: str) -> int:
        value, shift = 0, 0
        for i in range(4):
            byte = self.u8(what)
            value |= (byte & 0x7F) << shift
            if not byte & 0x80:
                if i and byte == 0:
                    self.violations.append(f"{what}: variable byte integer is not minimal")
                return value
            shift += 7
        self.violations.append(f"{what}: variable byte integer is longer than 4 bytes")
        return value

    def binary(self, what: str) -> bytes:
        return self.take(self.u16(what), what)

    def string(self, what: str) -> str:
        data = self.binary(what)
        try:
            text = data.decode("utf-8")
        except UnicodeDecodeError:
            self.violations.append(f"{what}: not valid UTF-8")
            return data.decode("utf-8", "replace")
        if "\x00" in text:
            self.violations.append(f"{what}: contains U+0000")
        return text

    def rest(self) -> bytes:
        chunk = self.data[self.pos :]
        self.pos = len(self.data)
        return chunk


def _properties(r: _Reader, where: str) -> dict[str, Any]:
    length = r.varint(f"{where} property length")
    block = _Reader(r.take(length, f"{where} properties"), r.violations)
    found: dict[str, Any] = {}
    while block.left():
        number = block.varint("property identifier")
        if number not in PROPERTIES:
            r.violations.append(f"unknown property 0x{number:02X} in {where}; the rest of its properties are skipped")
            break
        name, kind, allowed = PROPERTIES[number]
        if where not in allowed:
            r.violations.append(f"property {name} is not allowed in {where}")
        value: Any
        if kind == "byte":
            value = block.u8(name)
        elif kind == "u16":
            value = block.u16(name)
        elif kind == "u32":
            value = block.u32(name)
        elif kind == "varint":
            value = block.varint(name)
        elif kind == "string":
            value = block.string(name)
        elif kind == "binary":
            value = block.binary(name)
        else:
            value = [block.string(f"{name} key"), block.string(f"{name} value")]
        if name in REPEATABLE:
            found.setdefault(name, []).append(value)
        elif name in found:
            r.violations.append(f"property {name} appears more than once in {where}")
        else:
            found[name] = value
    return found


def _topic_name(topic: str, violations: list[str]) -> None:
    if "+" in topic or "#" in topic:
        violations.append(f"topic name {topic!r} contains a wildcard")


def _topic_filter(topic: str, violations: list[str]) -> None:
    if not topic:
        violations.append("empty topic filter")
    levels = topic.split("/")
    for i, level in enumerate(levels):
        if ("#" in level and (level != "#" or i != len(levels) - 1)) or ("+" in level and level != "+"):
            violations.append(f"topic filter {topic!r} uses a wildcard wrongly")
            return


def _decode_body(kind: str, flags: int, r: _Reader, session: Session) -> dict[str, Any]:
    v = r.violations
    version = session.version or V311
    f: dict[str, Any] = {}

    if kind == "CONNECT":
        f["protocol_name"] = r.string("protocol name")
        f["protocol_level"] = level = r.u8("protocol level")
        known = {("MQTT", 4), ("MQTT", 5), ("MQIsdp", 3)}
        if (f["protocol_name"], level) not in known:
            v.append(f"unknown protocol {f['protocol_name']!r} level {level}")
        version = session.version = V5 if level >= 5 else V311
        connect_flags = r.u8("connect flags")
        if connect_flags & 0x01:
            v.append("connect flags: reserved bit 0 is set")
        f["clean_start"] = bool(connect_flags & 0x02)
        has_will, will_qos = bool(connect_flags & 0x04), (connect_flags >> 3) & 0x03
        will_retain = bool(connect_flags & 0x20)
        has_password, has_username = bool(connect_flags & 0x40), bool(connect_flags & 0x80)
        if will_qos == 3:
            v.append("connect flags: will QoS is 3")
        if not has_will and (will_qos or will_retain):
            v.append("connect flags: will QoS or retain set without a will")
        if version < V5 and has_password and not has_username:
            v.append("connect flags: password without a user name (3.1.1)")
        f["keep_alive"] = r.u16("keep alive")
        if version >= V5:
            f["properties"] = _properties(r, "CONNECT")
        f["client_id"] = r.string("client identifier")
        if version < V5 and not f["client_id"] and not f["clean_start"]:
            v.append("empty client identifier without a clean session (3.1.1)")
        f["will"] = None
        if has_will:
            will: dict[str, Any] = {"qos": will_qos, "retain": will_retain}
            if version >= V5:
                will["properties"] = _properties(r, "WILL")
            will["topic"] = r.string("will topic")
            _topic_name(will["topic"], v)
            will["payload"] = r.binary("will payload")
            f["will"] = will
        f["username"] = r.string("user name") if has_username else None
        f["password"] = r.binary("password") if has_password else None

    elif kind == "CONNACK":
        ack_flags = r.u8("acknowledge flags")
        if ack_flags & 0xFE:
            v.append("acknowledge flags: reserved bits are set")
        f["session_present"] = bool(ack_flags & 0x01)
        f["reason_code"] = r.u8("reason code")
        if version >= V5:
            f["properties"] = _properties(r, "CONNACK")
            if f["reason_code"] not in REASONS_V5:
                v.append(f"unknown reason code 0x{f['reason_code']:02X}")
        elif f["reason_code"] not in CONNACK_V311:
            v.append(f"unknown return code {f['reason_code']}")
        if f["reason_code"] and f["session_present"]:
            v.append("session present with a refused connection")

    elif kind == "PUBLISH":
        f["dup"], f["qos"], f["retain"] = bool(flags & 0x08), (flags >> 1) & 0x03, bool(flags & 0x01)
        if f["qos"] == 3:
            v.append("PUBLISH with QoS 3")
        if f["qos"] == 0 and f["dup"]:
            v.append("PUBLISH with QoS 0 and DUP set")
        f["topic"] = r.string("topic name")
        _topic_name(f["topic"], v)
        f["packet_id"] = r.u16("packet identifier") if f["qos"] else None
        if f["packet_id"] == 0:
            v.append("packet identifier 0")
        if version >= V5:
            f["properties"] = _properties(r, "PUBLISH")
            if not f["topic"] and "topic_alias" not in f["properties"]:
                v.append("empty topic name without a topic alias")
        elif not f["topic"]:
            v.append("empty topic name")
        f["payload"] = r.rest()

    elif kind in ACKS:
        f["packet_id"] = r.u16("packet identifier")
        if f["packet_id"] == 0:
            v.append("packet identifier 0")
        if version >= V5:
            f["reason_code"] = r.u8("reason code") if r.left() else 0
            f["properties"] = _properties(r, kind) if r.left() else {}
            if f["reason_code"] not in REASONS_V5:
                v.append(f"unknown reason code 0x{f['reason_code']:02X}")

    elif kind in ("SUBSCRIBE", "UNSUBSCRIBE"):
        f["packet_id"] = r.u16("packet identifier")
        if f["packet_id"] == 0:
            v.append("packet identifier 0")
        if version >= V5:
            f["properties"] = _properties(r, kind)
        items: list[Any] = []
        while r.left():
            topic = r.string("topic filter")
            _topic_filter(topic, v)
            if kind == "UNSUBSCRIBE":
                items.append(topic)
                continue
            options = r.u8("subscription options")
            item = {"topic_filter": topic, "qos": options & 0x03}
            if item["qos"] == 3:
                v.append(f"subscription {topic!r} with QoS 3")
            if version >= V5:
                item.update(no_local=bool(options & 0x04), retain_as_published=bool(options & 0x08),
                            retain_handling=(options >> 4) & 0x03)  # fmt: skip
                if item["retain_handling"] == 3:
                    v.append(f"subscription {topic!r} with retain handling 3")
                if options & 0xC0:
                    v.append(f"subscription {topic!r}: reserved option bits are set")
            elif options & 0xFC:
                v.append(f"subscription {topic!r}: reserved option bits are set (3.1.1)")
            items.append(item)
        if not items:
            v.append(f"{kind} without any topic filter")
        f["subscriptions" if kind == "SUBSCRIBE" else "topic_filters"] = items

    elif kind in ("SUBACK", "UNSUBACK"):
        f["packet_id"] = r.u16("packet identifier")
        if version >= V5:
            f["properties"] = _properties(r, kind)
        if kind == "SUBACK" or version >= V5:
            f["reason_codes"] = list(r.rest())
            valid = SUBACK_V311 if version < V5 else REASONS_V5
            for code in f["reason_codes"]:
                if code not in valid:
                    v.append(f"unknown reason code 0x{code:02X}")
            if not f["reason_codes"]:
                v.append(f"{kind} without any reason code")

    elif kind in ("DISCONNECT", "AUTH"):
        if kind == "AUTH" and version < V5:
            v.append("AUTH exists only in MQTT 5.0")
        if version >= V5:
            f["reason_code"] = r.u8("reason code") if r.left() else 0
            f["properties"] = _properties(r, kind) if r.left() else {}
            if f["reason_code"] not in REASONS_V5:
                v.append(f"unknown reason code 0x{f['reason_code']:02X}")

    if r.left():
        v.append(f"{r.left()} unexpected bytes at the end of {kind}")
    return f


def decode_packet(data: bytes, session: Session) -> Packet:
    """Decode one whole packet, including its fixed header."""
    kind = TYPES.get(data[0] >> 4, "RESERVED")
    flags = data[0] & 0x0F
    violations: list[str] = []
    header = _Reader(data, violations)
    header.u8("fixed header")
    header.varint("remaining length")
    body = data[header.pos :]
    packet = Packet(kind, flags=flags, violations=violations, raw=bytes(data))
    if kind == "RESERVED":
        violations.append("reserved packet type 0")
        return packet
    if kind != "PUBLISH" and flags != FIXED_FLAGS[kind]:
        violations.append(f"{kind} fixed header flags are 0b{flags:04b}, not 0b{FIXED_FLAGS[kind]:04b}")
    if kind != "CONNECT" and session.version is None:
        violations.append("no CONNECT seen yet, so decoded as MQTT 3.1.1")
    reader = _Reader(body, violations)
    try:
        packet.fields = _decode_body(kind, flags, reader, session)
    except _Truncated as error:
        violations.append(f"{kind} ends early, while reading {error}")
    return packet


class Decoder:
    """Splits one direction of a byte stream into packets, however the bytes
    arrive. Both directions of a connection share one Session."""

    def __init__(self, session: Session):
        self.session = session
        self.buffer = bytearray()
        self.broken = False

    def feed(self, data: bytes) -> list[Packet]:
        """Return the packets that `data` completes. After a broken frame, the
        rest of the stream is ignored."""
        if self.broken:
            return []
        self.buffer += data
        packets: list[Packet] = []
        while len(self.buffer) >= 2:
            length, size = 0, 0
            for i in range(1, 5):
                if i >= len(self.buffer):
                    return packets  # the length itself is incomplete
                byte = self.buffer[i]
                length |= (byte & 0x7F) << (7 * (i - 1))
                size = i
                if not byte & 0x80:
                    break
            else:
                self.broken = True
                packets.append(Packet("MALFORMED", raw=bytes(self.buffer), violations=[
                    "remaining length is longer than 4 bytes; the rest of the stream can't be decoded"]))  # fmt: skip
                self.buffer.clear()
                return packets
            end = 1 + size + length
            if len(self.buffer) < end:
                return packets
            packets.append(decode_packet(bytes(self.buffer[:end]), self.session))
            del self.buffer[:end]
        return packets


# --- Encoding -----------------------------------------------------------------


def encode_varint(value: int) -> bytes:
    if not 0 <= value <= MAX_REMAINING_LENGTH:
        raise ValueError(f"{value} does not fit in a variable byte integer")
    out = bytearray()
    while True:
        byte, value = value & 0x7F, value >> 7
        out.append(byte | (0x80 if value else 0))
        if not value:
            return bytes(out)


def _binary(value: bytes | str) -> bytes:
    data = value.encode() if isinstance(value, str) else bytes(value)
    return struct.pack("!H", len(data)) + data


def encode_properties(properties: dict[str, Any] | None) -> bytes:
    out = bytearray()
    for name, value in (properties or {}).items():
        if name not in PROPERTY_IDS:
            raise ValueError(f"unknown property {name!r}")
        number, kind = PROPERTY_IDS[name]
        for item in value if name in REPEATABLE else [value]:
            out += encode_varint(number)
            if kind == "byte":
                out.append(item)
            elif kind == "u16":
                out += struct.pack("!H", item)
            elif kind == "u32":
                out += struct.pack("!I", item)
            elif kind == "varint":
                out += encode_varint(item)
            elif kind in ("string", "binary"):
                out += _binary(item)
            else:
                out += _binary(item[0]) + _binary(item[1])
    return encode_varint(len(out)) + bytes(out)


def _encode_body(p: Packet, version: int) -> bytes:
    f, kind, v5 = p.fields, p.type, version >= V5
    out = bytearray()
    props = (lambda: encode_properties(f.get("properties"))) if v5 else (lambda: b"")

    if kind == "CONNECT":
        will = f.get("will")
        level = f.get("protocol_level", version)
        out += _binary(f.get("protocol_name", "MQIsdp" if level == 3 else "MQTT")) + bytes([level])
        flags = (0x02 if f.get("clean_start", True) else 0) | (0x80 if f.get("username") is not None else 0)
        flags |= 0x40 if f.get("password") is not None else 0
        if will:
            flags |= 0x04 | (will.get("qos", 0) << 3) | (0x20 if will.get("retain") else 0)
        out += bytes([f.get("connect_flags", flags)]) + struct.pack("!H", f.get("keep_alive", 60))
        out += props() + _binary(f.get("client_id", ""))
        if will:
            if v5:
                out += encode_properties(will.get("properties"))
            out += _binary(will["topic"]) + _binary(will.get("payload", b""))
        if f.get("username") is not None:
            out += _binary(f["username"])
        if f.get("password") is not None:
            out += _binary(f["password"])
    elif kind == "CONNACK":
        out += bytes([1 if f.get("session_present") else 0, f.get("reason_code", 0)]) + props()
    elif kind == "PUBLISH":
        out += _binary(f["topic"])
        if f.get("qos", 0) or f.get("packet_id") is not None:
            out += struct.pack("!H", f.get("packet_id") or 0)
        out += props() + bytes(f.get("payload", b""))
    elif kind in ACKS:
        out += struct.pack("!H", f["packet_id"])
        if v5 and (f.get("reason_code", 0) or f.get("properties")):
            out += bytes([f.get("reason_code", 0)]) + props()
    elif kind == "SUBSCRIBE":
        out += struct.pack("!H", f["packet_id"]) + props()
        for s in f["subscriptions"]:
            options = s.get("qos", 0) | (0x04 if s.get("no_local") else 0)
            options |= (0x08 if s.get("retain_as_published") else 0) | (s.get("retain_handling", 0) << 4)
            out += _binary(s["topic_filter"]) + bytes([s.get("options", options)])
    elif kind == "UNSUBSCRIBE":
        out += struct.pack("!H", f["packet_id"]) + props()
        for topic in f["topic_filters"]:
            out += _binary(topic)
    elif kind in ("SUBACK", "UNSUBACK"):
        out += struct.pack("!H", f["packet_id"]) + props()
        if kind == "SUBACK" or v5:
            out += bytes(f.get("reason_codes", []))
    elif kind in ("DISCONNECT", "AUTH"):
        if v5 and (f.get("reason_code", 0) or f.get("properties")):
            out += bytes([f.get("reason_code", 0)]) + props()
    # PINGREQ and PINGRESP have no body. encode() has rejected unknown types.
    return bytes(out)


def encode(packet: Packet, version: int = V5) -> bytes:
    """Encode a packet for a connection that uses `version` (4 or 5)."""
    kind = packet.type
    if kind not in NUMBERS:
        raise ValueError(f"unknown packet type {kind!r}")
    flags = packet.flags
    if flags is None:
        if kind == "PUBLISH":
            f = packet.fields
            flags = (0x08 if f.get("dup") else 0) | (f.get("qos", 0) << 1) | (0x01 if f.get("retain") else 0)
        else:
            flags = FIXED_FLAGS[kind]
    body = packet.body if packet.body is not None else _encode_body(packet, version)
    length = packet.remaining_length if packet.remaining_length is not None else len(body)
    return bytes([NUMBERS[kind] << 4 | flags]) + encode_varint(length) + body
