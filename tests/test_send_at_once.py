"""The harness never holds a small packet back until an earlier one is
acknowledged (TCP_NODELAY): the wait of up to 40 ms would look like the
device's or the network's. Checked on each connection's socket, not by time,
which depends on the computer."""

from __future__ import annotations

import socket
import ssl

from tiny_test_harness import HttpServer, TcpProxy
from tiny_test_harness.mqtt import Mosquitto, MqttClient
from tiny_test_harness.mqtt_proxy import MqttProxy

from .test_mqtt import broker_files, client_context
from .test_mqtt_proxy import server_context


def at_once(sock: socket.socket) -> bool:
    return sock.getsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY) != 0


def test_the_tcp_proxy_on_both_sides(journal):
    with socket.create_server(("127.0.0.1", 0)) as upstream:
        with TcpProxy(journal, *upstream.getsockname()) as proxy:
            with socket.create_connection(("127.0.0.1", proxy.port)):
                proxy.wait_for_connection()
                (link,) = proxy._links.values()
                assert at_once(link.client) and at_once(link.server)


def test_the_http_server_with_and_without_tls(journal, ca):
    with HttpServer(journal, name="plain") as plain:
        with socket.create_connection(("127.0.0.1", plain.port)):
            plain.wait_for_connection()
            assert at_once(plain._peers[0].sock)
    with HttpServer(journal, name="tls", ssl_context=_server_context(ca)) as server:
        context = ssl.create_default_context()
        ca.configure_trust(context)
        with socket.create_connection(("127.0.0.1", server.port)) as raw:
            with context.wrap_socket(raw, server_hostname="localhost"):
                server.wait_for_connection()
                assert at_once(server._peers[0].sock)


def test_the_mqtt_client_proxy_and_broker(journal, ca, tmp_path):
    with Mosquitto(journal, tmp_path / "broker", **broker_files(ca, tmp_path / "broker")) as broker:
        broker.start()
        assert "set_tcp_nodelay true" in broker.config_file.read_text().splitlines()
        with (
            MqttProxy(journal, "localhost", broker.port, server_context=server_context(ca),
                      upstream_context=client_context(ca, "device")) as proxy,
            MqttClient(journal, "localhost", proxy.port, ssl_context=client_context(ca, "device")) as client,
        ):  # fmt: skip
            assert at_once(client._client.socket())
            (link,) = proxy._links.values()
            assert at_once(link.client) and at_once(link.server)


def _server_context(ca) -> ssl.SSLContext:
    context = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
    ca.issue_cert("localhost").configure_cert(context)
    return context
