"""HTTP/1.1 server, with optional TLS, that a test controls step by step.

Background threads accept connections and read requests, and add both to the
journal. Tests wait for the records and decide how to answer each request.
"""

from __future__ import annotations

import hashlib
import itertools
import json
import socket
import ssl
import struct
import threading
import time
import warnings
from collections.abc import Callable
from dataclasses import dataclass
from http import HTTPStatus
from typing import Any

import h11

from .channel import DEFAULT_TIMEOUT, Channel, Codec, decoded, encoded
from .journal import ExpectationFailed, HarnessError, Journal, Record
from .tcp_proxy import send_at_once
from .tls_hello import ClientHello, peek_client_hello
from .traffic import Traffic

HANDSHAKE_TIMEOUT = 10.0
# A send fails if the client takes no data for this long. A large body may
# take as long as it needs, as long as the client keeps reading.
SEND_TIMEOUT = 5.0
MAX_BODY_BYTES = 1024 * 1024 * 1024  # the default limit for a request body
# Responses with bodies larger than this are sent without holding the
# journal. Firmware images and diagnostics uploads can be hundreds of MB.
LARGE_BODY_BYTES = 1024 * 1024
# By default, the journal keeps a body over BODY_RECORD_LIMIT as its first
# RECORDED_BODY_BYTES, with its length and SHA-256 (REC-10).
BODY_RECORD_LIMIT = LARGE_BODY_BYTES
RECORDED_BODY_BYTES = 64 * 1024
SEND_CHUNK_BYTES = 256 * 1024


def recorded_body(body: bytes, limit: int | None) -> tuple[bytes, dict[str, Any]]:
    """What the journal keeps of a body, and the attributes that describe a
    shortened one. With no limit, it keeps the whole body."""
    if limit is None or len(body) <= limit:
        return body, {}
    attributes = {
        "truncated": True,
        "body_bytes": len(body),
        "body_sha256": hashlib.sha256(body).hexdigest(),
        "body_recorded_bytes": RECORDED_BODY_BYTES,
    }
    return body[:RECORDED_BODY_BYTES], attributes


class _Received:
    """The bytes of the request being read, for the record of an invalid one
    (CH-3): all of them up to the limit, or the same as recorded_body() keeps
    of a body over it. So a large upload isn't held in memory twice."""

    def __init__(self, limit: int | None) -> None:
        self.limit = limit
        self.clear()

    def clear(self) -> None:
        self.kept = bytearray()
        self.size = 0
        self.digest: Any = None  # only once over the limit

    def add(self, data: bytes) -> None:
        self.size += len(data)
        if self.digest is not None:
            self.digest.update(data)
            return
        self.kept += data
        if self.limit is not None and self.size > self.limit:
            self.digest = hashlib.sha256(self.kept)
            del self.kept[RECORDED_BODY_BYTES:]

    def recorded(self) -> tuple[bytes, dict[str, Any]]:
        if self.digest is None:
            return bytes(self.kept), {}
        return bytes(self.kept), {
            "truncated": True,
            "body_bytes": self.size,
            "body_sha256": self.digest.hexdigest(),
            "body_recorded_bytes": RECORDED_BODY_BYTES,
        }


class HandshakeFailed(ExpectationFailed):
    """A client connected, but the TLS handshake failed."""


@dataclass(frozen=True)
class Connection:
    """A connection that is ready for HTTP. `record` is its journal entry."""

    record: Record

    @property
    def id(self) -> str:
        """The connection's name, which its records have as `connection_id`."""
        assert self.record.connection_id is not None
        return self.record.connection_id

    @property
    def tls_version(self) -> str | None:
        """The TLS version agreed, such as "TLSv1.3", or None without TLS."""
        return self.record.attributes.get("version")

    @property
    def cipher(self) -> str | None:
        """The cipher suite agreed, by OpenSSL's name, or None without TLS."""
        return self.record.attributes.get("cipher")

    @property
    def server_name(self) -> str | None:
        """The server name requested by the client (SNI)."""
        return self.record.attributes.get("server_name")

    @property
    def peer_certificate(self) -> dict[str, Any] | None:
        """The client's certificate, if it sent one (see describe_certificate)."""
        return self.record.attributes.get("peer_certificate")


