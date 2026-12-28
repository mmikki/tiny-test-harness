"""Draw one test as a sequence diagram, in a self-contained HTML page.

    python -m tiny_test_harness.reports.sequence harness.db t16 -o t16.html

Each record becomes a step: an arrow between participants, a note on one
participant, or an action the test took. Recorded checks (expect.passed,
expect.failed and expect.inconclusive) are drawn on the step they were based on.

The diagram shows what the harness saw. Its rules are heuristics:
  - The DUT is the channel with a dut.started record.
  - A TCP proxy whose upstream port is a broker's port is drawn as that broker.
  - MQTT messages that a harness client receives are drawn from the DUT, via
    the broker. The journal does not record who published them.
  - Broker log lines name the client. Names starting "harness-" are harness
    clients; any other name is the DUT.
"""

from __future__ import annotations

import argparse
import ast
import json
import re
from collections import defaultdict
from contextlib import closing
from dataclasses import asdict, dataclass, field
from http import HTTPStatus
from pathlib import Path
from typing import Any

from ..journal import Record
from . import _cbor, _db

__all__ = ["WORDS", "build", "mermaid", "render", "test_source"]

TEMPLATE = Path(__file__).with_name("sequence.html")
MAX_PREVIEW = 6000
# Log event attributes that every event has, so they say nothing in a label.
_COMMON_LOG_FIELDS = {"time", "level", "event", "device_id"}
_ABOUT = "about"  # an explanation of the event, for the reader (LOG-10)
_PEER_FIELDS = {"to", "from", "message"}  # a message between two participants (LOG-9)
# Each program's log is read by itself, so a receiver's event may be recorded
# just before its sender's. Further apart, they are two messages.
_SWAPPED_WITHIN = 1.0  # seconds


# Stands in the device's place in a test without one, such as a test of a
# server: whatever connected to the servers, or wrote the files.
OTHER_SIDE = "(other side)"


@dataclass
class Participant:
    id: str
    label: str
    role: str
    side: str  # "left", "dut", "other" (in the device's place) or "right"
    first_seq: int


@dataclass
class Step:
    seq: int
    t: float  # seconds from the start of the test function
    kind: str  # "arrow", "note", "action" or "marker"
    source: str | None
    target: str | None = None
    label: str = ""
    detail: str = ""
    style: str = "dut"  # dut, stimulus, rejected, fault, warn, infra
    reply: bool = False
    via: str | None = None
    phase: str = "test"  # setup, test or teardown
    group: str = ""  # "" is always shown; others are shown on request
    checks: list[dict[str, Any]] = field(default_factory=list)
    record: dict[str, Any] = field(default_factory=dict)
    about: dict[str, Any] | None = None  # {"text": paragraphs, "links": [{"title", "url"}]}


# --- Describing bodies ------------------------------------------------------


def explanation(about: Any) -> dict[str, Any] | None:
    """A log event's `about` field, for the page: a text, or an object with a
    `text` and `links`, from title to address (LOG-10). A device under test
    writes it, so only https addresses become links."""
    if isinstance(about, str):
        about = {"text": about}
    if not isinstance(about, dict) or not isinstance(about.get("text"), str):
        return None
    links = about.get("links")
    return {
        "text": [p.strip() for p in about["text"].split("\n\n") if p.strip()],
        "links": [{"title": str(title), "url": url} for title, url in (links if isinstance(links, dict) else {}).items()
                  if isinstance(url, str) and url.startswith("https://")],
    }  # fmt: skip


def _duration(seconds: float) -> str:
    if seconds >= 86400 and seconds % 86400 == 0:
        return f"{seconds / 86400:g} d"
    if seconds >= 3600:
        return f"{seconds / 3600:g} h"
    if seconds >= 60:
        return f"{seconds / 60:g} min"
    return f"{seconds:g} s"


def _cn(name: Any) -> str:
    from cryptography.x509.oid import NameOID

    values = name.get_attributes_for_oid(NameOID.COMMON_NAME)
    return str(values[0].value) if values else name.rfc4514_string()


def describe_pem(pem: str) -> str | None:
    """A one-line summary of a PEM certificate chain or request, if it is one."""
    try:
        from cryptography import x509
    except ImportError:
        return None
    data = pem.encode()
    try:
        if "CERTIFICATE REQUEST" in pem:
            csr = x509.load_pem_x509_csr(data)
            curve = getattr(csr.public_key(), "curve", None)
            key = f", {curve.name} key" if curve else ""
            return f"CSR for {_cn(csr.subject)}{key}"
        if "BEGIN CERTIFICATE" in pem:
            chain = x509.load_pem_x509_certificates(data)
            cert = chain[0]
            valid = (cert.not_valid_after_utc - cert.not_valid_before_utc).total_seconds()
            return f"certificate {_cn(cert.subject)} from {_cn(cert.issuer)}, valid {_duration(valid)}"
    except ValueError:
        return None
    return None


def _cbor_body(body: bytes) -> tuple[str, str] | None:
    """(summary, preview) of a binary body that is one CBOR map or array,
    or None. The preview is the value as JSON, then the bytes in hex."""
    try:
        value = _cbor.decode(body)
    except (ValueError, UnicodeDecodeError, RecursionError):
        return None
    if not isinstance(value, (dict, list)):
        return None  # a lone number or string: likely not CBOR at all
    parts = []
    if isinstance(value, dict):
        parts = [f"{k}={v}" for k, v in value.items() if isinstance(v, (str, int, float, bool))][:4]
    preview = json.dumps(value, indent=2)
    if len(preview) > MAX_PREVIEW:
        preview = preview[:MAX_PREVIEW] + "\n…"
    raw = body[:96].hex(" ") + (" …" if len(body) > 96 else "")
    return ", ".join(["CBOR", *parts]), f"{preview}\n\nAs sent, {len(body)} B:\n{raw}"


def describe_body(body: bytes | None) -> tuple[str, str]:
    """(summary, preview) of a message body: JSON and CBOR decoded."""
    if not body:
        return "", ""
    text = _db.text(body)
    if text is None:
        return _cbor_body(body) or (f"{len(body)} B binary", body[:96].hex(" "))
    preview = text if len(text) <= MAX_PREVIEW else text[:MAX_PREVIEW] + "\n…"
    if "-----BEGIN" in text and not text.lstrip().startswith("{"):
        return describe_pem(text) or "", preview
    try:
        value = json.loads(text)
    except ValueError:
        return "", preview
    if not isinstance(value, dict):
        return "", preview
    parts = []
    for key, item in value.items():
        if isinstance(item, str) and "-----BEGIN" in item:
            parts.append(describe_pem(item) or key)
        elif isinstance(item, (str, int, float, bool)) and len(parts) < 4:
            parts.append(f"{key}={item}")
    preview = json.dumps(value, indent=2)  # anything json.loads returns can be dumped
    if len(preview) > MAX_PREVIEW:
        preview = preview[:MAX_PREVIEW] + "\n…"
    return ", ".join(parts), preview


