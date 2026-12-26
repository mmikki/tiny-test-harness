"""Measure what the harness records without loss, and how much it delays the
device, against QUA-1 and QUA-2 (docs/requirements.md, section 5).

Run it in the test container, through scripts/check.sh performance, or:

    python scripts/performance.py [--protocol mqtt|http] [--seconds 60] [--rate 500] [--size 1024]
                                  [--keep DIR] [--json FILE]

**MQTT:** a simulated device publishes messages at a fixed rate, with QoS 1
and mutual TLS, as a real one would behind the harness:

    device ──► MqttProxy ──► Mosquitto ──► MqttClient
    (its own process)   the harness: this process, one journal

Meanwhile a test waits for the last message, so each new record wakes it, as
in a real test. Each message is recorded twice, by the proxy and by the
client, and its acknowledgement once by the proxy.

**HTTP:** ten devices, each with its certificate and one open connection, POST
the same messages in turn, at the same rate in all, to the harness's server. A
test waits for each request and answers it. A device that hasn't got its answer
when its next request is due sends it late, and the delay counts.

    10 devices ──► HttpServer, whose test answers
    (their own process)   the harness: this process, one journal

Once a second, one more device connects anew, POSTs once and leaves. How long
that takes, TLS handshake included, is shown, but has no limit.

QUA-1, nothing lost: read back from the SQLite file, every message is there
exactly once from the proxy and once from the client, in order and unchanged,
with one acknowledgement each. With HTTP, every request is there exactly once
and unchanged, each connection's in order, and so is the answer to each. The
device must also have kept the rate.

QUA-2, little delay: an exchange is a message and its acknowledgement, or a
request and its whole answer, timed by the device from the moment the message
was due, so a harness that falls behind can't hide it. The same exchanges are
first timed on Mosquitto alone, or on a minimal HTTPS server in Python.
The limit is for what the harness adds, but it is checked against the whole
exchange through the harness, which is stricter.

Exit status: 0 if both hold, and 1 if one doesn't. 2 if the exchanges were too
slow while other programs used the computer, or while Mosquitto or the minimal
server alone was too slow as well: that says nothing about the harness. A loss is always 1.
"""

from __future__ import annotations

import argparse
import array
import json
import math
import os
import platform
import resource
import select
import socket
import sqlite3
import ssl
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Iterable, Sequence
from contextlib import closing
from dataclasses import dataclass, field
from pathlib import Path

LIMIT = 0.010  # QUA-2: seconds that 99% of the exchanges may take at most
BASELINE_SECONDS = 15
OTHERS = 0.10  # the share of the processors that other programs may use
LATE = 1.0  # seconds after the last message was due by which all must be acknowledged
SERVER = "localhost"
DEVICES = 10  # with HTTP, each on a connection of its own