class UnansweredRequestWarning(UserWarning):
    """A test waits for a new request while one it received is unanswered."""


class Request:
    """A received request. The client waits until the test answers it."""

    def __init__(self, peer: _Peer, record: Record, body: bytes):
        self._peer = peer
        self._lock = threading.Lock()
        self._answered = False
        self._left_unanswered = False
        self._body = body  # all of it; the journal may keep only its start
        self._done = threading.Event()
        self.record = record
        """The request's journal entry."""

    @property
    def connection_id(self) -> str:
        """The name of the connection that the request came on."""
        return self._peer.id

    @property
    def method(self) -> str:
        """The method, such as "GET"."""
        return self.record.attributes["method"]

    @property
    def target(self) -> str:
        """The target as the client sent it: the path, with any query."""
        return self.record.attributes["target"]

    @property
    def body(self) -> bytes:
        """The whole body, even if the journal keeps only its start."""
        return self._body

    @property
    def peer_certificate(self) -> dict[str, Any] | None:
        """The certificate that the client sent on this request's connection."""
        if self._peer.handshake is None:
            return None
        return self._peer.handshake.attributes.get("peer_certificate")

    def header(self, name: str) -> str | None:
        """Return the first header with this name, ignoring case."""
        for key, value in self.record.attributes["headers"]:
            if key.lower() == name.lower():
                return value
        return None

    def json(self) -> Any:
        """The body read as JSON. Fails the test if it isn't JSON."""
        try:
            return json.loads(self.body)
        except ValueError as error:
            raise ExpectationFailed(f"request body is not valid JSON: {error}") from error

    def decode(self, codec: Codec) -> Any:
        """The body in another format than JSON."""
        return decoded(self.body, codec, "request body")

    def respond(
        self,
        status: int,
        *,
        json_body: Any = None,
        body: bytes | Any = b"",
        headers: dict[str, str] | None = None,
        cut_after: int | None = None,
        codec: Codec | None = None,
    ) -> Record:
        """Send a response and return its record.

        The body is bytes. With `codec`, it is any value, sent in the codec's
        format and with its content type, unless `headers` has one.

        With `cut_after`, only that many bytes of the body are sent, and then
        the connection is dropped, as if the network failed. The headers still
        announce the whole body.
        """
        if json_body is not None and body:
            raise ValueError("use either json_body or body, not both")
        if codec is not None and (json_body is not None or body == b""):
            raise ValueError("codec needs a body to encode, and can't be used with json_body")
        all_headers = dict(headers or {})
        names = {name.lower() for name in all_headers}
        if json_body is not None:
            body = json.dumps(json_body).encode()
            if "content-type" not in names:
                all_headers["Content-Type"] = "application/json"
        elif codec is not None:
            body = encoded(body, codec)
            if codec.content_type and "content-type" not in names:
                all_headers["Content-Type"] = codec.content_type
        if "content-length" not in names and status not in (204, 304):
            all_headers["Content-Length"] = str(len(body))

        # Build the whole response first, so that a mistake in the test raises
        # an error before anything is recorded or sent.
        response = h11.Response(status_code=status, headers=list(all_headers.items()), reason=_reason(status))
        if cut_after is not None and not 0 <= cut_after < len(body):
            raise ValueError(f"cut_after must be from 0 to {len(body) - 1}")
        if len(body) > LARGE_BODY_BYTES:
            return self._stream(status, response, body, cut_after)
        with self._lock:
            self._claim()
            try:
                http = self._peer.http
                data = http.send(response) or b""
                if cut_after is None:
                    if body:
                        data += http.send(h11.Data(data=body)) or b""
                    data += http.send(h11.EndOfMessage()) or b""
                    return self._send(status, data)
                if cut_after:
                    data += http.send(h11.Data(data=body[:cut_after])) or b""
                record = self._send(status, data, {"cut_after": cut_after, "length": len(body)})
                self._peer.log_after(
                    self._peer.shutdown, "lifecycle", "fault.connection_dropped",
                    related_to=self.record.seq,
                )  # fmt: skip
                return record
            finally:
                self._done.set()

    def _stream(self, status: int, response: h11.Response, body: bytes, cut_after: int | None) -> Record:
        """Send a large response without holding the journal.

        The response is recorded once its headers are sent, with the start of
        its body. `http.response_sent` records the end, or `http.send_failed`
        a failure. Meanwhile, every channel keeps recording.
        """
        with self._lock:
            self._claim()
        try:
            http = self._peer.http
            head = http.send(response) or b""
            preview, described = recorded_body(body, self._peer.server.body_record_limit)
            extra = {**described, **({"cut_after": cut_after} if cut_after is not None else {})}
            record = self._send(status, head, extra, body=preview)
            payload = body if cut_after is None else body[:cut_after]
            started, sent = time.monotonic(), 0
            try:
                for start in range(0, len(payload), SEND_CHUNK_BYTES):
                    chunk = payload[start : start + SEND_CHUNK_BYTES]
                    self._peer.send(http.send(h11.Data(data=chunk)) or b"")
                    sent += len(chunk)
                if cut_after is None:
                    self._peer.send(http.send(h11.EndOfMessage()) or b"")
            except OSError as error:
                self._peer.log(
                    "lifecycle", "http.send_failed", related_to=self.record.seq,
                    attributes={"status": status, "error": str(error) or repr(error), "body_bytes_sent": sent},
                )  # fmt: skip
                self._peer.shutdown()
                raise ExpectationFailed(f"could not send the response: {error}") from error
            self._peer.log(
                "lifecycle", "http.response_sent", direction="outbound", related_to=record.seq,
                attributes={"body_bytes_sent": sent, "seconds": round(time.monotonic() - started, 3)},
            )  # fmt: skip
            if cut_after is not None:
                self._peer.log_after(
                    self._peer.shutdown, "lifecycle", "fault.connection_dropped", related_to=self.record.seq
                )
            return record
        finally:
            self._done.set()

    def _send(self, status: int, data: bytes, extra: dict[str, Any] | None = None, *,
              body: bytes | None = None) -> Record:  # fmt: skip
        # Take the recorded values from the bytes being sent, because h11 can add
        # headers, and leaves out the body when answering a HEAD request.
        head, _, sent_body = data.partition(b"\r\n\r\n")
        headers = [line.split(b": ", 1) for line in head.split(b"\r\n")[1:]]
        body = sent_body if body is None else body

        # A response counts as sent once it has been written to the socket.
        try:
            return self._peer.log_after(
                lambda: self._peer.send(data),
                "message",
                "http.response",
                direction="outbound",
                attributes={"status": status, "headers": _headers(headers), **(extra or {})},
                body=body,
                related_to=self.record.seq,
            )
        except OSError as error:
            # Part of the response may have reached the client, so the
            # connection cannot be used any more.
            self._peer.log(
                "lifecycle",
                "http.send_failed",
                attributes={"status": status, "error": str(error) or repr(error)},
                related_to=self.record.seq,
            )
            self._peer.shutdown()
            raise ExpectationFailed(f"could not send the response: {error}") from error

    def drop_connection(self) -> Record:
        """Close the connection without sending a response."""
        with self._lock:
            self._claim()
            try:
                return self._peer.log_after(
                    self._peer.shutdown,
                    "lifecycle",
                    "fault.connection_dropped",
                    related_to=self.record.seq,
                )
            finally:
                self._done.set()

    def _claim(self) -> None:
        if self._answered:
            raise HarnessError(f"request #{self.record.seq} has already been answered")
        self._answered = True

    def leave_unanswered(self) -> None:
        """Leave this request unanswered on purpose, for example to test the
        client's time limit. The connection stays open and silent, and later
        waits for requests don't warn about it."""
        self._left_unanswered = True

    @property
    def pending(self) -> bool:
        """Whether the test still owes this request an answer."""
        return not self._answered and not self._left_unanswered

    def _abandon(self) -> None:
        """Release a request that the test never answered."""
        with self._lock:
            if not self._answered:
                self._answered = True
                self._peer.log("lifecycle", "http.unanswered", related_to=self.record.seq)
            self._done.set()