# --- Turning records into steps ---------------------------------------------


def find_participants(records: list[Record]) -> tuple[dict[str, Participant], dict[str, str]]:
    """The participants, and channels drawn as another participant (proxies)."""
    types: dict[str, set[str]] = defaultdict(set)
    first: dict[str, int] = {}
    for r in records:
        if r.channel:
            types[r.channel].add(r.type)
            first.setdefault(r.channel, r.seq)
    broker_ports = {r.attributes.get("port"): r.channel for r in records if r.type == "broker.started"}
    # A proxy in front of a broker is drawn as the broker, also through a
    # chain of proxies (link -> MQTT proxy -> broker).
    upstream: dict[str, int] = {}  # proxy channel -> the port it forwards to
    listening: dict[Any, str] = {}  # port -> the proxy that listens on it
    for r in records:
        if r.type == "proxy.listening" and r.channel:
            address = str(r.attributes.get("upstream", "")).rpartition(":")[2]
            if address.isdigit():
                upstream[r.channel] = int(address)
            listening[r.attributes.get("port")] = r.channel
    alias: dict[str, str] = {}
    changed = True
    while changed:
        changed = False
        for channel, upstream_port in upstream.items():
            target = broker_ports.get(upstream_port) or alias.get(listening.get(upstream_port, ""))
            if target and alias.get(channel) != target:
                alias[channel] = target
                changed = True

    participants = {}
    for channel, seen in types.items():
        if channel in alias:
            continue
        if "dut.started" in seen:
            role, side = "device under test", "dut"
        elif "broker.started" in seen:
            role, side = "MQTT broker", "right"
        elif any(t.startswith("http.") or t == "tcp.accepted" for t in seen):
            role = "HTTPS service" if "tls.handshake" in seen else "HTTP service"
            side = "left"
        elif any(t.startswith("mqtt.") for t in seen):
            role, side = "MQTT client", "right"
        elif any(t.startswith("file.") for t in seen):
            role, side = "directory", "left"
        elif any(t.startswith("token.") for t in seen):
            role, side = "PKCS#11 token", "left"
        elif "proxy.listening" in seen:
            role, side = "TCP proxy", "right"
        else:
            role, side = "channel", "right"
        participants[channel] = Participant(channel, channel, role, side, first[channel])
    # A peer that a log event names, and that has no records of its own.
    for r in records:
        if r.type != "log.event":
            continue
        for key in ("to", "from"):
            peer = r.attributes.get(key)
            if isinstance(peer, str) and peer and peer not in participants and peer not in alias:
                participants[peer] = Participant(peer, peer, "peer", "right", r.seq)
    return participants, alias


