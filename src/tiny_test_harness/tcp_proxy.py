"""A TCP proxy between the DUT and a server, for injecting network faults.

The proxy forwards bytes without changing them, so TLS still runs end to end
between the DUT and the server. It records each connection attempt, so tests
can see how often and when the DUT tries to connect, without relying on the
DUT's logs. It also records the unencrypted TLS ClientHello and ServerHello
(tls_hello.py), so tests can check which TLS versions and cipher suites the
DUT offers and agrees to.

Tests can:

- refuse new connections (the proxy accepts and closes them at once);
- hold the bytes going in one or both directions, for example to stop a
  server's acknowledgements from reaching the DUT;
- drop all open connections, discarding any held bytes.
"""

from __future__ import annotations

import contextlib
import itertools
import socket
import struct
import threading
from collections.abc import Callable
from typing import Any

from .channel import DEFAULT_TIMEOUT, Channel
from .journal import HarnessError, Journal, Record
from .tls_hello import ClientHello, HelloReader, parse_client_hello, parse_server_hello
from .traffic import Traffic

DIRECTIONS = ("to_client", "to_server")
CONNECT_TIMEOUT = 5.0


class _Link:
    def __init__(self, id: str, client: socket.socket, server: socket.socket):
        self.id = id
        self.client = client
        self.server = server
        self.closed = False
        self.sent = {"to_client": 0, "to_server": 0}
        self.finished: set[str] = set()  # directions that ended in an orderly way
        self.write_failed: set[str] = set()  # directions whose receiver had gone
        self.hellos = {
            "to_server": HelloReader(parse_client_hello),
            "to_client": HelloReader(parse_server_hello),
        }


