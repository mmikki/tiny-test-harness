"""Read the unencrypted start of a TLS handshake: ClientHello and ServerHello.

The ClientHello shows what a client is willing to use: TLS versions, cipher
suites, key exchange groups and signature algorithms, and the server name
(SNI). The ServerHello shows what was agreed. Both are sent in the clear,
also in TLS 1.3, so the harness can record them without decrypting anything:
the TCP proxy reads them as they pass, and the HTTP server peeks at the
ClientHello before its own TLS layer reads it.

Names follow the IANA registries. Unknown values are shown as hex, and GREASE
values (RFC 8701), which clients send to keep servers tolerant, are left out.
"""

from __future__ import annotations

import socket
import struct
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from .journal import Record

__all__ = ["ClientHello"]

HANDSHAKE = 22
CLIENT_HELLO, SERVER_HELLO = 1, 2
MAX_HELLO = 64 * 1024  # give up on a hello larger than this
# A ServerHello with this random value is a HelloRetryRequest (RFC 8446, 4.1.3).
HELLO_RETRY = bytes.fromhex("CF21AD74E59A6111BE1D8C021E65B891C2A211167ABB8C5E079E09E2C8A8339C")

VERSIONS = {0x0300: "SSL 3.0", 0x0301: "TLS 1.0", 0x0302: "TLS 1.1", 0x0303: "TLS 1.2", 0x0304: "TLS 1.3"}

CIPHERS = {
    0x1301: "TLS_AES_128_GCM_SHA256",
    0x1302: "TLS_AES_256_GCM_SHA384",
    0x1303: "TLS_CHACHA20_POLY1305_SHA256",
    0x1304: "TLS_AES_128_CCM_SHA256",
    0x1305: "TLS_AES_128_CCM_8_SHA256",
    0xC02B: "TLS_ECDHE_ECDSA_WITH_AES_128_GCM_SHA256",
    0xC02C: "TLS_ECDHE_ECDSA_WITH_AES_256_GCM_SHA384",
    0xC02F: "TLS_ECDHE_RSA_WITH_AES_128_GCM_SHA256",
    0xC030: "TLS_ECDHE_RSA_WITH_AES_256_GCM_SHA384",
    0xCCA8: "TLS_ECDHE_RSA_WITH_CHACHA20_POLY1305_SHA256",
    0xCCA9: "TLS_ECDHE_ECDSA_WITH_CHACHA20_POLY1305_SHA256",
    0xCCAA: "TLS_DHE_RSA_WITH_CHACHA20_POLY1305_SHA256",
    0xC023: "TLS_ECDHE_ECDSA_WITH_AES_128_CBC_SHA256",
    0xC024: "TLS_ECDHE_ECDSA_WITH_AES_256_CBC_SHA384",
    0xC027: "TLS_ECDHE_RSA_WITH_AES_128_CBC_SHA256",
    0xC028: "TLS_ECDHE_RSA_WITH_AES_256_CBC_SHA384",
    0xC009: "TLS_ECDHE_ECDSA_WITH_AES_128_CBC_SHA",
    0xC00A: "TLS_ECDHE_ECDSA_WITH_AES_256_CBC_SHA",
    0xC013: "TLS_ECDHE_RSA_WITH_AES_128_CBC_SHA",
    0xC014: "TLS_ECDHE_RSA_WITH_AES_256_CBC_SHA",
    0x009E: "TLS_DHE_RSA_WITH_AES_128_GCM_SHA256",
    0x009F: "TLS_DHE_RSA_WITH_AES_256_GCM_SHA384",
    0x0067: "TLS_DHE_RSA_WITH_AES_128_CBC_SHA256",
    0x006B: "TLS_DHE_RSA_WITH_AES_256_CBC_SHA256",
    0x0033: "TLS_DHE_RSA_WITH_AES_128_CBC_SHA",
    0x0039: "TLS_DHE_RSA_WITH_AES_256_CBC_SHA",
    0x009C: "TLS_RSA_WITH_AES_128_GCM_SHA256",
    0x009D: "TLS_RSA_WITH_AES_256_GCM_SHA384",
    0x003C: "TLS_RSA_WITH_AES_128_CBC_SHA256",
    0x003D: "TLS_RSA_WITH_AES_256_CBC_SHA256",
    0x002F: "TLS_RSA_WITH_AES_128_CBC_SHA",
    0x0035: "TLS_RSA_WITH_AES_256_CBC_SHA",
    0x000A: "TLS_RSA_WITH_3DES_EDE_CBC_SHA",
    0x00FF: "TLS_EMPTY_RENEGOTIATION_INFO_SCSV",
    0x5600: "TLS_FALLBACK_SCSV",
}