class _Builder:
    def __init__(self, records: list[Record]):
        self.records = records
        self.by_seq = {r.seq: r for r in records}
        self.participants, self.alias = find_participants(records)
        duts = [p.id for p in self.participants.values() if p.side == "dut"]
        if not duts:
            self.participants[OTHER_SIDE] = Participant(OTHER_SIDE, "other side", "no device recorded", "other", 0)
        self.dut = duts[0] if duts else OTHER_SIDE
        brokers = [p.id for p in self.participants.values() if p.role == "MQTT broker"]
        self.broker = brokers[0] if len(brokers) == 1 else None
        start = next((r for r in records if r.type == "test.call_started"), None)
        end = next((r for r in records if r.type == "test.call_finished"), None)
        self.start_seq = start.seq if start else 0
        self.end_seq = end.seq if end else None
        self.t0 = start.mono_time if start else (records[0].mono_time if records else 0.0)
        self.steps: list[Step] = []
        self.step_of: dict[int, Step] = {}
        self.client_cert: dict[str, dict] = {}
        self.unreceived: list[tuple[str, str, str, Step]] = []  # (sender, receiver, message, arrow)
        self.unsent: list[tuple[str, str, str, Step]] = []  # the same, drawn by the receiver's event

    def phase(self, r: Record) -> str:
        if r.seq < self.start_seq:
            return "setup"
        if self.end_seq is not None and r.seq > self.end_seq:
            return "teardown"
        return "test"

    def channel(self, r: Record) -> str | None:
        if r.channel is None:
            return None
        return self.alias.get(r.channel, r.channel)

    def add(self, r: Record, kind: str, source: str | None, **fields: Any) -> Step:
        if kind == "arrow":
            if via := fields.get("via"):  # who is behind the broker isn't known: it ends there
                if source == OTHER_SIDE:
                    source, fields["via"] = via, None
                elif fields["target"] == OTHER_SIDE:
                    fields["target"], fields["via"] = via, None
            if fields["target"] is None:  # a client's broker without records, or one of several
                kind = "note"
        summary, preview = describe_body(r.body)
        attributes = r.attributes
        about = explanation(attributes.get(_ABOUT)) if r.type == "log.event" else None
        if about is not None:
            attributes = {k: v for k, v in attributes.items() if k != _ABOUT}  # shown as text, not twice
        step = Step(
            seq=r.seq,
            t=round(r.mono_time - self.t0, 6),
            kind=kind,
            source=source,
            phase=self.phase(r),
            record={
                "seq": r.seq,
                "type": r.type,
                "kind": r.kind,
                "channel": r.channel,
                "connection": r.connection_id,
                "direction": r.direction,
                "wall_time": _db.iso(r.wall_time),
                "related_to": r.related_to,
                "attributes": attributes,
                "body_length": len(r.body) if r.body is not None else None,
                "body_summary": summary,
                "body": preview,
            },
            about=about,
            **fields,
        )
        self.steps.append(step)
        self.step_of[r.seq] = step
        return step

    def build(self) -> list[Step]:
        for r in self.records:
            handler = getattr(self, "_" + r.type.replace(".", "_"), None)
            if r.type.startswith("fault."):
                handler = self._fault
            elif r.type.startswith("file.") and r.type not in ("file.snapshot", "file.write", "file.delete"):
                handler = self._file_changed
            (handler or self._other)(r)
        return self.steps

    # Test phases and checks

    def _test_call_started(self, r: Record) -> None:
        self.add(r, "marker", None, label="test function starts", style="infra")

    def _test_call_finished(self, r: Record) -> None:
        self.add(r, "marker", None, label="test function ends", style="infra")

    def _test_section(self, r: Record) -> None:
        self.add(r, "marker", None, label=str(r.attributes.get("title", "")), style="section")

    def _expect_passed(self, r: Record, passed: bool = True) -> None:
        check = {
            "seq": r.seq,
            "passed": passed,
            "expected": r.attributes.get("expected", ""),
        }
        unsettled = r.type == "expect.inconclusive"
        if unsettled:
            check["inconclusive"] = True
        elapsed = (r.attributes.get("sequence") or {}).get("elapsed")
        if elapsed is not None:
            check["step_ms"] = round(elapsed * 1000, 1)
        if r.attributes.get("problem"):
            check["expected"] += f": {r.attributes['problem']}"
        evidence = self.step_of.get(r.related_to) if r.related_to else None
        if evidence is not None and r.related_to is not None:
            evidence_record = self.by_seq[r.related_to]
            check["after_ms"] = round((r.mono_time - evidence_record.mono_time) * 1000, 2)
            evidence.checks.append(check)
            return
        # No evidence: a check that something did not happen, or a failed wait.
        # Checks without a channel, such as data budgets, are about the device.
        verb = "checked" if passed else "inconclusive" if unsettled else "check failed"
        step = self.add(
            r,
            "note",
            self.channel(r) or self.dut,
            label=f"{verb}: {check['expected']}",
            style="infra" if passed else "warn" if unsettled else "rejected",
        )
        step.checks.append(check)

    def _expect_failed(self, r: Record) -> None:
        self._expect_passed(r, passed=False)

    def _expect_inconclusive(self, r: Record) -> None:
        self._expect_passed(r, passed=False)

    def _log_gap(self, r: Record) -> None:
        self.add(r, "note", r.channel, label=f"{r.attributes.get('missing')} log lines missing", style="warn")

    def _log_violation(self, r: Record) -> None:
        """An event that breaks the log contract: a failed check on it."""
        self._expect_passed(r, passed=False)

    # The DUT process

    def _dut_started(self, r: Record) -> None:
        self.add(r, "action", r.channel, label="test starts the process",
                 detail=f"run {r.attributes.get('run', '')}", style="stimulus")  # fmt: skip

    def _dut_stop_requested(self, r: Record) -> None:
        signal = r.attributes.get("signal", "")
        self.add(r, "action", r.channel, label=f"test stops the process ({signal})", style="stimulus")

    def _dut_exited(self, r: Record) -> None:
        code = r.attributes.get("exit_code")
        expected = r.attributes.get("expected", True)
        self.add(r, "note", r.channel, label=f"exited with code {code}",
                 style="infra" if expected else "rejected")  # fmt: skip

    def _dut_stdout(self, r: Record) -> None:
        line = r.attributes.get("line") or _db.text(r.body) or ""
        self.add(r, "note", r.channel, label=line[:80], style="infra", group="logs")

    def _log_event(self, r: Record) -> None:
        a = r.attributes
        fields = [f"{k}={v}" for k, v in a.items() if k not in _COMMON_LOG_FIELDS | _PEER_FIELDS | {_ABOUT}
                  and isinstance(v, (str, int, float, bool))]  # fmt: skip
        level = a.get("level", "info")
        style = {"warning": "warn", "error": "rejected", "critical": "rejected"}.get(level, "dut")
        to, sender = a.get("to"), a.get("from")
        if (isinstance(to, str) and to) or (isinstance(sender, str) and sender):
            self._peer_message(r, to, sender, ", ".join(fields), style)
            return
        # Shown on request: the test's messages are the story, and a test that
        # checked an event keeps it in view all the same.
        self.add(r, "note", r.channel, label=str(a.get("event", "log event")),
                 detail=", ".join(fields), style=style, group="events")  # fmt: skip

    def _peer_message(self, r: Record, to: Any, sender: Any, detail: str, style: str) -> None:
        """An event that says it is a message sent `to` a peer, or received
        `from` one, is an arrow between the two. When both sides log the same
        message, the sender's event draws it, and the receiver's, matched by
        `message` (or the event's name) in order, is a note beside it, shown
        on request. Either may be recorded first."""
        own = r.channel or ""
        message = str(r.attributes.get("message") or r.attributes.get("event", "message"))
        if isinstance(to, str) and to:
            step = self.add(r, "arrow", own, target=to, label=message, detail=detail, style=style)
            early = next(
                (u for u in self.unsent if u[:3] == (own, to, message) and step.t - u[3].t <= _SWAPPED_WITHIN), None
            )
            if early is None:
                self.unreceived.append((own, to, message, step))
                return
            self.unsent.remove(early)
            received = early[3]
            received.kind, received.source, received.target = "note", to, None
            received.label, received.group = f"received {message}", "events"
            return
        assert isinstance(sender, str)
        match = next((u for u in self.unreceived if u[:3] == (sender, own, message)), None)
        if match is not None:
            self.unreceived.remove(match)
            self.add(r, "note", own, label=f"received {message}", detail=detail, style=style, group="events")
        else:
            step = self.add(r, "arrow", sender, target=own, label=message, detail=detail, style=style)
            self.unsent.append((sender, own, message, step))

    def _log_invalid(self, r: Record) -> None:
        self.add(r, "note", r.channel, label="unparseable log line", style="warn", group="logs")

    # The broker, and the DUT's connections to it

    def _log_text(self, r: Record) -> None:
        line = str(r.attributes.get("line", ""))
        channel = self.channel(r)
        if channel != self.broker:
            self.add(r, "note", channel, label=line[:90], style="infra", group="logs")
            return
        if m := re.search(r"New client connected from \S+ as (\S+) \((.*)\)", line):
            name = m.group(1)
            user = re.search(r"u'([^']*)'", m.group(2))
            client = self._client(name)
            detail = f"client ID {name}" + (f", user {user.group(1)}" if user else "")
            if client == self.dut and user:
                detail += " (from its certificate)"
            self.add(r, "arrow", channel, target=client, label="MQTT session accepted",
                     detail=detail, style="infra" if client != self.dut else "dut", reply=True)  # fmt: skip
        elif "certificate verify failed" in line:
            self.add(r, "arrow", channel, target=self.dut, label="TLS handshake rejected",
                     detail="the broker could not verify the client certificate",
                     style="rejected", reply=True)  # fmt: skip
        else:
            self.add(r, "note", channel, label=line[:90], style="infra", group="logs")

    def _client(self, name: str) -> str | None:
        if name.startswith("harness-") and name[8:] in self.participants:
            return name[8:]
        return self.dut

    def _proxy_listening(self, r: Record) -> None:
        self.add(r, "note", self.channel(r), label="proxy listening",
                 detail=f"port {r.attributes.get('port')}", style="infra", group="connections")  # fmt: skip

    def _broker_started(self, r: Record) -> None:
        self.add(r, "note", r.channel, label="broker started", detail=revoked(r.attributes), style="infra")

    def _broker_reload_requested(self, r: Record) -> None:
        """The test changes whom the broker lets in, or what they may do, which
        explains what the broker refuses from here on."""
        acl, lists = r.attributes.get("acl"), r.attributes.get("revocation_lists")
        what = [name for name, new in (("access rules", acl), ("revocation lists", lists)) if new is not None]
        details = [", ".join(acl) or "no rules"] if acl is not None else []
        if lists is not None:
            details.append(revoked(r.attributes))
        label = f"test replaces the {' and the '.join(what)}" if what else "test reloads the broker's configuration"
        self.add(r, "action", r.channel, label=label, detail=" · ".join(details), style="stimulus")

    def _broker_reloaded(self, r: Record) -> None:
        self.add(r, "note", r.channel, label="broker reloaded", style="infra", group="connections")

    def _broker_stop_requested(self, r: Record) -> None:
        self.add(r, "note", r.channel, label="test stops the broker", style="infra")

    def _broker_stopped(self, r: Record) -> None:
        self.add(r, "note", r.channel, label="broker stopped", style="infra", group="connections")

    def _tcp_connected(self, r: Record) -> None:
        # A proxy connection: the DUT connecting to what the proxy fronts.
        self.add(r, "arrow", self.dut, target=self.channel(r), label="TCP connect",
                 detail=f"through proxy {r.channel}" if r.channel in self.alias else "",
                 style="dut", group="connections")  # fmt: skip

    def _tcp_closed(self, r: Record) -> None:
        a = r.attributes
        channel = self.channel(r)
        data = (f"{a['bytes_to_server']:,} B sent, {a['bytes_to_client']:,} B received"
                if "bytes_to_server" in a else "")  # fmt: skip
        if "closed_by" in a:  # the MQTT proxy: it counts packets, not bytes
            detail = (f"closed by {a['closed_by']} · {a.get('packets_from_client', 0)} packets sent, "
                      f"{a.get('packets_from_server', 0)} received")  # fmt: skip
            self.add(r, "arrow", self.dut, target=channel, label="connection closed",
                     detail=detail, style="dut", group="connections")  # fmt: skip
        elif "reason" not in a:  # a proxy connection: its data use is the point
            self.add(r, "arrow", self.dut, target=channel, label="connection closed",
                     detail=data, style="dut")  # fmt: skip
        else:
            detail = " · ".join(x for x in (f"closed by {a['reason']}", data) if x)
            self.add(r, "arrow", self.dut, target=channel, label="connection closed",
                     detail=detail, style="dut", group="connections")  # fmt: skip

    def _tcp_refused(self, r: Record) -> None:
        self.add(r, "arrow", self.channel(r), target=self.dut, label="connection refused",
                 style="fault", reply=True)  # fmt: skip

    def _tcp_upstream_failed(self, r: Record) -> None:
        self.add(r, "note", self.channel(r), label="upstream connection failed", style="rejected")

    # HTTP services

    def _tcp_accepted(self, r: Record) -> None:
        self.add(r, "arrow", self.dut, target=self.channel(r), label="TCP connect",
                 style="dut", group="connections")  # fmt: skip

    def _tls_handshake(self, r: Record) -> None:
        cert = r.attributes.get("peer_certificate")
        if cert and r.connection_id:
            self.client_cert[r.connection_id] = cert
        detail = r.attributes.get("version", "")
        if cert:
            detail += f", client certificate {cert.get('common_name') or cert.get('sha256', '')[:12]}"
        self.add(r, "arrow", self.dut, target=self.channel(r), label="TLS handshake", detail=detail,
                 style="dut", group="connections")  # fmt: skip

    def _tls_client_hello(self, r: Record) -> None:
        a = r.attributes
        detail = f"offers {', '.join(a.get('versions', []))} · {len(a.get('ciphers', []))} cipher suites"
        self.add(r, "arrow", self.dut, target=self.channel(r), label="TLS ClientHello",
                 detail=detail, style="dut", group="connections")  # fmt: skip

    def _tls_server_hello(self, r: Record) -> None:
        a = r.attributes
        detail = " · ".join(str(x) for x in (a.get("version"), a.get("cipher"), a.get("group")) if x)
        label = "TLS HelloRetryRequest" if a.get("hello_retry") else "TLS ServerHello"
        self.add(r, "arrow", self.channel(r), target=self.dut, label=label, detail=detail,
                 style="dut", reply=True, group="connections")  # fmt: skip

    def _tls_handshake_failed(self, r: Record) -> None:
        self.add(r, "arrow", self.channel(r), target=self.dut, label="TLS handshake failed",
                 detail=str(r.attributes.get("error", ""))[:80], style="rejected", reply=True)  # fmt: skip

    def _http_request(self, r: Record) -> None:
        a = r.attributes
        summary, _ = describe_body(r.body)
        parts = []
        cert = self.client_cert.get(r.connection_id or "")
        if cert:
            serial = cert.get("serial", "")
            parts.append(f"as {cert.get('common_name')}" + (f" (serial {serial[:8]}…)" if serial else ""))
        if summary:
            parts.append(summary)
        self.add(r, "arrow", self.dut, target=r.channel,
                 label=f"{a.get('method')} {a.get('target')}", detail=", ".join(parts))  # fmt: skip

    def _http_response(self, r: Record) -> None:
        a = r.attributes
        summary, _ = describe_body(r.body)
        parts = [summary] if summary else []
        request = self.by_seq.get(r.related_to or 0)
        if request:
            parts.append(f"answered after {(r.mono_time - request.mono_time) * 1000:.1f} ms")
        if "cut_after" in a:
            parts.insert(0, f"cut after {a['cut_after']:,} of {a.get('length', 0):,} B")
        status = a.get("status")
        try:
            label = f"{status} {HTTPStatus(int(status or 0)).phrase}"
        except (TypeError, ValueError):  # no status, or not a standard one
            label = str(status)
        self.add(r, "arrow", r.channel, target=self.dut, label=label, detail=", ".join(parts),
                 style="stimulus", reply=True)  # fmt: skip

    def _http_informational(self, r: Record) -> None:
        self.add(r, "arrow", r.channel, target=self.dut, label=str(r.attributes.get("status")),
                 style="stimulus", reply=True, group="connections")  # fmt: skip

    def _http_unanswered(self, r: Record) -> None:
        self.add(r, "note", r.channel, label="request left unanswered by the test", style="fault")

    def _http_invalid_request(self, r: Record) -> None:
        self.add(r, "note", r.channel, label="invalid HTTP request", style="rejected")

    def _http_send_failed(self, r: Record) -> None:
        self.add(r, "note", r.channel, label="response could not be sent", style="warn")

    # Harness MQTT clients

    def _mqtt_connected(self, r: Record) -> None:
        self.add(r, "arrow", r.channel, target=self.broker, label="CONNECT", style="infra")

    def _mqtt_subscribed(self, r: Record) -> None:
        topics = ", ".join(r.attributes.get("topics", []))
        self.add(r, "arrow", r.channel, target=self.broker, label="SUBSCRIBE", detail=topics,
                 style="infra")  # fmt: skip

    def _mqtt_disconnected(self, r: Record) -> None:
        self.add(r, "arrow", r.channel, target=self.broker, label="DISCONNECT", style="infra")

    def _mqtt_publish(self, r: Record) -> None:
        a = r.attributes
        summary, _ = describe_body(r.body)
        flags = [f"QoS {a.get('qos', 0)}"]
        if a.get("retain"):
            flags.append("retained")
        flags.append(f"{len(r.body or b'')} B")
        detail = " · ".join(flags) + (f" · {summary}" if summary else "")
        label = f"PUBLISH {a.get('topic', '')}"
        if r.direction == "outbound":
            self.add(r, "arrow", r.channel, target=self.dut, via=self.broker, label=label,
                     detail=detail, style="stimulus")  # fmt: skip
        else:
            self.add(r, "arrow", self.dut, target=r.channel, via=self.broker, label=label,
                     detail=detail)  # fmt: skip

    def _mqtt_packet(self, r: Record) -> None:
        """A packet seen by the MQTT proxy. Connection, subscription and
        disconnection packets are shown by default; the rest are in the
        "packets" group, because publishes already appear as messages."""
        a = r.attributes
        kind, f = a["packet"], a.get("fields", {})
        label, detail = mqtt_label(kind, f, a.get("version"), len(r.body or b""))
        violations = a.get("violations") or []
        if violations:
            detail = f"⚠ {len(violations)} violation{'s' if len(violations) > 1 else ''}: {violations[0]}"
        style = "stimulus" if a.get("injected") else ("rejected" if violations else
                 ("dut" if a["sender"] == "client" else "infra"))  # fmt: skip
        if kind in ("CONNACK", "SUBACK", "UNSUBACK") and _refused(kind, f):
            style = "stimulus" if a.get("injected") else "rejected"
        group = "" if (kind in MQTT_SHOWN or violations or a.get("injected")) else "packets"
        broker = self.channel(r)
        if a["sender"] == "client":
            self.add(r, "arrow", self.dut, target=broker, label=label, detail=detail, style=style, group=group)
        else:
            self.add(r, "arrow", broker, target=self.dut, label=label, detail=detail, style=style,
                     reply=True, group=group)  # fmt: skip

    def _mqtt_publish_failed(self, r: Record) -> None:
        self.add(r, "note", r.channel, label="publish failed", style="rejected")

    # Directories, faults and anything else

    def _file_snapshot(self, r: Record) -> None:
        files = r.attributes.get("files", [])
        self.add(r, "note", r.channel, label="watching directory",
                 detail=f"{len(files)} files", style="infra", group="connections")  # fmt: skip

    def _file_write(self, r: Record) -> None:
        self.add(r, "action", r.channel, label=f"test writes {r.attributes.get('name')}",
                 style="stimulus")  # fmt: skip

    def _file_delete(self, r: Record) -> None:
        self.add(r, "action", r.channel, label=f"test deletes {r.attributes.get('name')}",
                 style="stimulus")  # fmt: skip

    def _file_changed(self, r: Record) -> None:
        change = r.type.removeprefix("file.")
        name = r.attributes.get("name", "")
        detail = f"{len(r.body)} B" if r.body is not None else ""
        if removed := r.attributes.get("removed"):
            detail += f" · removed from the record: {', '.join(removed)}"
        self.add(r, "arrow", self.dut, target=r.channel, label=f"{change} {name}", detail=detail)

    # PKCS#11 tokens

    def _token_created(self, r: Record) -> None:
        self.add(r, "note", r.channel, label=f"token {r.attributes.get('label')} created",
                 detail=str(r.attributes.get("module", "")), style="infra")  # fmt: skip

    def _token_key_imported(self, r: Record) -> None:
        self.add(r, "action", r.channel, label=f"test puts key {r.attributes.get('label')} in the token",
                 style="stimulus")  # fmt: skip

    def _token_objects(self, r: Record) -> None:
        keys = [o for o in r.attributes.get("objects", []) if o.get("class") == "private_key"]
        protected = [k for k in keys if k.get("local") and k.get("never_extractable") and k.get("sensitive")]
        label = f"{len(keys)} private key{'s' if len(keys) != 1 else ''} in the token"
        detail = ", ".join(f"{k['label']}{' (protected)' if k in protected else ''}" for k in keys)
        self.add(r, "note", r.channel, label=label, detail=detail, style="infra")

    def _fault(self, r: Record) -> None:
        if r.type.startswith("fault.mqtt_"):
            action = r.type.removeprefix("fault.mqtt_")
            packet = r.attributes.get("packet") or ""
            sender = r.attributes.get("sender", "")
            label = {"intercepting": f"test will intercept {packet}", "held": f"test holds {packet}",
                     "released": f"test releases {packet}", "dropped": f"test drops {packet}",
                     "replaced": f"test replaces {packet}", "answered": f"test answers {packet} itself",
                     "injected": f"test sends {packet} unprompted",
                     "mutating": f"test will mutate the {sender}'s {packet or 'packets'}",
                     "mutated": f"test mutates {packet}" if r.attributes.get("mutated") is not None
                     else f"test drops {packet}",
                     "paced": f"test trickles the {sender}'s bytes", "stalled": f"test stalls the {sender}'s bytes",
                     "resumed": f"the {sender}'s bytes flow again",
                     }.get(action, f"test fault: {action}")  # fmt: skip
            self.add(r, "action", self.channel(r), label=label, style="fault")
            return
        what = r.type.removeprefix("fault.").replace("_", " ")
        detail = ", ".join(f"{k}={v}" for k, v in r.attributes.items() if not isinstance(v, (dict, list)))
        if r.type == "fault.connection_dropped" and r.connection_id:
            self.add(r, "arrow", r.channel, target=self.dut, label="test drops the connection",
                     detail=detail, style="fault", reply=True)  # fmt: skip
        else:
            self.add(r, "action", self.channel(r), label=f"test fault: {what}", detail=detail,
                     style="fault")  # fmt: skip

    def _other(self, r: Record) -> None:
        self.add(r, "note", self.channel(r) or self.dut, label=r.type, style="infra", group="logs")


