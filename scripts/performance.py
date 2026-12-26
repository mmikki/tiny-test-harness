"""Measure what the harness records without loss, and how much it delays the
device, against QUA-1 and QUA-2 (docs/requirements.md, section 5).

Run it in the test container, through scripts/check.sh performance, or:

    python scripts/performance.py [--seconds 60] [--rate 500] [--size 1024] [--keep DIR] [--json FILE]

A simulated device publishes messages at a fixed rate, with QoS 1 and mutual
TLS, as a real one would behind the harness:

    device ──► MqttProxy ──► Mosquitto ──► MqttClient
    (its own process)   the harness: this process, one journal

Meanwhile a test waits for the last message, so each new record wakes it, as
in a real test. Each message is recorded twice, by the proxy and by the
client, and its acknowledgement once by the proxy.

QUA-1, nothing lost: read back from the SQLite file, every message is there
exactly once from the proxy and once from the client, in order and unchanged,
with one acknowledgement each. The device must also have kept the rate.

QUA-2, little delay: an exchange is a message and its acknowledgement, timed
by the device from the moment the message was due, so a harness that falls
behind can't hide it. The same exchanges are first timed on Mosquitto alone.
The limit is for what the harness adds, but it is checked against the whole
exchange through the harness, which is stricter.

Exit status: 0 if both hold, and 1 if one doesn't. 2 if the exchanges were too
slow while other programs used the computer, or while Mosquitto alone was too
slow as well: that says nothing about the harness. A loss is always 1.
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
import time
from collections.abc import Iterable, Sequence
from pathlib import Path

LIMIT = 0.010  # QUA-2: seconds that 99% of the exchanges may take at most
BASELINE_SECONDS = 15
OTHERS = 0.10  # the share of the processors that other programs may use
LATE = 1.0  # seconds after the last message was due by which all must be acknowledged
SERVER = "localhost"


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

    context = ssl.create_default_context(cafile=str(files / "ca.pem"))
    context.load_cert_chain(files / "device.pem", files / "device.key")
    sock = context.wrap_socket(socket.create_connection(("127.0.0.1", port), 10), server_hostname=SERVER)
    sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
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

    connect = Packet("CONNECT", {"protocol_level": V5, "client_id": "load", "keep_alive": 0})
    session.version = V5
    out_buffer += encode(connect)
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


def run_device(port: int, files: Path, seconds: float, args: argparse.Namespace) -> subprocess.Popen[str]:
    command = [sys.executable, __file__, "--device", str(port), "--files", str(files), "--seconds", str(seconds),
               "--rate", str(args.rate), "--size", str(args.size)]  # fmt: skip
    return subprocess.Popen(command, stdout=subprocess.PIPE, text=True)


def result(process: subprocess.Popen[str], files: Path) -> tuple[dict, array.array[float]]:
    output, _ = process.communicate(timeout=120)
    if process.returncode:
        raise SystemExit(f"the simulated device failed with exit status {process.returncode}")
    times = array.array("d")
    times.frombytes((files / "times").read_bytes())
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


def verdict(lost: bool, late: bool, p99: float, p99_alone: float, others: float) -> tuple[int, str]:
    """The exit status, and why."""
    if lost:
        return 1, "NOT MET: records are missing or wrong"
    if not late and p99 <= LIMIT:
        return 0, "both hold"
    if p99_alone > LIMIT:
        return 2, "not settled: Mosquitto alone was slower than the limit too"
    if others > OTHERS:
        return 2, f"not settled: other programs used {others:.0%} of the processors, so run it again when they don't"
    return 1, "NOT MET: too slow"


def measure(files: Path, args: argparse.Namespace) -> int:
    import trustme

    from tiny_test_harness.journal import Journal
    from tiny_test_harness.mqtt import Mosquitto, MqttClient
    from tiny_test_harness.mqtt_proxy import MqttProxy

    ca = trustme.CA()
    ca.cert_pem.write_to_path(files / "ca.pem")
    for name, identity in (("broker", SERVER), ("device", "device.test"), ("cloud", "cloud.test")):
        issued = ca.issue_cert(identity, common_name=identity)
        issued.cert_chain_pems[0].write_to_path(files / f"{name}.pem")
        issued.private_key_pem.write_to_path(files / f"{name}.key")

    def client(name: str) -> ssl.SSLContext:
        context = ssl.create_default_context(cafile=str(files / "ca.pem"))
        context.load_cert_chain(files / f"{name}.pem", files / f"{name}.key")
        return context

    server = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH, cafile=str(files / "ca.pem"))
    server.load_cert_chain(files / "broker.pem", files / "broker.key")
    server.verify_mode = ssl.CERT_REQUIRED

    count = int(args.seconds * args.rate)
    processors = Processors()
    path = files / "performance.db"
    journal = Journal(path)
    broker = Mosquitto(journal, files / "mosquitto", certfile=files / "broker.pem", keyfile=files / "broker.key",
                       cafile=files / "ca.pem", persistence=False)  # fmt: skip
    try:
        with broker:
            broker.start()
            _, alone = result(run_device(broker.port, files, min(args.seconds, BASELINE_SECONDS), args), files)
            with (
                MqttClient(journal, SERVER, broker.port, subscribe=["load/#"], ssl_context=client("cloud")) as cloud,
                MqttProxy(journal, SERVER, broker.port, server_context=server, upstream_context=client("device"),
                          upstream_server_name=SERVER) as proxy,
            ):  # fmt: skip
                process = run_device(proxy.port, files, args.seconds, args)
                cloud.wait_for_publish("load/last", timeout=args.seconds + 70)
                kept, through = result(process, files)
                journal.check()
                stood_by = waited()
    finally:
        journal.close()
    others = processors.others()

    db = sqlite3.connect(path)
    recorded = "SELECT body FROM records WHERE channel = ? AND type = ? AND direction = 'inbound' {} ORDER BY seq"
    publishes = "AND json_extract(attributes, '$.packet') = 'PUBLISH'"
    lost = [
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
        lost.append(f"{acknowledgements} acknowledgements at the proxy instead of {count}")
    records = db.execute("SELECT count(*) FROM records").fetchone()[0]
    db.close()

    tenth = max(1, count // 10)
    p99, p99_alone = percentile(through, 0.99), percentile(alone, 0.99)
    memory = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss * 1024
    print(f"{count} messages of {args.size} bytes, {args.rate:g} a second for {args.seconds:g} s: {records} records")
    print("an exchange, from when the message was due to its acknowledgement:")
    print(describe("Mosquitto alone", alone))
    print(describe("through the harness", through))
    print(describe("  its first tenth", through[:tenth]))
    print(describe("  its last tenth", through[-tenth:]))
    print(f"the harness's memory {memory / 1e6:.0f} MB, its journal {path.stat().st_size / 1e6:.0f} MB")

    late = kept["late"] > LATE
    behind = f", but {kept['late']:.1f} s behind the rate at the end" if late else ""
    print(f"QUA-1  {', '.join(lost) or 'nothing lost'}{behind}")
    print(f"QUA-2  99% of the exchanges within {p99 * 1000:.2f} ms, limit {LIMIT * 1000:g} ms")
    print(f"other programs used {others:.0%} of the processors, and the harness waited {stood_by:.1f} s for one")
    status, why = verdict(bool(lost), late, p99, p99_alone, others)
    print(why)
    if args.json:
        figures = {"seconds": args.seconds, "rate": args.rate, "size": args.size, "wrong": lost, "late": late,
                   "p50": percentile(through, 0.5), "p99": p99, "p999": percentile(through, 0.999),
                   "slowest": max(through), "alone_p99": p99_alone, "memory": memory, "others": others,
                   "waited": stood_by, "status": status, "environment": environment()}  # fmt: skip
        args.json.write_text(json.dumps(figures, indent=1))
    return status


def main() -> int:
    parser = argparse.ArgumentParser(description="Measure QUA-1 and QUA-2.")
    parser.add_argument("--seconds", type=float, default=60)
    parser.add_argument("--rate", type=float, default=500)
    parser.add_argument("--size", type=int, default=1024)
    parser.add_argument("--keep", type=Path, help="keep the journal in this directory")
    parser.add_argument("--json", type=Path, help="also write the figures to this file")
    parser.add_argument("--device", type=int, help=argparse.SUPPRESS)  # the port: run as the device
    parser.add_argument("--files", type=Path, help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.device:
        device(args.device, args.files, args.seconds, args.rate, args.size, args.files / "times")
        return 0
    if args.keep:
        args.keep.mkdir(parents=True, exist_ok=True)
        return measure(args.keep, args)
    with tempfile.TemporaryDirectory() as directory:
        return measure(Path(directory), args)


if __name__ == "__main__":
    sys.exit(main())