class HttpServer(Channel):
    """Create one per endpoint. It starts listening immediately.

    To use HTTPS, pass a server-side `ssl_context`. The harness sets that
    context's SNI callback so it can record the requested server name.

    Request bodies up to `max_body_bytes` are accepted (1 GiB by default).
    The journal keeps a body over `body_record_limit` bytes as its first
    64 KiB, with its length and SHA-256; None keeps every body in full. The
    test always gets the whole body from `request.body`.
    """

    can_send = True
    can_receive = True

    def __init__(
        self,
        journal: Journal,
        *,
        name: str = "http",
        host: str = "127.0.0.1",
        port: int = 0,
        ssl_context: ssl.SSLContext | None = None,
        max_body_bytes: int = MAX_BODY_BYTES,
        body_record_limit: int | None = BODY_RECORD_LIMIT,
    ):
        super().__init__(journal, name)
        self.ssl_context = ssl_context
        self.max_body_bytes = max_body_bytes
        self.body_record_limit = body_record_limit
        if ssl_context:
            ssl_context.sni_callback = _remember_server_name

        self._ids = itertools.count(1)
        self._lock = threading.Lock()
        self._closing = False
        self._peers: list[_Peer] = []
        self._requests: dict[int, Request] = {}
        self._returned: list[Request] = []  # by wait_for_http_request(), and maybe unanswered

        self._listener = socket.create_server((host, port))
        self._listener.settimeout(0.1)  # so the accept loop notices close()
        self.host, self.port = self._listener.getsockname()[:2]
        """Where it listens. With `port=0`, `port` is the free one it was given."""
        self._thread = threading.Thread(target=self._accept, name=f"{name}-accept")
        self._thread.start()

    def __enter__(self) -> HttpServer:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    def wait_for_connection(self, timeout: float = DEFAULT_TIMEOUT) -> Connection:
        """Return the next connection that is ready for HTTP.

        With TLS, this means after the handshake. If the next attempt fails its
        handshake, HandshakeFailed is raised straight away.
        """
        record = self._next_connection("a connection", timeout)
        if record.type == "tls.handshake_failed":
            self._result(False, "a connection", record)
            raise HandshakeFailed(record.attributes["error"])
        self._result(True, "a connection", record)
        return Connection(record)

    def wait_for_handshake_failure(self, timeout: float = DEFAULT_TIMEOUT) -> Record:
        """Check that the next connection attempt fails its TLS handshake.

        If the handshake succeeds, ExpectationFailed is raised straight away.
        """
        if self.ssl_context is None:
            raise HarnessError(f"{self.name} does not use TLS")
        what = "a failed TLS handshake"
        record = self._next_connection(what, timeout)
        if record.type != "tls.handshake_failed":
            self._result(False, what, record)
            raise ExpectationFailed(f"the TLS handshake succeeded (#{record.seq})")
        self._result(True, what, record)
        return record

    def wait_for_client_hello(self, timeout: float = DEFAULT_TIMEOUT) -> ClientHello:
        """Return the next TLS ClientHello: what the client offered."""
        if self.ssl_context is None:
            raise HarnessError(f"{self.name} does not use TLS")
        record = self._next("client_hello", "a TLS ClientHello", lambda r: r.type == "tls.client_hello", timeout)
        self._result(True, "a TLS ClientHello", record)
        return ClientHello(record)

    def _next_connection(self, what: str, timeout: float) -> Record:
        ready = "tls.handshake" if self.ssl_context else "tcp.accepted"
        types = {ready, "tls.handshake_failed"}
        return self._next("connection", what, lambda r: r.type in types, timeout)

    def wait_for_http_request(self, timeout: float = DEFAULT_TIMEOUT) -> Request:
        """Return the next complete request received on any connection.

        This does not depend on wait_for_connection(), because one connection
        can carry several requests. An invalid or incomplete request raises
        ExpectationFailed.

        Waiting while a request that an earlier wait returned is unanswered
        warns with UnansweredRequestWarning: its client is probably waiting
        for that answer, not sending a new request. Answer it first, or call
        its leave_unanswered() if the silence is the point of the test.
        """
        with self._lock:
            # Only these are kept: looking through every earlier request each
            # time would make a long test slower and slower.
            pending = [r for r in self._returned if r.pending]
            self._returned = pending.copy()
        if pending:
            earlier = ", ".join(f"#{r.record.seq} {r.method} {r.target}" for r in pending)
            warnings.warn(
                UnansweredRequestWarning(
                    f"{self.name}: waiting for a new request while {earlier} is unanswered. "
                    "Its client is probably waiting for the answer. Answer it first, "
                    "or call leave_unanswered() on it if the silence is the point of the test."
                ),
                stacklevel=2,
            )
        failed = "http.invalid_request"
        types = {"http.request", failed}
        record = self._next("request", "an HTTP request", lambda r: r.type in types, timeout)
        if record.type == failed:
            self._result(False, "an HTTP request", record)
            raise ExpectationFailed(f"invalid request: {record.attributes['error']}")
        self._result(True, "an HTTP request", record)
        with self._lock:
            request = self._requests[record.seq]
            self._returned.append(request)
            return request

    def traffic(self) -> Traffic:
        """Bytes on the wire since the server started, on open and closed
        connections, including TLS. `sent` is what clients sent.

        Counted by the kernel (Linux TCP_INFO). Bytes sent to a client count
        once the client has acknowledged them, which on the loopback
        interface takes well under a millisecond.
        """
        with self._lock:
            peers = list(self._peers)
        used = Traffic()
        for peer in peers:
            wire = peer.traffic()
            if wire is None:
                raise HarnessError(f"{self.name}: this platform cannot count bytes (TCP_INFO)")
            used += wire
        return used

    def _accept(self) -> None:
        try:
            while not self._closing:
                try:
                    sock, address = self._listener.accept()
                except TimeoutError:
                    continue
                sock.setblocking(True)
                send_at_once(sock)
                peer = _Peer(self, f"{self.name}-{next(self._ids)}", sock, address)
                with self._lock:
                    self._peers.append(peer)
                peer.thread.start()
        except Exception as error:
            self.journal.fail(error)

    def _register(self, peer: _Peer, **fields: Any) -> Request:
        """Record a request and make it available to the test."""
        # The lock stops a waiting test from looking up the request too early.
        with self._lock:
            body = fields.pop("body", b"") or b""
            recorded, described = recorded_body(body, self.body_record_limit)
            attributes = {**fields.pop("attributes", {}), **described}
            record = peer.log("message", "http.request", attributes=attributes, body=recorded, **fields)
            request = Request(peer, record, body)
            self._requests[request.record.seq] = request
            closing = self._closing
        if closing:
            request._abandon()
        return request

    def close(self) -> None:
        """Stop the server, and record any requests that were never answered."""
        with self._lock:
            if self._closing:
                return
            self._closing = True
        self._thread.join()
        self._listener.close()
        with self._lock:
            peers, requests = list(self._peers), list(self._requests.values())
        try:
            for request in requests:
                request._abandon()
        finally:
            for peer in peers:
                peer.shutdown()
            for peer in peers:
                peer.thread.join(HANDSHAKE_TIMEOUT + 1)
        if any(peer.thread.is_alive() for peer in peers):
            raise HarnessError(f"{self.name}: a connection thread did not stop")