GROUPS = {
    23: "secp256r1", 24: "secp384r1", 25: "secp521r1", 29: "x25519", 30: "x448",
    256: "ffdhe2048", 257: "ffdhe3072", 258: "ffdhe4096", 259: "ffdhe6144", 260: "ffdhe8192",
    0x11EB: "SecP256r1MLKEM768", 0x11EC: "X25519MLKEM768", 0x11ED: "SecP384r1MLKEM1024",
}  # fmt: skip

SIGNATURES = {
    0x0201: "rsa_pkcs1_sha1", 0x0203: "ecdsa_sha1",
    0x0401: "rsa_pkcs1_sha256", 0x0501: "rsa_pkcs1_sha384", 0x0601: "rsa_pkcs1_sha512",
    0x0403: "ecdsa_secp256r1_sha256", 0x0503: "ecdsa_secp384r1_sha384",
    0x0603: "ecdsa_secp521r1_sha512",
    0x0804: "rsa_pss_rsae_sha256", 0x0805: "rsa_pss_rsae_sha384", 0x0806: "rsa_pss_rsae_sha512",
    0x0807: "ed25519", 0x0808: "ed448",
    0x0809: "rsa_pss_pss_sha256", 0x080A: "rsa_pss_pss_sha384", 0x080B: "rsa_pss_pss_sha512",
    0x081A: "ecdsa_brainpoolP256r1tls13_sha256", 0x081B: "ecdsa_brainpoolP384r1tls13_sha384",
    0x081C: "ecdsa_brainpoolP512r1tls13_sha512",
    0x0904: "mldsa44", 0x0905: "mldsa65", 0x0906: "mldsa87",
}  # fmt: skip


# TLS 1.2 signature and hash pairs (RFC 5246, 7.4.1.4.1) that have no TLS 1.3 name.
_HASHES = {1: "md5", 2: "sha1", 3: "sha224", 4: "sha256", 5: "sha384", 6: "sha512"}
_SIGNERS = {1: "rsa_pkcs1", 2: "dsa", 3: "ecdsa"}
for _h, _hash in _HASHES.items():
    for _s, _signer in _SIGNERS.items():
        SIGNATURES.setdefault(_h << 8 | _s, f"{_signer}_{_hash}")


def _grease(value: int) -> bool:
    return value & 0x0F0F == 0x0A0A and value >> 8 == value & 0xFF


def _names(values: list[int], table: dict[int, str]) -> list[str]:
    return [table.get(v, f"0x{v:04X}") for v in values if not _grease(v)]


class Incomplete(Exception):
    """More bytes are needed."""


class NotTls(Exception):
    """The bytes are not the expected TLS handshake message."""


def handshake_message(data: bytes, expected: int) -> bytes:
    """Return the body of the first handshake message, joining TLS records.

    Raises Incomplete if more bytes are needed, NotTls if this is not TLS or
    not the expected message.
    """
    fragments = bytearray()
    offset = 0
    while True:
        if len(data) < offset + 5:
            raise Incomplete
        content_type, _, length = struct.unpack_from("!BHH", data, offset)
        if content_type != HANDSHAKE:
            raise NotTls(f"record type {content_type}")
        if len(data) < offset + 5 + length:
            raise Incomplete
        fragments += data[offset + 5 : offset + 5 + length]
        offset += 5 + length
        if len(fragments) >= 4:
            if fragments[0] != expected:
                raise NotTls(f"handshake type {fragments[0]}")
            size = int.from_bytes(fragments[1:4], "big")
            if size > MAX_HELLO:
                raise NotTls("hello too large")
            if len(fragments) >= 4 + size:
                return bytes(fragments[4 : 4 + size])


class _Reader:
    def __init__(self, data: bytes):
        self.data, self.pos = data, 0

    def take(self, n: int) -> bytes:
        if self.pos + n > len(self.data):
            raise NotTls("truncated hello")
        chunk = self.data[self.pos : self.pos + n]
        self.pos += n
        return chunk

    def u8(self) -> int:
        return self.take(1)[0]

    def u16(self) -> int:
        return int.from_bytes(self.take(2), "big")

    def vector(self, length_bytes: int) -> bytes:
        return self.take(int.from_bytes(self.take(length_bytes), "big"))

    def done(self) -> bool:
        return self.pos >= len(self.data)


def _u16s(data: bytes) -> list[int]:
    return [int.from_bytes(data[i : i + 2], "big") for i in range(0, len(data) - 1, 2)]


def _extensions(r: _Reader) -> dict[int, bytes]:
    if r.done():
        return {}
    block = _Reader(r.vector(2))
    found = {}
    while not block.done():
        kind = block.u16()
        found[kind] = block.vector(2)
    return found