# --- Folding repeated steps ---------------------------------------------------

_NUMBER = re.compile(r"\d+")


MQTT_SHOWN = {"CONNECT", "CONNACK", "SUBSCRIBE", "SUBACK", "UNSUBSCRIBE", "UNSUBACK", "DISCONNECT", "AUTH"}


def revoked(attributes: dict[str, Any]) -> str:
    """What a broker's revocation lists revoke, or "" if it has none."""
    lists = attributes.get("revocation_lists")
    if lists is None:
        return ""
    serials = [serial if len(serial) <= 8 else f"{serial[:8]}…" for each in lists for serial in each.get("revoked", [])]
    if not serials:
        return "no certificate revoked"
    named = ", ".join(serials[:3]) + (f" and {len(serials) - 3} more" if len(serials) > 3 else "")
    many = len(serials) > 1
    return f"{len(serials)} certificate{'s' if many else ''} revoked (serial{'s' if many else ''} {named})"


def _refused(kind: str, f: dict[str, Any]) -> bool:
    if kind == "CONNACK":
        return bool(f.get("reason_code"))
    return any(code >= 0x80 for code in f.get("reason_codes", []))


def mqtt_label(kind: str, f: dict[str, Any], version: int | None, payload: int) -> tuple[str, str]:
    """(label, detail) for an MQTT packet arrow."""
    from ..mqtt_codec import reason_name

    v = version or 4
    if kind == "CONNECT":
        parts = [f"client {f.get('client_id')!r}", f"keep-alive {f.get('keep_alive')} s"]
        if f.get("clean_start"):
            parts.append("clean start")
        will = f.get("will")
        if will:
            parts.append(
                f"will {will.get('topic')} QoS {will.get('qos')}" + (" retained" if will.get("retain") else "")
            )
        if f.get("username") is not None:
            parts.append(f"user {f['username']}")
        names = {3: "3.1", 4: "3.1.1", 5: "5.0"}
        level = names.get(int(f.get("protocol_level") or 0), str(f.get("protocol_level")))
        return f"CONNECT · MQTT {level}", " · ".join(parts)
    if kind == "CONNACK":
        detail = "session present" if f.get("session_present") else "new session"
        return f"CONNACK · {reason_name(kind, f.get('reason_code', 0), v)}", detail
    if kind == "SUBSCRIBE":
        subs = f.get("subscriptions", [])
        return f"SUBSCRIBE {', '.join(s['topic_filter'] for s in subs)}", ", ".join(f"QoS {s['qos']}" for s in subs)
    if kind in ("SUBACK", "UNSUBACK"):
        codes = f.get("reason_codes", [])
        return kind, ", ".join(reason_name("SUBACK" if kind == "SUBACK" else "UNSUBACK", c, v) for c in codes)
    if kind == "UNSUBSCRIBE":
        return f"UNSUBSCRIBE {', '.join(f.get('topic_filters', []))}", ""
    if kind == "PUBLISH":
        parts = [f"QoS {f.get('qos', 0)}"]
        if f.get("packet_id"):
            parts.append(f"id {f['packet_id']}")
        if f.get("retain"):
            parts.append("retained")
        if f.get("dup"):
            parts.append("DUP")
        parts.append(f"{payload} B")
        return f"PUBLISH {f.get('topic', '')}", " · ".join(parts)
    if kind in ("PUBACK", "PUBREC", "PUBREL", "PUBCOMP"):
        code = f.get("reason_code", 0)
        return f"{kind} id {f.get('packet_id')}", reason_name(kind, code, v) if code else ""
    if kind in ("DISCONNECT", "AUTH") and "reason_code" in f:
        return kind, reason_name(kind, f["reason_code"], v)
    return kind, ""