class _Peer:
    """One client connection, handled by its own thread."""

    def __init__(self, server: HttpServer, id: str, sock: socket.socket, address: tuple):
        self.server = server
        self.id = id
        self.sock = sock
        self.address = address
        self.http = h11.Connection(h11.SERVER)
        self.received = _Received(server.body_record_limit)
        self.handshake: Record | None = None
        self.stopped = False
        self.final_traffic: Traffic | None = None  # set when the socket closes
        self.thread = threading.Thread(target=self._run, name=id)

    def log(self, kind: str, type: str, **fields: Any) -> Record:
        return self.server.journal.append(kind, type, channel=self.server.name, connection_id=self.id, **fields)

    def log_after(self, action: Callable[[], object], kind: str, type: str, **fields: Any) -> Record:
        return self.server.journal.append_after(
            action,
            kind,
            type,
            channel=self.server.name,
            connection_id=self.id,
            **fields,
        )

    def send(self, data: bytes) -> None:
        """Send with a time limit, because the journal is held during sends.

        Only call this while the connection thread is not reading.
        """
        self.sock.settimeout(SEND_TIMEOUT)
        try:
            self.sock.sendall(data)
        finally:
            self.sock.settimeout(None)

    def traffic(self) -> Traffic | None:
        if self.final_traffic is not None:
            return self.final_traffic
        try:
            return wire_traffic(self.sock)
        except OSError:  # closed meanwhile
            return self.final_traffic

    def shutdown(self) -> None:
        self.stopped = True
        try:
            # On the TCP socket, even when it carries TLS: SSLSocket.shutdown()
            # discards the TLS state, and a handshake running in the
            # connection's thread would then fail with AttributeError instead
            # of an OSError.
            socket.socket.shutdown(self.sock, socket.SHUT_RDWR)
        except OSError:
            pass  # already disconnected

    def _run(self) -> None:
        try:
            self.log(
                "lifecycle",
                "tcp.accepted",
                attributes={"peer": f"{self.address[0]}:{self.address[1]}"},
            )
            if self.server.ssl_context is None or self._handshake():
                reason = self._serve()
                attributes: dict[str, Any] = {"reason": reason}
                wire = self._final_traffic()
                if wire is not None:
                    attributes.update(bytes_to_server=wire.sent, bytes_to_client=wire.received)
                self.log("lifecycle", "tcp.closed", attributes=attributes)
        except Exception as error:
            self.server.journal.fail(error)
        finally:
            self._final_traffic()
            self.sock.close()

    def _final_traffic(self) -> Traffic | None:
        if self.final_traffic is None:
            try:
                self.final_traffic = wire_traffic(self.sock)
            except OSError:
                pass
        return self.final_traffic

    def _peek_client_hello(self) -> None:
        """Record the ClientHello without reading it from the socket, so the
        TLS layer still gets all of it."""
        hello = peek_client_hello(self.sock, HANDSHAKE_TIMEOUT, lambda: self.stopped)
        if hello is not None:
            self.log("lifecycle", "tls.client_hello", direction="inbound", attributes=hello)

    def _handshake(self) -> bool:
        assert self.server.ssl_context is not None
        self._peek_client_hello()
        try:
            # Wrapping the socket can itself fail if the client has already gone.
            tls = self.server.ssl_context.wrap_socket(self.sock, server_side=True, do_handshake_on_connect=False)
            self.sock = tls
            tls.settimeout(HANDSHAKE_TIMEOUT)
            tls.do_handshake()
            tls.settimeout(None)
        except OSError as error:  # includes ssl.SSLError and timeouts
            self.log(
                "lifecycle",
                "tls.handshake_failed",
                attributes={
                    "error": "stopped by harness" if self.stopped else str(error),
                    "server_name": getattr(self.sock, "requested_name", None),
                },
            )
            return False
        cipher = tls.cipher()
        der = tls.getpeercert(binary_form=True)
        self.handshake = self.log(
            "lifecycle",
            "tls.handshake",
            attributes={
                "version": tls.version(),
                "cipher": cipher[0] if cipher else None,
                "server_name": getattr(tls, "requested_name", None),
                "peer_certificate": describe_certificate(der) if der else None,
            },
        )
        return True

    def _serve(self) -> str:
        """Handle requests until the connection closes, then return the reason."""
        while not self.stopped:
            try:
                received = self._read_request()
            except h11.RemoteProtocolError as error:
                if self.stopped:
                    return "harness"
                raw, shortened = self.received.recorded()
                self.log(
                    "lifecycle",
                    "http.invalid_request",
                    direction="inbound",
                    attributes={"error": str(error), **shortened},
                    body=raw,
                )
                return "invalid request"
            except OSError as error:
                return "harness" if self.stopped else f"connection error: {error}"
            if received is None:
                return "harness" if self.stopped else "client"

            head, body = received
            request = self.server._register(
                self,
                direction="inbound",
                attributes={
                    "method": head.method.decode("ascii"),
                    "target": head.target.decode("ascii"),
                    "http_version": head.http_version.decode("ascii"),
                    "headers": _headers(head.headers),
                },
                body=body,
            )
            request._done.wait()
            if self.stopped or self.http.our_state is not h11.DONE:
                return "harness"
            self.http.start_next_cycle()
        return "harness"

    def _read_request(self) -> tuple[h11.Request, bytes] | None:
        """Read one full request, or return None if the client disconnects first."""
        head: h11.Request | None = None
        body = bytearray()
        self.received.clear()
        self.received.add(self.http.trailing_data[0])  # what came with the request before
        while True:
            event = self.http.next_event()
            if event is h11.NEED_DATA:
                if self.http.they_are_waiting_for_100_continue:
                    self._send_continue()
                data = self.sock.recv(65536)
                self.received.add(data)
                self.http.receive_data(data)
            elif isinstance(event, h11.Request):
                head = event
            elif isinstance(event, h11.Data):
                body += event.data
                if len(body) > self.server.max_body_bytes:
                    raise h11.RemoteProtocolError(
                        f"request body is larger than {self.server.max_body_bytes} bytes (max_body_bytes)"
                    )
            elif isinstance(event, h11.EndOfMessage):
                assert head is not None
                return head, bytes(body)
            else:  # ConnectionClosed, or PAUSED after the last request
                return None

    def _send_continue(self) -> None:
        response = h11.InformationalResponse(status_code=100, headers=[])
        data = self.http.send(response) or b""
        self.log_after(
            lambda: self.send(data),
            "message",
            "http.informational",
            direction="outbound",
            attributes={"status": 100},
        )