def parse_client_hello(data: bytes) -> dict[str, Any]:
    """Attributes for a tls.client_hello record. Raises Incomplete or NotTls."""
    r = _Reader(handshake_message(data, CLIENT_HELLO))
    legacy_version = r.u16()
    r.take(32)  # random
    r.vector(1)  # session id
    ciphers = _u16s(r.vector(2))
    r.vector(1)  # compression methods
    ext = _extensions(r)

    versions = _u16s(_Reader(ext[43]).vector(1)) if 43 in ext else [legacy_version]
    server_name = None
    if 0 in ext:
        names = _Reader(_Reader(ext[0]).vector(2))
        while not names.done():
            kind, name = names.u8(), names.vector(2)
            if kind == 0:
                server_name = name.decode("ascii", "replace")
    alpn = []
    if 16 in ext:
        protocols = _Reader(_Reader(ext[16]).vector(2))
        while not protocols.done():
            alpn.append(protocols.vector(1).decode("ascii", "replace"))
    key_shares = []
    if 51 in ext:
        shares = _Reader(_Reader(ext[51]).vector(2))
        while not shares.done():
            key_shares.append(shares.u16())
            shares.vector(2)
    return {
        "versions": _names(versions, VERSIONS),
        "ciphers": _names(ciphers, CIPHERS),
        "groups": _names(_u16s(_Reader(ext[10]).vector(2)) if 10 in ext else [], GROUPS),
        "key_shares": _names(key_shares, GROUPS),
        "signature_algorithms": _names(_u16s(_Reader(ext[13]).vector(2)) if 13 in ext else [], SIGNATURES),
        "server_name": server_name,
        "alpn": alpn,
    }


def parse_server_hello(data: bytes) -> dict[str, Any]:
    """Attributes for a tls.server_hello record. Raises Incomplete or NotTls."""
    r = _Reader(handshake_message(data, SERVER_HELLO))
    legacy_version = r.u16()
    random = r.take(32)
    r.vector(1)  # session id
    cipher = r.u16()
    r.u8()  # compression method
    ext = _extensions(r)
    version = int.from_bytes(ext[43][:2], "big") if 43 in ext else legacy_version
    group = int.from_bytes(ext[51][:2], "big") if 51 in ext and len(ext[51]) >= 2 else None
    return {
        "version": VERSIONS.get(version, f"0x{version:04X}"),
        "cipher": CIPHERS.get(cipher, f"0x{cipher:04X}"),
        "group": GROUPS.get(group, f"0x{group:04X}") if group is not None else None,
        "hello_retry": random == HELLO_RETRY,
    }


def peek_client_hello(
    sock: socket.socket, timeout: float, stopped: Callable[[], bool] = lambda: False
) -> dict[str, Any] | None:
    """Parse the ClientHello waiting on a server-side socket without reading
    it, so the TLS layer still gets all of it. Returns None if the client
    sends something else, closes, or is too slow."""
    deadline = time.monotonic() + timeout
    seen = 0
    try:
        while not stopped() and (remaining := deadline - time.monotonic()) > 0:
            sock.settimeout(remaining)
            data = sock.recv(MAX_HELLO + 1024, socket.MSG_PEEK)
            if not data:
                return None
            try:
                return parse_client_hello(data)
            except Incomplete:
                if len(data) == seen:
                    time.sleep(0.005)  # a peek returns at once while data waits
                seen = len(data)
            except NotTls:
                return None
        return None
    except OSError:
        return None  # the handshake that follows reports the problem
    finally:
        try:
            sock.settimeout(None)
        except OSError:
            pass


class HelloReader:
    """Collects the first bytes in one direction of a connection until a hello
    can be parsed. feed() returns the attributes once, then None."""

    def __init__(self, parse):
        self.parse = parse
        self.buffer = bytearray()
        self.finished = False

    def feed(self, data: bytes) -> dict[str, Any] | None:
        if self.finished:
            return None
        self.buffer += data
        try:
            attributes = self.parse(bytes(self.buffer))
        except Incomplete:
            if len(self.buffer) > MAX_HELLO:
                self.finished = True
            return None
        except NotTls:
            self.finished = True
            return None
        self.finished = True
        self.buffer = bytearray()
        return attributes


@dataclass(frozen=True)
class ClientHello:
    """What a client offered. `record` is its tls.client_hello journal entry."""

    record: Record

    @property
    def versions(self) -> list[str]:
        """The TLS versions offered, in the client's order, such as "TLSv1.3"."""
        return self.record.attributes["versions"]

    @property
    def ciphers(self) -> list[str]:
        """The cipher suites offered, in the client's order, by their IANA names."""
        return self.record.attributes["ciphers"]

    @property
    def groups(self) -> list[str]:
        """The key exchange groups offered, in the client's order."""
        return self.record.attributes["groups"]

    @property
    def signature_algorithms(self) -> list[str]:
        """The signature algorithms that the client accepts, in its order."""
        return self.record.attributes["signature_algorithms"]

    @property
    def server_name(self) -> str | None:
        """The server name that the client asked for (SNI), or None."""
        return self.record.attributes["server_name"]

    @property
    def alpn(self) -> list[str]:
        """The application protocols offered (ALPN). Empty if there are none."""
        return self.record.attributes["alpn"]