def body(number: int, size: int) -> bytes:
    """Message `number`: its number, then bytes that differ between messages."""
    head = b"%010d " % number
    return (
        head
        + bytes((number + i) % 251 for i in range(16)) * ((size - len(head)) // 16)
        + b"." * ((size - len(head)) % 16)
    )


def percentile(values: Sequence[float], share: float) -> float:
    """The smallest value that at least `share` of the values don't exceed."""
    return sorted(values)[max(0, math.ceil(share * len(values)) - 1)]


def problems(found: Iterable[bytes], expected: int, size: int) -> list[str]:
    """What is wrong with the recorded messages: each must be there once, in
    order and unchanged."""
    seen: set[int] = set()
    repeated = changed = disordered = latest = 0
    for data in found:
        try:
            number = int(data[:10])
        except (TypeError, ValueError):
            number = 0
        if not 1 <= number <= expected or data != body(number, size):
            changed += 1
        elif number in seen:
            repeated += 1
        else:
            seen.add(number)
            disordered += number < latest
            latest = max(latest, number)
    counts = {
        "lost": expected - len(seen),
        "repeated": repeated,
        "changed": changed,
        "out of order": disordered,
    }
    return [f"{count} {what}" for what, count in counts.items() if count]


# --- The device, in its own process --------------------------------------------


def device(port: int, files: Path, seconds: float, rate: float, size: int, out: Path) -> None:
    """Publish at the rate, and write each exchange's time to `out`. A message
    due while the broker's receive maximum is used up waits, as MQTT asks,
    and the wait counts."""
    from tiny_test_harness.mqtt_codec import V5, Decoder, Packet, Session, encode

    sock = connect(port, device_context(files))
    sock.setblocking(False)
    session = Session()
    decoder = Decoder(session)
    out_buffer = bytearray()

    def step(timeout: float) -> list[Packet]:
        """Write what waits to be written, and return the packets that came."""
        while out_buffer:
            try:
                del out_buffer[: sock.send(bytes(out_buffer))]
            except (ssl.SSLWantWriteError, ssl.SSLWantReadError):
                break
        if not sock.pending():
            select.select([sock], [sock] if out_buffer else [], [], max(0.0, timeout))
        try:
            data = sock.recv(65536)
        except (ssl.SSLWantReadError, ssl.SSLWantWriteError):
            return []
        if not data:
            raise ConnectionError("the server closed the connection")
        return decoder.feed(data)

    greeting = Packet("CONNECT", {"protocol_level": V5, "client_id": "load", "keep_alive": 0})
    session.version = V5
    out_buffer += encode(greeting)
    answers: list[Packet] = []
    while not answers:
        answers = step(10)
    connack = answers[0]
    if connack.type != "CONNACK" or connack.fields["reason_code"]:
        raise ConnectionError(f"not accepted: {connack}")
    window = connack.fields.get("properties", {}).get("receive_maximum", 65535)

    count = int(seconds * rate)
    messages = [body(number, size) for number in range(1, count + 1)] if count * size < 10_000_000 else None
    due = array.array("d", bytes(8 * count))
    taken = array.array("d", bytes(8 * count))
    sent = acknowledged = 0
    start = time.monotonic() + 0.1
    while acknowledged < count:
        now = time.monotonic()
        while sent < count and sent - acknowledged < window and start + sent / rate <= now:
            due[sent] = start + sent / rate
            sent += 1
            payload = messages[sent - 1] if messages else body(sent, size)
            topic = "load/last" if sent == count else "load/data"
            fields = {"topic": topic, "qos": 1, "packet_id": (sent - 1) % 65535 + 1, "payload": payload}
            out_buffer += encode(Packet("PUBLISH", fields))
        blocked = sent == count or sent - acknowledged >= window
        for packet in step(5.0 if blocked else start + sent / rate - time.monotonic()):
            if packet.type != "PUBACK" or packet.fields["packet_id"] != acknowledged % 65535 + 1:
                raise ConnectionError(f"expected the acknowledgement of message {acknowledged + 1}, got {packet}")
            taken[acknowledged] = time.monotonic() - due[acknowledged]
            acknowledged += 1
        if time.monotonic() > start + count / rate + 60:
            raise TimeoutError(f"{count - acknowledged} messages not acknowledged a minute after the last was due")
    finished = time.monotonic()
    out.write_bytes(taken.tobytes())
    print(json.dumps({"sent": count, "seconds": finished - start, "late": finished - (start + (count - 1) / rate)}))


def answer_to(number: int) -> bytes:
    """The body of the answer to request `number`."""
    return b"received %010d" % number


def post(number: int, size: int) -> bytes:
    head = f"POST /load HTTP/1.1\r\nHost: {SERVER}\r\nContent-Length: {size}\r\n\r\n"
    return head.encode() + body(number, size)


def whole(data: bytes) -> bytes | None:
    """The body of an HTTP answer once all of it has come, or None before."""
    head, end, content = data.partition(b"\r\n\r\n")
    if not end:
        return None
    status, *lines = head.split(b"\r\n")
    headers = dict(line.lower().split(b": ", 1) for line in lines)
    if status.split()[1] != b"200":
        raise ConnectionError(f"expected 200, got {status!r}")
    length = int(headers[b"content-length"])
    return content[:length] if len(content) >= length else None


def device_context(files: Path) -> ssl.SSLContext:
    context = ssl.create_default_context(cafile=str(files / "ca.pem"))
    context.load_cert_chain(files / "device.pem", files / "device.key")
    return context


def connect(port: int, context: ssl.SSLContext) -> ssl.SSLSocket:
    sock = context.wrap_socket(socket.create_connection(("127.0.0.1", port), 10), server_hostname=SERVER)
    sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
    return sock


def http_devices(port: int, files: Path, seconds: float, rate: float, size: int, out: Path) -> None:
    """Ten devices POST in turn, each on its own open connection, and write
    each exchange's time to `out`."""
    context = device_context(files)
    socks = [connect(port, context) for _ in range(DEVICES)]
    for sock in socks:
        sock.setblocking(False)
    count = int(seconds * rate)
    taken = array.array("d", bytes(8 * count))
    busy: list[int | None] = [None] * DEVICES  # the request that each one waits for the answer to
    following = list(range(1, DEVICES + 1))  # each one's next request
    received = [b""] * DEVICES
    done = 0
    start = time.monotonic() + 0.1

    def due(number: int) -> float:
        return start + (number - 1) / rate

    while done < count:
        now = time.monotonic()
        for n, sock in enumerate(socks):
            if busy[n] is None and following[n] <= count and due(following[n]) <= now:
                busy[n], following[n] = following[n], following[n] + DEVICES
                sent = sock.send(post(busy[n], size))
                if sent < size:  # the connection's buffer holds far more than one request
                    raise ConnectionError("the request couldn't be written at once")
        waiting = [due(following[n]) for n in range(DEVICES) if busy[n] is None and following[n] <= count]
        timeout = min(waiting) - time.monotonic() if waiting else 5.0
        readable = [sock for sock in socks if sock.pending()]
        if not readable:
            readable = select.select(socks, [], [], max(0.0, timeout))[0]
        for sock in readable:
            n = socks.index(sock)
            try:
                data = sock.recv(65536)
            except (ssl.SSLWantReadError, ssl.SSLWantWriteError):
                continue
            if not data:
                raise ConnectionError("the server closed the connection")
            received[n] += data
            answer = whole(received[n])
            if answer is None:
                continue
            number = busy[n]
            if number is None or answer != answer_to(number):
                raise ConnectionError(f"expected the answer to request {number}, got {answer!r}")
            taken[number - 1] = time.monotonic() - due(number)
            busy[n], received[n] = None, b""
            done += 1
        if time.monotonic() > due(count) + 60:
            raise TimeoutError(f"{count - done} requests not answered a minute after the last was due")
    finished = time.monotonic()
    out.write_bytes(taken.tobytes())
    print(json.dumps({"sent": count, "seconds": finished - start, "late": finished - due(count)}))


def http_newcomers(port: int, files: Path, seconds: float, first: int, size: int, out: Path) -> None:
    """Once a second: connect, POST, and leave. The requests are numbered from `first`."""
    context = device_context(files)
    count = int(seconds)
    taken = array.array("d")
    start = time.monotonic() + 0.1
    for n in range(count):
        time.sleep(max(0.0, start + n - time.monotonic()))
        with connect(port, context) as sock:
            sock.sendall(post(first + n, size))
            data = b""
            while (answer := whole(data)) is None:
                part = sock.recv(65536)
                if not part:
                    raise ConnectionError("the server closed the connection")
                data += part
            taken.append(time.monotonic() - (start + n))
        if answer != answer_to(first + n):
            raise ConnectionError(f"expected the answer to request {first + n}, got {answer!r}")
    out.write_bytes(taken.tobytes())
    print(json.dumps({"sent": count}))


def minimal_server(files: Path) -> None:
    """The least a Python server with a thread for each connection does, to
    compare the harness with: read each request and answer it. Prints its port,
    and runs until it is stopped."""
    context = server_context(files)

    def serve(raw: socket.socket) -> None:
        raw.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        with context.wrap_socket(raw, server_side=True) as sock:
            data = b""
            while part := sock.recv(65536):
                data += part
                head, end, content = data.partition(b"\r\n\r\n")
                if not end or len(content) < int(head.lower().split(b"content-length: ")[1].split(b"\r\n")[0]):
                    continue
                answer = answer_to(int(content[:10]))
                sock.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: %d\r\n\r\n" % len(answer) + answer)
                data = b""

    with socket.create_server(("127.0.0.1", 0)) as listener:
        print(listener.getsockname()[1], flush=True)
        while True:
            threading.Thread(target=serve, args=(listener.accept()[0],), daemon=True).start()


def run_role(role: str, port: int, files: Path, seconds: float, args: argparse.Namespace) -> subprocess.Popen[str]:
    command = [sys.executable, __file__, "--role", role, "--port", str(port), "--files", str(files),
               "--seconds", str(seconds), "--rate", str(args.rate), "--size", str(args.size)]  # fmt: skip
    return subprocess.Popen(command, stdout=subprocess.PIPE, text=True)


def result(process: subprocess.Popen[str], times_file: Path) -> tuple[dict, array.array[float]]:
    output, _ = process.communicate(timeout=120)
    if process.returncode:
        raise SystemExit(f"the simulated device failed with exit status {process.returncode}")
    times = array.array("d")
    times.frombytes(times_file.read_bytes())
    return json.loads(output), times


# --- The harness ----------------------------------------------------------------


def describe(name: str, times: Sequence[float]) -> str:
    shares = ((0.5, "median"), (0.99, "99%"), (0.999, "99.9%"))
    figures = [f"{label} {percentile(times, share) * 1000:.2f}" for share, label in shares]
    return f"  {name:<22} {', '.join(figures)}, slowest {max(times) * 1000:.2f} ms"


class Processors:
    """How much of the processors that this process may use other programs
    took. /proc/stat counts the whole computer's, in a container too."""

    def __init__(self) -> None:
        self.start = self._now()

    @staticmethod
    def _now() -> tuple[float, float, float]:
        allowed = {f"cpu{n}" for n in os.sched_getaffinity(0)}
        total = idle = 0
        for line in Path("/proc/stat").read_text().splitlines():
            name, *ticks = line.split()
            if name in allowed:
                counts = [int(n) for n in ticks[:8]]
                total += sum(counts)
                idle += counts[3] + counts[4]  # idle, and waiting for a disk
        used = [resource.getrusage(who) for who in (resource.RUSAGE_SELF, resource.RUSAGE_CHILDREN)]
        tick = os.sysconf("SC_CLK_TCK")
        return total / tick, (total - idle) / tick, sum(u.ru_utime + u.ru_stime for u in used)

    def others(self) -> float:
        """Since the start, once the broker and the device have ended."""
        total, busy, own = (now - then for now, then in zip(self._now(), self.start, strict=True))
        return max(0.0, busy - own) / total


def waited() -> float:
    """The seconds that this process's running threads have been ready to run
    but had no processor, all together."""
    total = 0
    for path in Path("/proc/self/task").glob("*/schedstat"):
        try:
            total += int(path.read_text().split()[1])
        except (OSError, IndexError):  # the thread has just ended, or the kernel doesn't count it
            continue
    return total / 1e9


def environment() -> dict[str, object]:
    """What the figures depend on, apart from the harness."""
    model = next((line.split(":", 1)[1].strip() for line in Path("/proc/cpuinfo").read_text().splitlines()
                  if line.startswith("model name")), platform.machine())  # fmt: skip
    broker = subprocess.run(["mosquitto-test", "-h"], capture_output=True, text=True).stdout.splitlines()
    return {
        "processor": model,
        "processors": sorted(os.sched_getaffinity(0)),
        "kernel": platform.release(),
        "python": platform.python_version(),
        "broker": broker[0] if broker else "unknown",
    }


def verdict(
    lost: bool, late: bool, p99: float, p99_alone: float, others: float, alone: str = "Mosquitto"
) -> tuple[int, str]:
    """The exit status, and why."""
    if lost:
        return 1, "NOT MET: records are missing or wrong"
    if not late and p99 <= LIMIT:
        return 0, "both hold"
    if p99_alone > LIMIT:
        return 2, f"not settled: {alone} alone was slower than the limit too"
    if others > OTHERS:
        return 2, f"not settled: other programs used {others:.0%} of the processors, so run it again when they don't"
    return 1, "NOT MET: too slow"


def certificates(files: Path) -> None:
    import trustme

    ca = trustme.CA()
    ca.cert_pem.write_to_path(files / "ca.pem")
    for name, identity in (("server", SERVER), ("device", "device.test"), ("cloud", "cloud.test")):
        issued = ca.issue_cert(identity, common_name=identity)
        issued.cert_chain_pems[0].write_to_path(files / f"{name}.pem")
        issued.private_key_pem.write_to_path(files / f"{name}.key")


def server_context(files: Path) -> ssl.SSLContext:
    """A server that asks for the device's certificate."""
    context = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH, cafile=str(files / "ca.pem"))
    context.load_cert_chain(files / "server.pem", files / "server.key")
    context.verify_mode = ssl.CERT_REQUIRED
    return context