def _signature(step: Step) -> tuple | None:
    """Steps with the same signature differ only in a number in their label."""
    if step.kind == "marker" or not _NUMBER.search(step.label):
        return None
    return (step.kind, step.source, step.target, step.style, step.phase, step.group,
            _NUMBER.sub("#", step.label))  # fmt: skip


def _span(first: str, last: str) -> str:
    """'r-001.json', 'r-012.json' -> 'r-001…012.json'."""
    a, b = list(_NUMBER.finditer(first)), list(_NUMBER.finditer(last))
    if len(a) != len(b):
        return f"{first} … {last}"
    for x, y in zip(a, b, strict=True):  # same length, checked above
        if x.group() != y.group():
            return f"{first[: x.end()]}…{y.group()}{first[x.end() :]}"
    return first


def fold(steps: list[Step]) -> list[Step]:
    """Fold runs of steps that differ only by a number, such as one per file.

    Runs may interleave (write r-001, created r-001, write r-002, ...). A step
    without a number in its label ends every open run.
    """
    out: list[Step] = []
    runs: list[list[Step]] = []
    open_runs: dict[tuple, list[Step]] = {}
    for step in steps:
        sig = _signature(step)
        if sig is None:
            open_runs.clear()
            out.append(step)
        elif sig in open_runs:
            open_runs[sig].append(step)
        else:
            open_runs[sig] = [step]
            runs.append(open_runs[sig])
            out.append(step)  # the run's first step stands for the whole run
    for run in runs:
        if len(run) > 1:
            first = run[0]
            first.label = _span(first.label, run[-1].label)
            first.detail = f"{len(run)} times" + (f" · {first.detail}" if first.detail else "")
            first.checks = [c for s in run for c in s.checks]
            first.record["folded_records"] = [s.seq for s in run]
    return out