class TcpProxy(Channel):
    """A TCP proxy to the server at `upstream_host` and `upstream_port`, which
    can refuse, hold and drop connections.

    It listens from when it is created until close(). Point the DUT at its
    `host` and `port`: with `port=0` it chooses a free one."""

    can_send = False
    can_receive = True

    def __init__(
        self,
        journal: Journal,
        upstream_host: str,
        upstream_port: int,
        *,
        name: str = "link",
        host: str = "127.0.0.1",
        port: int = 0,
    ):
        super().__init__(journal, name)
        self._upstream = (upstream_host, upstream_port)
        self._listener = listen(host, port, self._upstream)
        self.host, self.port = self._listener.getsockname()[:2]
        """Where it listens. With `port=0`, `port` is the free one it was given."""
        self._lock = threading.Condition()
        self._refusing = False
        self._held = {direction: False for direction in DIRECTIONS}
        self._links: dict[str, _Link] = {}
        self._ids = itertools.count(1)
        self._threads: list[threading.Thread] = []
        self._stopped = False
        self._closed_traffic = Traffic()  # connections that have closed
        journal.append(
            "lifecycle",
            "proxy.listening",
            channel=name,
            attributes={"port": self.port, "upstream": f"{upstream_host}:{upstream_port}"},
        )
        self._accepter = threading.Thread(target=self._accept, name=f"{name}-accept")
        self._accepter.start()

    def __enter__(self) -> TcpProxy:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    def refuse_connections(self) -> Record:
        """Close new connections as soon as they are accepted."""
        return self._action(lambda: self._set(refusing=True), "fault.refusing")

    def accept_connections(self) -> Record:
        """Forward new connections again, after refuse_connections()."""
        return self._action(lambda: self._set(refusing=False), "fault.accepting")

    def hold(self, direction: str = "both") -> Record:
        """Stop forwarding bytes in `direction`: to_client, to_server or both.

        Held bytes are forwarded on release(), or discarded by
        drop_connections(). The hold also applies to new connections.
        """
        directions = DIRECTIONS if direction == "both" else (direction,)
        if not set(directions) <= set(DIRECTIONS):
            raise ValueError(f"direction must be one of {DIRECTIONS} or 'both'")
        return self._action(lambda: self._set(held=directions), "fault.hold", direction=direction)

    def release(self) -> Record:
        """Forward held bytes, and stop holding."""
        return self._action(lambda: self._set(released=True), "fault.release")

    def drop_connections(self) -> Record:
        """Close all open connections. Held bytes are discarded."""
        ids: list[str] = []

        def drop() -> None:
            with self._lock:
                links = list(self._links.values())
                for link in links:
                    ids.append(link.id)
                    self._close(link)

        return self._action(drop, "fault.connections_dropped", connections=ids)

    def wait_for_connection(self, timeout: float = DEFAULT_TIMEOUT) -> Record:
        """Return the next connection that was forwarded to the server."""
        return self._next("connection", "connection", lambda r: r.type == "tcp.connected", timeout)

    def wait_for_attempt(self, timeout: float = DEFAULT_TIMEOUT) -> Record:
        """Return the next connection attempt, whether forwarded or refused."""
        return self._next(
            "attempt",
            "connection attempt",
            lambda r: r.type in ("tcp.connected", "tcp.refused"),
            timeout,
        )

    def wait_for_client_hello(self, timeout: float = DEFAULT_TIMEOUT) -> ClientHello:
        """Return the next TLS ClientHello: what the DUT offered."""
        record = self._next("client_hello", "a TLS ClientHello", lambda r: r.type == "tls.client_hello", timeout)
        self._result(True, "a TLS ClientHello", record)
        return ClientHello(record)

    def wait_for_server_hello(self, timeout: float = DEFAULT_TIMEOUT) -> Record:
        """Return the next TLS ServerHello: the version and cipher suite agreed."""
        record = self._next("server_hello", "a TLS ServerHello", lambda r: r.type == "tls.server_hello", timeout)
        self._result(True, "a TLS ServerHello", record)
        return record

    def attempts(self) -> list[Record]:
        """Return all connection attempts so far, without waiting."""
        return [
            r
            for r in self.journal.records(self._start)
            if r.channel == self.name and r.type in ("tcp.connected", "tcp.refused")
        ]

    def traffic(self) -> Traffic:
        """Bytes forwarded since the proxy started, on open and closed connections."""
        with self._lock:
            open_links = [Traffic(link.sent["to_server"], link.sent["to_client"]) for link in self._links.values()]
            return sum(open_links, self._closed_traffic)

    def close(self) -> None:
        """Close all connections, and stop listening."""
        with self._lock:
            self._stopped = True
            for link in list(self._links.values()):
                self._close(link)
            self._lock.notify_all()
        # On Linux, close() alone does not wake a thread blocked in accept().
        try:
            self._listener.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        self._listener.close()
        self._accepter.join()
        for thread in self._threads:
            thread.join()

    def _set(self, *, refusing: bool | None = None, held=(), released=False) -> None:
        with self._lock:
            if refusing is not None:
                self._refusing = refusing
            for direction in held:
                self._held[direction] = True
            if released:
                self._held = {direction: False for direction in DIRECTIONS}
            self._lock.notify_all()

    def _action(self, action: Callable[[], object], type: str, **attributes: Any) -> Record:
        return self.journal.append_after(
            action, "lifecycle", type, channel=self.name, direction="outbound",
            attributes=attributes,
        )  # fmt: skip

    def _accept(self) -> None:
        try:
            while True:
                try:
                    client, address = self._listener.accept()
                except OSError:
                    return  # closed
                send_at_once(client)
                id = f"{self.name}-{next(self._ids)}"
                attributes = {"peer": f"{address[0]}:{address[1]}"}
                with self._lock:
                    if self._stopped:
                        client.close()
                        return
                    refusing = self._refusing
                if refusing:
                    _reset(client)
                    self.journal.append(
                        "lifecycle", "tcp.refused", channel=self.name,
                        connection_id=id, attributes=attributes,
                    )  # fmt: skip
                    continue
                try:
                    server = connect(self._upstream, timeout=CONNECT_TIMEOUT)
                    server.settimeout(None)
                except OSError as error:
                    _reset(client)
                    self.journal.append(
                        "lifecycle", "tcp.upstream_failed", channel=self.name,
                        connection_id=id, attributes={**attributes, "error": str(error)},
                    )  # fmt: skip
                    continue
                link = _Link(id, client, server)
                with self._lock:
                    self._links[id] = link
                self.journal.append(
                    "lifecycle", "tcp.connected", channel=self.name,
                    connection_id=id, attributes=attributes,
                )  # fmt: skip
                pumps = [
                    threading.Thread(target=self._pump, args=(link, client, server, "to_server")),
                    threading.Thread(target=self._pump, args=(link, server, client, "to_client")),
                ]
                for pump in pumps:
                    pump.start()
                closer = threading.Thread(target=self._finish, args=(link, pumps))
                closer.start()
                self._threads += [*pumps, closer]
        except Exception as error:
            self.journal.fail(error)

    def _pump(self, link: _Link, source: socket.socket, target: socket.socket, direction: str) -> None:
        """Forward one direction. An orderly close is passed on, and a reset
        or other read error closes the whole connection. A failed write
        ends only this direction: the other side has closed, but what it
        sent before is still to be read and passed on by the other
        direction, which then closes the connection. Closing at once would
        drop it, such as a client's last packet sent as the server was
        still answering it."""
        orderly = False
        try:
            while True:
                try:
                    data = source.recv(65536)
                except OSError:
                    return  # a reset or an error: close the connection
                if not data:
                    break
                with self._lock:
                    while self._held[direction] and not link.closed:
                        self._lock.wait()
                    if link.closed:
                        return
                try:
                    target.sendall(data)
                except OSError:
                    with self._lock:
                        link.write_failed.add(direction)
                    return
                link.sent[direction] += len(data)
                hello = link.hellos[direction].feed(data)
                if hello is not None:
                    self.journal.append(
                        "lifecycle",
                        "tls.client_hello" if direction == "to_server" else "tls.server_hello",
                        channel=self.name, connection_id=link.id,
                        direction="inbound" if direction == "to_server" else "outbound",
                        attributes=hello,
                    )  # fmt: skip
            try:
                target.shutdown(socket.SHUT_WR)
                orderly = True
            except OSError:
                pass
        finally:
            with self._lock:
                if orderly:
                    link.finished.add(direction)
                ended = link.finished | link.write_failed
                if direction not in ended or len(ended) == len(DIRECTIONS):
                    self._close(link)

    def _finish(self, link: _Link, pumps: list[threading.Thread]) -> None:
        for pump in pumps:
            pump.join()
        with self._lock:
            self._links.pop(link.id, None)
            self._closed_traffic += Traffic(link.sent["to_server"], link.sent["to_client"])
        try:
            self.journal.append(
                "lifecycle", "tcp.closed", channel=self.name, connection_id=link.id,
                attributes={"bytes_to_server": link.sent["to_server"],
                            "bytes_to_client": link.sent["to_client"]},
            )  # fmt: skip
        except Exception as error:
            self.journal.fail(error)

    def _close(self, link: _Link) -> None:
        """Close both sockets. The caller holds the lock."""
        if link.closed:
            return
        link.closed = True
        for sock in (link.client, link.server):
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            sock.close()
        self._lock.notify_all()