@dataclass
class Measured:
    """What one run gave: the exchanges' times without and with the harness,
    and what is wrong with the records."""

    alone: Sequence[float]
    through: Sequence[float]
    late: float  # seconds behind the rate at the end
    waited: float
    others: float
    lost: list[str] = field(default_factory=list)
    records: int = 0
    newcomers: tuple[Sequence[float], Sequence[float]] | None = None


def measure_mqtt(files: Path, path: Path, args: argparse.Namespace) -> Measured:
    from tiny_test_harness.journal import Journal
    from tiny_test_harness.mqtt import Mosquitto, MqttClient
    from tiny_test_harness.mqtt_proxy import MqttProxy

    def client(name: str) -> ssl.SSLContext:
        context = ssl.create_default_context(cafile=str(files / "ca.pem"))
        context.load_cert_chain(files / f"{name}.pem", files / f"{name}.key")
        return context

    count = int(args.seconds * args.rate)
    times = files / "times"
    processors = Processors()
    journal = Journal(path)
    broker = Mosquitto(journal, files / "mosquitto", certfile=files / "server.pem", keyfile=files / "server.key",
                       cafile=files / "ca.pem", persistence=False)  # fmt: skip
    try:
        with broker:
            broker.start()
            short = min(args.seconds, BASELINE_SECONDS)
            _, alone = result(run_role("mqtt", broker.port, files, short, args), times)
            with (
                MqttClient(journal, SERVER, broker.port, subscribe=["load/#"], ssl_context=client("cloud")) as cloud,
                MqttProxy(journal, SERVER, broker.port, server_context=server_context(files),
                          upstream_context=client("device"), upstream_server_name=SERVER) as proxy,
            ):  # fmt: skip
                process = run_role("mqtt", proxy.port, files, args.seconds, args)
                cloud.wait_for_publish("load/last", timeout=args.seconds + 70)
                kept, through = result(process, times)
                journal.check()
                stood_by = waited()
    finally:
        journal.close()
    measured = Measured(alone, through, kept["late"], stood_by, processors.others())

    with closing(sqlite3.connect(path)) as db:
        recorded = "SELECT body FROM records WHERE channel = ? AND type = ? AND direction = 'inbound' {} ORDER BY seq"
        publishes = "AND json_extract(attributes, '$.packet') = 'PUBLISH'"
        measured.lost = [
            f"{problem} at the {where}"
            for where, rows in (
                ("proxy", db.execute(recorded.format(publishes), ("mqtt", "mqtt.packet"))),
                ("client", db.execute(recorded.format(""), ("cloud", "mqtt.publish"))),
            )
            for problem in problems((row[0] for row in rows), count, args.size)
        ]
        acknowledgements = db.execute(
            "SELECT count(*) FROM records"
            " WHERE channel = 'mqtt' AND direction = 'outbound' AND json_extract(attributes, '$.packet') = 'PUBACK'"
        ).fetchone()[0]
        if acknowledgements != count:
            measured.lost.append(f"{acknowledgements} acknowledgements at the proxy instead of {count}")
        measured.records = db.execute("SELECT count(*) FROM records").fetchone()[0]
    return measured