# --- The test's source ------------------------------------------------------


def test_source(test_id: str, root: Path) -> dict[str, Any] | None:
    """The source of the test with this ID, whose path starts at `root`, for a
    model's `source`. None if the file or the function isn't there.

    It has `path`, `first_line`, `lines`, and `asserts`: which of the lines
    start a plain `assert`, counted from 0.
    """
    path, _, name = test_id.partition("::")
    name = name.split("::")[-1].split("[")[0]
    file = root / path
    if not file.is_file():
        return None
    source = file.read_text()
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.FunctionDef) and node.name == name:
            lines = source.splitlines()[node.lineno - 1 : node.end_lineno]
            asserts = sorted({n.lineno - node.lineno for n in ast.walk(node) if isinstance(n, ast.Assert)})
            return {"path": path, "first_line": node.lineno, "lines": lines, "asserts": asserts}
    return None


# --- The page ---------------------------------------------------------------


def build(db_path: Path, pattern: str, run_id: str | None = None, source_root: Path | None = None) -> dict[str, Any]:
    """The model of one test's diagram, from a journal, for `render()` and
    `mermaid()`.

    `pattern` is part of the test's ID. The test's latest run is used, or its
    latest in the run `run_id`. `source_root` is where the test IDs' paths start,
    by default the current directory. If there is no such journal or test, or
    several tests match, it raises SystemExit, which says why.

    The model is made of dictionaries and lists that JSON can hold. A program
    can change it before drawing it, or make its own with the same fields. New
    fields may be added in a minor release. Which steps a journal gives, and
    their wording, may change too.

    - **The model:** `test`, `participants`, `steps`, `recorded_checks` (how
      many), `data_use`, `data_budgets`, `tls`, and `source` (what
      `test_source()` gives). What `data_budgets` and `tls` hold isn't promised;
      an empty list leaves them out of the page.
    - **`test`:** `id`, `run_id`,
      `outcome` ("passed", "failed", "error", "inconclusive", "skipped" or
      "unfinished"),
      `message` (why it failed, or None),
      `started_at` (ISO 8601), `duration` (seconds, or None) and `records` (how
      many).
    - **A participant,** a column of the diagram: `id`, `label`, `role`, `side`
      ("left", "dut", "other" or "right") and `first_seq` (its first record).
    - **A step,** a row of the diagram:
      `seq` (its record's number),
      `t` (seconds from the start of the test function),
      `kind` ("arrow", "note", "action" or "marker"),
      `source`, `target` and `via` (participants' IDs, or None),
      `label`, `detail`,
      `style` ("dut", "stimulus", "rejected", "fault", "warn", "infra" or
      "section"),
      `reply` (whether an arrow is an answer),
      `phase` ("setup", "test" or "teardown"),
      `group` (the checkbox that shows it: "connections", "events", "logs" or
      "packets"; "" if it always shows),
      `checks`, `record`, and
      `about` (an explanation, or None: `text`, a list of paragraphs, and
      `links`, each with a `title` and a `url`).
    - **A step's check:** `seq`, `passed`, `expected`, and where they apply
      `inconclusive` (True), `after_ms` (from the record to the check) and
      `step_ms` (from a sequence's previous step).
    - **A step's record:** `seq`, `type`, `kind`, `channel`, `connection`,
      `direction`, `wall_time` (ISO 8601), `related_to`, `attributes`,
      `body_length`, `body_summary`, `body` (as text, perhaps cut short), and
      where several records share a step, `folded_records` (their numbers).
    - **A participant's data use:** `participant`, `connections`, `sent` and
      `received` (bytes).
    """
    source_root = source_root or Path.cwd()
    with closing(_db.connect(db_path)) as db:
        test = _db.find_test(db, pattern, run_id)
        records = _db.load_records(db, test["run_id"], test["test_id"])
    builder = _Builder(records)
    steps = fold(builder.build())
    used = {p for s in steps for p in (s.source, s.target, s.via) if p}
    order = {"left": 0, "dut": 1, "other": 1, "right": 2}
    participants = sorted(
        (p for p in builder.participants.values() if p.id in used),
        key=lambda p: (order[p.side], p.first_seq),
    )
    body = [s for s in steps if s.phase == "test"]
    call = [s for s in steps if s.record["type"] in ("test.call_started", "test.call_finished")]
    return {
        "test": {
            "id": test["test_id"],
            "run_id": test["run_id"],
            "outcome": test["outcome"] or "unfinished",
            "message": test["message"],
            "started_at": _db.iso(test["started_at"]),
            "duration": call[-1].t if len(call) == 2 else None,
            "records": len(records),
        },
        "participants": [asdict(p) for p in participants],
        "steps": [asdict(s) for s in steps],
        "recorded_checks": sum(len(s.checks) for s in body),
        "data_use": data_use(records, builder.alias),
        "data_budgets": data_budgets(records, builder.alias),
        "tls": tls_summary(records, builder.alias),
        "source": test_source(test["test_id"], source_root),
    }