def listen(host: str, port: int, upstream: tuple[str, int]) -> socket.socket:
    """A proxy's listening socket, on `port`, or on any free one for 0. Never
    on the proxy's own upstream: it would connect to itself, and pass each
    connection on as a new one, until no thread could start."""
    if port == upstream[1] and _is_here(upstream[0], host):
        raise HarnessError(f"a proxy on {host}:{port} can't have itself, {upstream[0]}:{upstream[1]}, as its upstream")
    listener = socket.create_server((host, port))
    if port == 0 and listener.getsockname()[1] == upstream[1]:
        # The upstream's port is free: its server isn't running, or not yet.
        with listener:  # held, so the next one is another
            return socket.create_server((host, 0))
    return listener


def reserve(port: int = 0, host: str = "127.0.0.1") -> socket.socket:
    """Keep a port of this computer, any free one for 0, for a server that isn't running
    yet, or is between two runs: until the returned socket is closed, the
    system gives the port to nobody who asks for any. The server itself can
    listen on it meanwhile, if it sets SO_REUSEADDR, as servers do."""
    reserved = socket.socket()
    try:
        reserved.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        reserved.bind((host, port))
    except OSError:
        reserved.close()
        raise
    return reserved


def connect(address: tuple[str, int], timeout: float) -> socket.socket:
    """Connect to a server, and never to the socket itself (refuse_itself)."""
    sock = socket.create_connection(address, timeout=timeout)
    refuse_itself(sock)
    send_at_once(sock)
    return sock


def send_at_once(sock: socket.socket) -> None:
    """Have TCP send each write at once. Otherwise it holds a small packet
    back while an earlier one isn't acknowledged, which the other side may
    put off for 40 ms: a delay that the harness would add (QUA-2), and that
    looks like the device's or the network's."""
    with contextlib.suppress(OSError):  # the other side may have gone already
        sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)


def refuse_itself(sock: socket.socket) -> None:
    """Close a socket that is connected to itself, and raise
    ConnectionRefusedError. When nothing listens on a local port, the system
    can choose that same port for the client's end, and TCP then connects the
    two: it looks as if the server were there, and keeps it from its port."""
    try:
        itself = sock.getsockname() == sock.getpeername()
    except OSError:
        return  # the server was there, and has already reset the connection
    if itself:
        port = sock.getsockname()[1]
        _reset(sock)  # an orderly close would keep the port in TIME_WAIT
        raise ConnectionRefusedError(f"nothing listens on port {port}: the connection reached only itself")


def _is_here(upstream_host: str, host: str) -> bool:
    """Whether a socket listening on `host` gets what is sent to `upstream_host`."""
    try:
        upstream = {info[4][0] for info in socket.getaddrinfo(upstream_host, None)}
        own = {info[4][0] for info in socket.getaddrinfo(host or "0.0.0.0", None)}
    except OSError:
        return False  # no such host: connecting to it says so
    if not own & {"0.0.0.0", "::"}:
        return bool(own & upstream)
    for address in upstream:  # listening on every address: is this one of them?
        try:
            with socket.socket(socket.AF_INET6 if ":" in str(address) else socket.AF_INET, socket.SOCK_DGRAM) as probe:
                probe.bind((address, 0))
            return True
        except OSError:
            continue
    return False


def _reset(sock: socket.socket) -> None:
    """Close a socket so that the peer gets a reset, not an orderly close."""
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
    sock.close()