def http_problems(db: sqlite3.Connection, expected: int, size: int) -> list[str]:
    """What is wrong with the recorded requests and answers: each request must
    be there once and unchanged, each connection's in order, and answered once."""
    # Requests on different connections may arrive in any order.
    requests = db.execute("SELECT body FROM records WHERE type = 'http.request' ORDER BY body")
    wrong = [f"{problem} requests" for problem in problems((row[0] for row in requests), expected, size)]
    disordered = 0
    latest: dict[str, bytes] = {}
    for connection, number in db.execute(
        "SELECT connection_id, substr(body, 1, 10) FROM records WHERE type = 'http.request' ORDER BY seq"
    ):
        number = number or b""
        disordered += number < latest.get(connection, b"")
        latest[connection] = max(number, latest.get(connection, b""))
    if disordered:
        wrong.append(f"{disordered} requests out of order on their connection")
    answered: set[bytes] = set()
    amiss = 0
    for request, answer, status in db.execute(
        "SELECT substr(q.body, 1, 10), a.body, json_extract(a.attributes, '$.status') FROM records a"
        " LEFT JOIN records q ON q.run_id = a.run_id AND q.seq = a.related_to WHERE a.type = 'http.response'"
    ):
        if status != 200 or not request or answer != b"received " + request or request in answered:
            amiss += 1
        else:
            answered.add(request)
    if amiss:
        wrong.append(f"{amiss} answers changed, repeated or to no request")
    if len(answered) != expected:
        wrong.append(f"{expected - len(answered)} answers lost")
    return wrong


