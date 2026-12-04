"""A TCP proxy between the DUT and a server, for injecting network faults.

The proxy forwards bytes without reading them, so TLS still runs end to end
between the DUT and the server. It records each connection attempt, so tests
can see how often and when the DUT tries to connect, without relying on the
DUT's logs.

Tests can:

- refuse new connections (the proxy accepts and closes them at once);
- hold the bytes going in one or both directions, for example to stop a
  server's acknowledgements from reaching the DUT;
- drop all open connections, discarding any held bytes.
"""

from __future__ import annotations

import itertools
import socket
import struct
import threading
from collections.abc import Callable
from typing import Any

from .channel import DEFAULT_TIMEOUT, Channel
from .journal import Journal, Record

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


class TcpProxy(Channel):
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
        self.upstream = (upstream_host, upstream_port)
        self._listener = socket.create_server((host, port))
        self.host, self.port = self._listener.getsockname()[:2]
        self._lock = threading.Condition()
        self._refusing = False
        self._held = {direction: False for direction in DIRECTIONS}
        self._links: dict[str, _Link] = {}
        self._ids = itertools.count(1)
        self._threads: list[threading.Thread] = []
        self._stopped = False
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
        return self._action(lambda: self._set(refusing=False), "fault.accepting")

    def hold(self, direction: str = "both") -> Record:
        """Stop forwarding bytes in `direction`: to_client, to_server or both.

        Held bytes are forwarded on release(), or discarded by
        drop_connections(). The hold also applies to new connections.
        """
        directions = DIRECTIONS if direction == "both" else (direction,)
        if not set(directions) <= set(DIRECTIONS):
            raise ValueError(f"direction must be one of {DIRECTIONS} or 'both'")
        return self._action(
            lambda: self._set(held=directions), "fault.hold", direction=direction
        )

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

    def attempts(self) -> list[Record]:
        """Return all connection attempts so far, without waiting."""
        return [
            r
            for r in self.journal.records(self._start)
            if r.channel == self.name and r.type in ("tcp.connected", "tcp.refused")
        ]

    def close(self) -> None:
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
                    server = socket.create_connection(self.upstream, timeout=CONNECT_TIMEOUT)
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
        """Forward one direction. An orderly close is passed on; an error
        closes the whole connection."""
        orderly = False
        try:
            while True:
                data = source.recv(65536)
                if not data:
                    break
                with self._lock:
                    while self._held[direction] and not link.closed:
                        self._lock.wait()
                    if link.closed:
                        return
                target.sendall(data)
                link.sent[direction] += len(data)
            target.shutdown(socket.SHUT_WR)
            orderly = True
        except OSError:
            pass
        finally:
            with self._lock:
                if orderly:
                    link.finished.add(direction)
                if not orderly or len(link.finished) == len(DIRECTIONS):
                    self._close(link)

    def _finish(self, link: _Link, pumps: list[threading.Thread]) -> None:
        for pump in pumps:
            pump.join()
        with self._lock:
            self._links.pop(link.id, None)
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


def _reset(sock: socket.socket) -> None:
    """Close a socket so that the peer gets a reset, not an orderly close."""
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
    sock.close()