def wire_traffic(sock: socket.socket) -> Traffic | None:
    """Bytes on the wire for one server-side TCP connection, from Linux's
    TCP_INFO, or None where the kernel does not report them. Raises OSError
    if the socket is closed."""
    option = getattr(socket, "TCP_INFO", None)
    if option is None:
        return None
    info = sock.getsockopt(socket.IPPROTO_TCP, option, 256)
    if len(info) < 136:  # tcpi_bytes_acked and tcpi_bytes_received: Linux 4.1+
        return None
    state = info[0]
    acked, received = struct.unpack_from("=QQ", info, 120)
    # A FIN takes one sequence number, which the kernel counts as a byte.
    return Traffic(
        sent=received - (state in _FIN_RECEIVED),
        received=acked - (state in _FIN_ACKED),
    )


# Linux TCP states (include/net/tcp_states.h) after the peer's FIN arrived,
# and after our FIN was acknowledged.
_FIN_RECEIVED = {6, 8, 9, 11}  # TIME_WAIT, CLOSE_WAIT, LAST_ACK, CLOSING
_FIN_ACKED = {5, 6}  # FIN_WAIT2, TIME_WAIT


def _remember_server_name(sock: Any, name: str | None, _context: ssl.SSLContext) -> None:
    sock.requested_name = name