def measure_http(files: Path, path: Path, args: argparse.Namespace) -> Measured:
    from tiny_test_harness.http_server import HttpServer
    from tiny_test_harness.journal import Journal

    def start(port: int, seconds: float) -> list[subprocess.Popen[str]]:
        return [run_role(role, port, files, seconds, args) for role in ("http", "newcomers")]

    def finish(devices: list[subprocess.Popen[str]]) -> tuple[dict, Sequence[float], Sequence[float]]:
        kept, times = result(devices[0], files / "times")
        return kept, times, result(devices[1], files / "newcomers")[1]

    processors = Processors()
    minimal = run_role("server", 0, files, 0, args)
    try:
        assert minimal.stdout
        port = int(minimal.stdout.readline())
        _, alone, alone_new = finish(start(port, min(args.seconds, BASELINE_SECONDS)))
    finally:
        minimal.terminate()
        minimal.communicate()

    count = int(args.seconds * args.rate) + int(args.seconds)
    journal = Journal(path)
    try:
        with HttpServer(journal, ssl_context=server_context(files)) as server:
            devices = start(server.port, args.seconds)
            for _ in range(count):
                request = server.wait_for_http_request(timeout=60)
                request.respond(200, body=answer_to(int(request.body[:10])))
            kept, through, through_new = finish(devices)
            journal.check()
            stood_by = waited()
    finally:
        journal.close()
    measured = Measured(alone, through, kept["late"], stood_by, processors.others())
    measured.newcomers = alone_new, through_new
    with closing(sqlite3.connect(path)) as db:
        measured.lost = http_problems(db, count, args.size)
        measured.records = db.execute("SELECT count(*) FROM records").fetchone()[0]
    return measured