def data_use(records: list[Record], alias: dict[str, str]) -> list[dict[str, Any]]:
    """Bytes on the wire per participant, from closed connections, with the
    data budgets the test checked."""
    use: dict[str, dict[str, Any]] = {}
    for r in records:
        if r.type == "tcp.closed" and "bytes_to_server" in r.attributes:
            channel = alias.get(r.channel or "", r.channel or "")
            row = use.setdefault(channel, {"participant": channel, "connections": 0,
                                           "sent": 0, "received": 0})  # fmt: skip
            row["connections"] += 1
            row["sent"] += r.attributes["bytes_to_server"]
            row["received"] += r.attributes["bytes_to_client"]
    return sorted(use.values(), key=lambda row: -(row["sent"] + row["received"]))


def _count(n: int, noun: str) -> str:
    """ "1 CBC cipher suite", "6 CBC cipher suites"."""
    return f"{n} {noun}" if n == 1 else f"{n} {noun}s"


def tls_notes(offer: dict[str, Any]) -> list[dict[str, Any]]:
    """Plain-language observations about a ClientHello, for security reviewers."""
    notes = []
    versions = offer.get("versions") or []
    old = [v for v in versions if v != "TLS 1.3"]
    if old:
        notes.append({"legacy": True, "text": f"offers {', '.join(old)} as well as TLS 1.3"
                      if "TLS 1.3" in versions else f"offers only {', '.join(old)}"})  # fmt: skip
    ciphers = offer.get("ciphers") or []
    cbc = [c for c in ciphers if "_CBC_" in c]
    static = [c for c in ciphers if c.startswith("TLS_RSA_")]
    if cbc:
        notes.append({"legacy": True, "text": f"offers {_count(len(cbc), 'CBC cipher suite')} (TLS 1.2)"})
    if static:
        notes.append({"legacy": True, "text": f"offers {_count(len(static), 'cipher suite')} without forward secrecy"})
    weak = [x for x in offer.get("signature_algorithms") or []
            if re.search(r"sha1|md5|sha224|^dsa_", x)]  # fmt: skip
    if weak:
        notes.append(
            {"legacy": True, "text": f"accepts {_count(len(weak), 'legacy signature algorithm')}: {', '.join(weak)}"}
        )
    hybrid = [g for g in offer.get("groups") or [] if "MLKEM" in g]
    if hybrid:
        notes.append({"legacy": False, "text": f"offers post-quantum key exchange: {', '.join(hybrid)}"})
    return notes


def tls_summary(records: list[Record], alias: dict[str, str]) -> list[dict[str, Any]]:
    """What the device offered in TLS, and what each server agreed. Participants
    that got identical offers share one entry."""
    offers: dict[str, list[dict[str, Any]]] = {}
    agreed: dict[str, list[dict[str, Any]]] = {}
    for r in records:
        if r.type not in ("tls.client_hello", "tls.server_hello", "tls.handshake"):
            continue
        channel = alias.get(r.channel or "", r.channel or "")
        a = r.attributes
        if r.type == "tls.client_hello":
            offer = {k: a.get(k) for k in ("versions", "ciphers", "groups", "key_shares",
                                           "signature_algorithms", "server_name", "alpn")}  # fmt: skip
            if offer not in offers.setdefault(channel, []):
                offers[channel].append(offer)
        else:
            version = str(a.get("version") or "").replace("TLSv", "TLS ")
            # The HTTP server's own view (tls.handshake) has no group.
            deal = {"participant": channel, "version": version, "cipher": a.get("cipher"),
                    "group": a.get("group") if r.type == "tls.server_hello" else None}  # fmt: skip
            known = agreed.setdefault(channel, [])
            # Two views of one handshake (a proxy chain) differ only by a
            # missing group: keep the fuller one.
            same = next((k for k in known if (k["version"], k["cipher"]) == (deal["version"], deal["cipher"])
                         and None in (k["group"], deal["group"])), None)  # fmt: skip
            if same is not None:
                same["group"] = same["group"] or deal["group"]
            elif deal not in known:
                known.append(deal)

    groups: list[dict[str, Any]] = []
    for channel in dict.fromkeys([*offers, *agreed]):
        own = offers.get(channel, [])
        same = next((g for g in groups if g["offers"] == own), None)
        if same is None:
            notes = [n for o in own for n in tls_notes(o)]
            same = {"participants": [], "offers": own, "agreed": [],
                    "notes": [n for i, n in enumerate(notes) if n not in notes[:i]]}  # fmt: skip
            groups.append(same)
        same["participants"].append(channel)
        same["agreed"] += agreed.get(channel, [])
    return groups