def _headers(headers: Any) -> list[list[str]]:
    return [[name.decode("latin-1"), value.decode("latin-1")] for name, value in headers]


def _reason(status: int) -> bytes:
    """The standard reason phrase, as real servers send it: b"Service Unavailable"."""
    try:
        return HTTPStatus(status).phrase.encode()
    except ValueError:
        return b""


def describe_certificate(der: bytes) -> dict[str, Any]:
    """Summarise a certificate for the records (TLS-4).

    The subject, issuer and validity need the `cryptography` package. Without
    it, only the fingerprint is recorded.

    `serial` is the certificate's own serial number, in hex. An IDevID also
    has `serial_number`, the device's serial number from the subject, and
    `hardware_module_name`, with `hw_type` and `hw_serial` (or
    `hw_serial_hex` if it isn't printable). They are left out when the
    certificate has neither (`tiny_test_harness.pki`).
    """
    summary: dict[str, Any] = {"sha256": hashlib.sha256(der).hexdigest()}
    try:
        from cryptography import x509
    except ImportError:
        return summary
    cert = x509.load_der_x509_certificate(der)
    common_names = cert.subject.get_attributes_for_oid(x509.NameOID.COMMON_NAME)
    summary.update(
        subject=cert.subject.rfc4514_string(),
        common_name=str(common_names[0].value) if common_names else None,
        issuer=cert.issuer.rfc4514_string(),
        serial=format(cert.serial_number, "x"),
        not_before=cert.not_valid_before_utc.isoformat(),
        not_after=cert.not_valid_after_utc.isoformat(),
    )
    # An IEEE 802.1AR IDevID's identity: the device's serial number in the
    # subject, and its HardwareModuleName in subjectAltName. Recorded only
    # when present.
    from .pki import hardware_module_name, serial_number

    device_serial = serial_number(cert.subject)
    if device_serial is not None:
        summary["serial_number"] = device_serial
    try:
        hardware = hardware_module_name(cert)
    except ValueError as error:
        summary["hardware_module_name"] = {"error": str(error)}
    else:
        if hardware is not None:
            summary["hardware_module_name"] = hardware.describe()
    return summary
