"""T10 without the harness, for comparison (docs/history/evaluation.md)."""

from __future__ import annotations

import hashlib
import json
import ssl
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from .conftest import COMMANDS, RESPONSES, STATUS
from .test_gateway_plain import collect, values, write_reading


def serve_bundle(ca, content: bytes) -> tuple[ThreadingHTTPServer, list]:
    """Serve `content` at any path over HTTPS with mutual TLS. Requests are
    recorded as (path, Range header)."""
    requests = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            requests.append((self.path, self.headers.get("Range")))
            self.send_response(200)
            self.send_header("Content-Length", str(len(content)))
            self.end_headers()
            self.wfile.write(content)

        def log_message(self, *args) -> None:
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    context = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
    ca.issue_cert("localhost").configure_cert(context)
    ca.configure_trust(context)
    context.verify_mode = ssl.CERT_REQUIRED
    server.socket = context.wrap_socket(server.socket, server_side=True)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, requests


def test_t10_plain(gateway, subscriber, spool_dir, tmp_path, comparison_ca):
    config = tmp_path / "state" / "config.json"
    config.write_text(json.dumps({"batch_interval": 0.5}))
    inode = config.stat().st_ino
    gateway.start()
    while json.loads(subscriber.next(STATUS).payload)["state"] != "online":
        pass

    content = json.dumps({"batch_max_readings": 3, "batch_interval": 0.2}).encode()
    server, requests = serve_bundle(comparison_ca, content)
    try:
        url = f"https://localhost:{server.server_port}/bundles/c2.json"
        args = {"url": url, "sha256": hashlib.sha256(content).hexdigest(),
                "size": len(content), "target": "config"}  # fmt: skip
        command = {"request_id": "c-1", "command": "install_bundle", "args": args}
        subscriber.client.publish(COMMANDS, json.dumps(command), qos=1)
        assert json.loads(subscriber.next(RESPONSES).payload)["status"] == "accepted"
        assert json.loads(subscriber.next(RESPONSES).payload)["status"] == "done"
    finally:
        server.shutdown()
    assert requests == [("/bundles/c2.json", None)]
    assert config.read_bytes() == content
    assert config.stat().st_ino != inode, "config.json was written in place"

    for i in range(1, 8):
        write_reading(spool_dir, i)
    batches = collect(subscriber, set(range(1, 8)))
    assert max(len(values(b)) for b in batches) == 3
