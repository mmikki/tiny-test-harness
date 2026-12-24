"""Fixtures for testing the example telemetry uploader.

The journal fixtures come from tiny_test_harness.pytest_plugin, which pytest
loads through the package's entry point.
"""

from __future__ import annotations

import socket
import ssl
import subprocess
import sys
import time
from pathlib import Path

import pytest
import trustme

from tiny_test_harness import Directory, ExpectationFailed, HttpServer, Journal, Record
from tiny_test_harness.tcp_proxy import reserve

UPLOADER = Path(__file__).parent.parent / "examples" / "telemetry_uploader" / "uploader.py"
UPLOADER_TIMEOUT = 1.0  # seconds, for each connection and read


@pytest.fixture
def http_server1(journal):
    with HttpServer(journal, name="cloud") as server:
        yield server


@pytest.fixture(scope="session")
def ca():
    return trustme.CA()


@pytest.fixture
def ca_file(ca, tmp_path):
    path = tmp_path / "ca.pem"
    ca.cert_pem.write_to_path(path)
    return path


@pytest.fixture
def https_server1(journal, ca):
    context = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
    ca.issue_cert("localhost").configure_cert(context)
    with HttpServer(journal, name="cloud", ssl_context=context) as server:
        yield server


@pytest.fixture
def spool(journal, tmp_path):
    """The directory where another application leaves telemetry files."""
    path = tmp_path / "spool"
    path.mkdir()
    with Directory(journal, path, name="spool", pattern="*.json") as directory:
        yield directory


class Uploader:
    """Runs the uploader as a separate process."""

    def __init__(self, journal: Journal, spool: Directory):
        self.journal = journal
        self.spool = spool
        self._process: subprocess.Popen | None = None

    def start(self, url: str, ca_file: Path | None = None) -> Record:
        command = [sys.executable, str(UPLOADER), "--spool", str(self.spool.path)]
        command += ["--url", url, "--interval", "0.1", "--timeout", str(UPLOADER_TIMEOUT)]
        if ca_file:
            command += ["--ca-file", str(ca_file)]

        def launch() -> None:
            self._process = subprocess.Popen(command)

        return self.journal.append_after(launch, "lifecycle", "dut.start", channel="dut")

    def stop(self) -> None:
        if self._process is None:
            return
        exit_code = self._process.poll()
        if exit_code is None:
            self._process.terminate()
            try:
                self._process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self._process.kill()
                self._process.wait()
        self.journal.append("lifecycle", "dut.stop", channel="dut")
        if exit_code is not None:
            raise ExpectationFailed(f"uploader exited unexpectedly with code {exit_code}")


@pytest.fixture
def uploader(journal, spool):
    uploader = Uploader(journal, spool)
    yield uploader
    uploader.stop()


@pytest.fixture
def plain_mosquitto(tmp_path):
    """A Mosquitto broker on plain TCP that allows anonymous clients. Yields its port."""
    reserved = reserve()
    port = reserved.getsockname()[1]
    config = tmp_path / "mosquitto.conf"
    config.write_text(f"listener {port} 127.0.0.1\nallow_anonymous true\n")
    process = subprocess.Popen(["mosquitto-test", "-c", str(config)],
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)  # fmt: skip
    deadline = time.monotonic() + 5
    while True:
        try:
            socket.create_connection(("127.0.0.1", port), timeout=1).close()
            break
        except OSError:
            if time.monotonic() > deadline:
                raise
            time.sleep(0.05)
    yield port
    process.terminate()
    process.wait(5)
    reserved.close()