def data_budgets(records: list[Record], alias: dict[str, str]) -> list[dict[str, Any]]:
    return [
        {
            "seq": r.seq,
            "passed": r.type == "expect.passed",
            "channels": [alias.get(c, c) for c in r.attributes["data"]["channels"]],
            "sent": r.attributes["data"]["sent"],
            "received": r.attributes["data"]["received"],
            "limits": r.attributes["data"]["limits"],
        }
        for r in records
        if r.type in ("expect.passed", "expect.failed") and "data" in r.attributes
    ]


def title_of(test_id: str) -> tuple[str, str]:
    """(title, subtitle) for a test's page."""
    name = test_id.split("::")[-1].split("[")[0].removeprefix("test_")
    number, _, rest = name.partition("_")
    if re.fullmatch(r"t\d+", number):
        return f"{number.upper()} sequence", rest.replace("_", " ").capitalize()
    words = name.replace("_", " ")
    return f"{' '.join(words.split()[:3]).capitalize()} sequence", words.capitalize()


WORDS = {"setup", "connections", "events", "logs", "packets", "dut", "stimulus", "rejected", "infra", "checked",
         "outcome", "duration", "checks", "select", "data", "notes"}  # fmt: skip
"""What a page can say in a report's own words (RUN-8), the keys of `render()`'s
`words`:

- **The checkboxes:** `setup`, `connections`, `events`, `logs` and `packets`.
- **The legend:** `dut`, `stimulus`, `rejected`, `infra` and `checked`.
- **How it ended,** in the header: `outcome`. Its colour is still that of the
  model's `outcome`.
- **Two facts of the header:** `duration` and `checks`.
- **The panel** while no step is selected: `select`.
- **What the table of data use counts:** `data`.
- **The notes** on reading the diagram: `notes`."""


def render(model: dict[str, Any], words: dict[str, Any] | None = None) -> str:
    """The model as a self-contained HTML page.

    `words` replaces the page's own, by the names in `WORDS`, for a report about
    something else than a device under test. An empty one leaves that item out.
    `notes` is a list, one text for each. An unknown name is a ValueError. The
    page's title comes from the test's ID.
    """
    if unknown := set(words or {}) - WORDS:
        raise ValueError(f"the page has no {', '.join(sorted(unknown))}")
    model["words"] = words or {}
    title, subtitle = title_of(model["test"]["id"])
    model["title"], model["subtitle"] = title, subtitle
    page = TEMPLATE.read_text()
    return page.replace("{{TITLE}}", title).replace("{{DATA}}", _db.embed_json(model))


def mermaid(model: dict[str, Any]) -> str:
    """The model as a Mermaid sequence diagram, with what the page shows at
    first: the test function, without the detail that has a checkbox."""

    def clean(text: str) -> str:
        return text.replace(";", ",").replace("#", "").replace("\n", " ")

    shown = [s for s in model["steps"] if s["phase"] == "test"
             and (s["kind"] != "marker" or s["style"] == "section")
             and (not s["group"] or s["checks"])]  # fmt: skip
    used = {p for s in shown for p in (s["source"], s["target"]) if p}
    participants = [p for p in model["participants"] if p["id"] in used]
    ids = {p["id"]: f"p{i}" for i, p in enumerate(participants)}
    if not participants:
        # Nothing reached the device's edges, for example because a server
        # failed to start. Mermaid needs a participant to draw anything.
        return (
            "sequenceDiagram\n    participant p0 as the test\n"
            "    Note over p0: nothing was recorded at the device's edges\n"
        )
    lines = ["sequenceDiagram"]
    for p in participants:
        lines.append(f"    participant {ids[p['id']]} as {clean(p['label'])} ({clean(p['role'])})")
    first, last = ids[participants[0]["id"]], ids[participants[-1]["id"]]
    previous = None
    for s in shown:
        if previous is not None and s["t"] - previous >= 0.5:
            lines.append(f"    Note over {first},{last}: {s['t'] - previous:.2f} s later")
        previous = s["t"]
        if s["kind"] == "marker":
            lines.append(f"    Note over {first},{last}: {clean(s['label'])}")
            continue
        failed = [c for c in s["checks"] if not c["passed"]]
        unsettled = failed and all(c.get("inconclusive") for c in failed)
        mark = "" if not s["checks"] else " ✓" if not failed else " ?" if unsettled else " ✗"
        text = clean(s["label"] + mark)
        source = ids.get(s["source"] or "")
        if s["kind"] == "arrow" and source and s["target"] in ids:
            arrow = "--x" if s["style"] == "rejected" else ("-->>" if s["reply"] else "->>")
            lines.append(f"    {source}{arrow}{ids[s['target']]}: {text}")
        elif source:
            lines.append(f"    Note over {source}: {text}")
    return "\n".join(lines) + "\n"


def main() -> None:
    parser = argparse.ArgumentParser(prog="python -m tiny_test_harness.reports.sequence",
                                     description=__doc__.split("\n")[0])  # fmt: skip
    parser.add_argument("db", type=Path)
    parser.add_argument("test", help="part of the test ID; the latest run of it is drawn")
    parser.add_argument("--run", help="a run ID, instead of the latest run")
    parser.add_argument("--source-root", type=Path, default=Path.cwd(),
                        help="where test IDs' paths start, to show the test's code")  # fmt: skip
    parser.add_argument("--format", choices=["html", "mermaid"], default="html")
    parser.add_argument("-o", "--out", type=Path, help="default: sequence.html, or sequence.mmd for Mermaid")
    args = parser.parse_args()
    args.out = args.out or Path("sequence.html" if args.format == "html" else "sequence.mmd")
    model = build(args.db, args.test, args.run, args.source_root)
    args.out.write_text(render(model) if args.format == "html" else mermaid(model))
    steps = model["steps"]
    print(f"{args.out}: {len(steps)} steps, {model['recorded_checks']} checks recorded")


if __name__ == "__main__":
    main()