def measure(files: Path, args: argparse.Namespace) -> int:
    certificates(files)
    path = files / "performance.db"
    if args.protocol == "http":
        found, name, sent, ends = measure_http(files, path, args), "a minimal server", "requests", "its whole answer"
    else:
        found, name, sent, ends = measure_mqtt(files, path, args), "Mosquitto", "messages", "its acknowledgement"

    through = found.through
    count = len(through)
    tenth = max(1, count // 10)
    p99, p99_alone = percentile(through, 0.99), percentile(found.alone, 0.99)
    memory = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss * 1024
    print(
        f"{count} {sent} of {args.size} bytes, {args.rate:g} a second for {args.seconds:g} s: {found.records} records"
    )
    print(f"an exchange, from when the {sent[:-1]} was due to {ends}:")
    print(describe(f"{name} alone", found.alone))
    print(describe("through the harness", through))
    print(describe("  its first tenth", through[:tenth]))
    print(describe("  its last tenth", through[-tenth:]))
    if found.newcomers:
        print("the same on a new connection each time, one a second, with its TLS handshake (no limit):")
        for label, times in zip((f"{name} alone", "through the harness"), found.newcomers, strict=True):
            print(describe(label, times))
    print(f"the harness's memory {memory / 1e6:.0f} MB, its journal {path.stat().st_size / 1e6:.0f} MB")

    late = found.late > LATE
    behind = f", but {found.late:.1f} s behind the rate at the end" if late else ""
    print(f"QUA-1  {', '.join(found.lost) or 'nothing lost'}{behind}")
    print(f"QUA-2  99% of the exchanges within {p99 * 1000:.2f} ms, limit {LIMIT * 1000:g} ms")
    others = found.others
    print(f"other programs used {others:.0%} of the processors, and the harness waited {found.waited:.1f} s for one")
    status, why = verdict(bool(found.lost), late, p99, p99_alone, others, name)
    print(why)
    if args.json:
        figures = {"protocol": args.protocol, "seconds": args.seconds, "rate": args.rate, "size": args.size,
                   "wrong": found.lost, "late": late,
                   "p50": percentile(through, 0.5), "p99": p99, "p999": percentile(through, 0.999),
                   "slowest": max(through), "alone_p99": p99_alone, "memory": memory, "others": found.others,
                   "waited": found.waited, "status": status, "environment": environment()}  # fmt: skip
        args.json.write_text(json.dumps(figures, indent=1))
    return status


def main() -> int:
    parser = argparse.ArgumentParser(description="Measure QUA-1 and QUA-2.")
    parser.add_argument("--protocol", choices=("mqtt", "http"), default="mqtt")
    parser.add_argument("--seconds", type=float, default=60)
    parser.add_argument("--rate", type=float, default=500)
    parser.add_argument("--size", type=int, default=1024)
    parser.add_argument("--keep", type=Path, help="keep the journal in this directory")
    parser.add_argument("--json", type=Path, help="also write the figures to this file")
    parser.add_argument("--role", choices=("mqtt", "http", "newcomers", "server"), help=argparse.SUPPRESS)
    parser.add_argument("--port", type=int, help=argparse.SUPPRESS)
    parser.add_argument("--files", type=Path, help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.role == "server":
        minimal_server(args.files)
    elif args.role == "newcomers":
        first = int(args.seconds * args.rate) + 1  # after the ten devices' numbers
        http_newcomers(args.port, args.files, args.seconds, first, args.size, args.files / "newcomers")
    elif args.role:
        run = http_devices if args.role == "http" else device
        run(args.port, args.files, args.seconds, args.rate, args.size, args.files / "times")
    if args.role:
        return 0
    if args.keep:
        args.keep.mkdir(parents=True, exist_ok=True)
        return measure(args.keep, args)
    with tempfile.TemporaryDirectory() as directory:
        return measure(Path(directory), args)


if __name__ == "__main__":
    sys.exit(main())
