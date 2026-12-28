"""The reports against journals that hold every kind of record: a gallery test
for the sequence diagram, and a small set of runs for the multi-run reports.
Each report's command-line entry point runs too."""

from __future__ import annotations

import inspect
import json
import re
import sqlite3
import sys
from contextlib import closing
from dataclasses import replace
from datetime import timedelta

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID

from tiny_test_harness.journal import OUTCOMES, Journal, Record
from tiny_test_harness.pki import CertificateAuthority
from tiny_test_harness.reports import _charts, _dataset, _db, _page, coverage, performance, sequence, stability, timing

GALLERY = "tests/test_gallery.py::test_t42_every_kind_of_record[v1]"


def csr_pem() -> bytes:
    key = ec.generate_private_key(ec.SECP256R1())
    csr = (
        x509.CertificateSigningRequestBuilder()
        .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "gw-001")]))
        .sign(key, hashes.SHA256())
    )
    return csr.public_bytes(serialization.Encoding.PEM)


def set_times(path, times: dict[int, float]) -> None:
    """Give records chosen monotonic times, so gaps are deterministic."""
    with closing(sqlite3.connect(path)) as db, db:
        for seq, t in times.items():
            db.execute("UPDATE records SET mono_time = ?, wall_time = ? WHERE seq = ?", (t, 1.8e9 + t, seq))


def packet(journal, packet_type, sender, fields=None, body=None, **extra):
    attributes = {"packet": packet_type, "sender": sender, "version": 5, "fields": fields or {},
                  "violations": extra.pop("violations", []), "size": 10, **extra}  # fmt: skip
    return journal.append("message", "mqtt.packet", channel="mqtt", connection_id="mqtt-1",
                          direction="inbound" if sender == "client" else "outbound",
                          attributes=attributes, body=body)  # fmt: skip


@pytest.fixture
def gallery(tmp_path):
    """A journal with one test that holds every record type the sequence
    diagram draws, and the test's source file."""
    path = tmp_path / "gallery.db"
    j = Journal(path)
    j.start_test(GALLERY)
    a = j.append
    # Setup: the broker, a chain of proxies in front of it, a token and a directory.
    a("lifecycle", "broker.started", channel="broker", attributes={"port": 1883})
    a("lifecycle", "proxy.listening", channel="mqtt", attributes={"port": 2000, "upstream": "127.0.0.1:1883"})
    a("lifecycle", "proxy.listening", channel="link", attributes={"port": 3000, "upstream": "127.0.0.1:2000"})
    a("lifecycle", "token.created", channel="token", attributes={"label": "gateway", "module": "libsofthsm2.so"})
    a("lifecycle", "file.snapshot", channel="spool", attributes={"path": "/s", "files": ["a.json"]})
    a("lifecycle", "test.call_started")
    a("lifecycle", "test.section", attributes={"title": "1. Everything"})
    a("lifecycle", "dut.started", channel="gw", direction="outbound", attributes={"run": 1})
    a("message", "dut.stdout", channel="gw", direction="inbound", body=b"hello from stdout")
    a("message", "log.event", channel="gw", direction="inbound",
      attributes={"event": "started", "level": "info", "time": "t", "version": "1"})  # fmt: skip
    a("message", "log.event", channel="gw", direction="inbound", attributes={"event": "slow", "level": "warning"})
    a("message", "log.invalid", channel="gw", direction="inbound", body=b"Traceback")
    for line in ("New client connected from 1.2.3.4:5 as gw-001 (p5, c1, k30, u'gw-001').",
                 "New client connected from 1.2.3.4:6 as harness-cloud (p5, c1, k10, u'cloud').",
                 "OpenSSL Error[0]: error:0A000086:SSL routines::certificate verify failed",
                 "Saving in-memory database"):  # fmt: skip
        a("message", "log.text", channel="broker", direction="inbound", attributes={"line": line})
    a("lifecycle", "broker.stop_requested", channel="broker", direction="outbound")
    a("lifecycle", "broker.stopped", channel="broker", attributes={"exit_code": 0})
    a("message", "log.text", channel="other", direction="inbound", attributes={"line": "a log of another kind"})
    # The link and TLS.
    a("lifecycle", "tcp.connected", channel="link", connection_id="link-1", attributes={"peer": "p"})
    a("lifecycle", "tls.client_hello", channel="link", connection_id="link-1", direction="inbound",
      attributes={"versions": ["TLS 1.3"], "ciphers": ["TLS_AES_256_GCM_SHA384"], "groups": ["x25519"],
                  "key_shares": [], "signature_algorithms": [], "server_name": "localhost", "alpn": []})  # fmt: skip
    a("lifecycle", "tls.server_hello", channel="link", connection_id="link-1", direction="outbound",
      attributes={"version": "TLS 1.3", "cipher": "TLS_AES_256_GCM_SHA384", "group": "x25519",
                  "hello_retry": True})  # fmt: skip
    a("lifecycle", "tcp.refused", channel="link", connection_id="link-2")
    a("lifecycle", "tcp.upstream_failed", channel="link", connection_id="link-3", attributes={"error": "refused"})
    a("lifecycle", "tcp.closed", channel="link", connection_id="link-1",
      attributes={"bytes_to_server": 1000, "bytes_to_client": 2000})  # fmt: skip
    # HTTPS with a client certificate, a CSR and a certificate.
    ca = CertificateAuthority("Gallery CA")
    issued = ca.issue("gw-001", valid_for=timedelta(hours=2))
    a("lifecycle", "tcp.accepted", channel="prov", connection_id="prov-1", attributes={"peer": "p"})
    a("lifecycle", "tls.handshake", channel="prov", connection_id="prov-1",
      attributes={"version": "TLSv1.3", "cipher": "TLS_AES_256_GCM_SHA384",
                  "peer_certificate": {"common_name": "gw-001", "serial": "abcdef123456", "sha256": "00"}})  # fmt: skip
    request = a("message", "http.request", channel="prov", connection_id="prov-1", direction="inbound",
                attributes={"method": "POST", "target": "/v1/enroll", "headers": []}, body=csr_pem())  # fmt: skip
    a("result", "expect.passed", channel="prov", related_to=request.seq, attributes={"expected": "an HTTP request"})
    a("message", "http.response", channel="prov", connection_id="prov-1", direction="outbound",
      related_to=request.seq, attributes={"status": 200},
      body=json.dumps({"certificate": issued.chain_pem.decode(), "port": 1883, "ok": True}).encode())  # fmt: skip
    a("message", "http.response", channel="prov", connection_id="prov-1", direction="outbound",
      attributes={"status": 599, "cut_after": 10, "length": 100}, body=b"\x00\x01binary")  # fmt: skip
    a("message", "http.informational", channel="prov", direction="outbound", attributes={"status": 100})
    a("lifecycle", "http.unanswered", channel="prov", related_to=request.seq)
    a("lifecycle", "http.invalid_request", channel="prov", attributes={"error": "bad"})
    a("lifecycle", "http.send_failed", channel="prov", attributes={"status": 200, "error": "reset"})
    a("lifecycle", "fault.connection_dropped", channel="prov", connection_id="prov-1")
    a("lifecycle", "tls.handshake_failed", channel="prov", connection_id="prov-2", attributes={"error": "unknown ca"})
    a("lifecycle", "tcp.closed", channel="prov", connection_id="prov-1",
      attributes={"reason": "client", "bytes_to_server": 10, "bytes_to_client": 20})  # fmt: skip
    # The harness's MQTT client.
    a("lifecycle", "mqtt.connected", channel="cloud")
    a("lifecycle", "mqtt.subscribed", channel="cloud", attributes={"topics": ["devices/#"]})
    a("message", "mqtt.publish", channel="cloud", direction="inbound",
      attributes={"topic": "devices/gw/status", "qos": 1, "retain": True}, body=b'{"state": "online"}')  # fmt: skip
    a("message", "mqtt.publish", channel="cloud", direction="outbound",
      attributes={"topic": "devices/gw/commands", "qos": 1, "retain": False}, body=b"[1, 2]")  # fmt: skip
    a("lifecycle", "mqtt.publish_failed", channel="cloud")
    a("lifecycle", "mqtt.disconnected", channel="cloud")
    # MQTT packets through the proxy.
    packet(j, "CONNECT", "client", {"client_id": "gw-001", "keep_alive": 5, "clean_start": True, "protocol_level": 5,
                                    "will": {"topic": "s", "qos": 1, "retain": True}, "username": "u"})  # fmt: skip
    packet(j, "CONNACK", "server", {"reason_code": 0x87, "session_present": False})
    packet(j, "CONNACK", "server", {"reason_code": 0, "session_present": True}, injected=True)
    packet(j, "SUBSCRIBE", "client", {"subscriptions": [{"topic_filter": "c/#", "qos": 1}]})
    packet(j, "SUBACK", "server", {"reason_codes": [0x80]})
    packet(j, "UNSUBSCRIBE", "client", {"topic_filters": ["c/#"]})
    packet(j, "UNSUBACK", "server", {"reason_codes": [0]})
    packet(j, "PUBLISH", "client", {"topic": "t", "qos": 1, "packet_id": 7, "retain": True, "dup": True}, body=b"x")
    packet(j, "PUBACK", "server", {"packet_id": 7, "reason_code": 0x10})
    packet(j, "PINGREQ", "client", violations=["1 unexpected bytes at the end of PINGREQ"])
    packet(j, "DISCONNECT", "client", {"reason_code": 4})
    for action in ("intercepting", "held", "released", "dropped", "replaced", "answered", "injected", "other"):
        a("lifecycle", f"fault.mqtt_{action}", channel="mqtt", direction="outbound", attributes={"packet": "SUBACK"})
    for action in ("mutating", "mutated", "paced", "stalled", "resumed"):
        a("lifecycle", f"fault.mqtt_{action}", channel="mqtt", direction="outbound",
          attributes={"packet": "SUBACK", "sender": "server", "mutated": "9000"})  # fmt: skip
    a("lifecycle", "fault.hold", channel="link", direction="outbound", attributes={"direction": "to_client"})
    # Files, folded by their numbers.
    for n in (1, 2, 3):
        a("lifecycle", "file.write", channel="spool", direction="outbound", attributes={"name": f"r-00{n}.json"})
        a("lifecycle", "file.created", channel="spool", attributes={"name": f"r-00{n}.json"}, body=b"{}")
    a("lifecycle", "file.delete", channel="spool", direction="outbound", attributes={"name": "a.json"})
    a("lifecycle", "file.deleted", channel="spool", attributes={"name": "a.json"})
    a("lifecycle", "file.modified", channel="spool", attributes={"name": "b.json", "replaced": True}, body=b"{}")
    a("lifecycle", "file.created", channel="spool", attributes={"name": "c.json", "removed": ["token"]},
      body=b'{"token": "[removed: token]"}')  # fmt: skip
    # The token.
    a("lifecycle", "token.key_imported", channel="token", direction="outbound", attributes={"label": "factory"})
    snapshot = a("lifecycle", "token.objects", channel="token", attributes={"objects": [
        {"class": "private_key", "label": "gw-1", "local": True, "never_extractable": True, "sensitive": True},
        {"class": "private_key", "label": "factory", "local": False}]})  # fmt: skip
    a("result", "expect.passed", channel="token", related_to=snapshot.seq, attributes={"expected": "protected key"})
    # Checks without evidence: a failed wait, a data budget, and sequence steps.
    a("result", "expect.failed", channel="gw", attributes={"expected": "log event never"})
    a("result", "expect.passed", attributes={"expected": "data use at most total 9 B", "data": {
        "channels": ["link"], "sent": 1, "received": 2, "limits": {"total": 9}}})  # fmt: skip
    a("result", "expect.passed", channel="gw", related_to=request.seq,
      attributes={"expected": "install, step 1/2", "sequence": {"elapsed": 0.12}})  # fmt: skip
    a("result", "expect.failed", channel="gw",
      attributes={"expected": "install, step 2/2", "sequence": {"elapsed": None}, "problem": "too late"})  # fmt: skip
    a("lifecycle", "custom.thing", channel="gw")
    a("lifecycle", "dut.stop_requested", channel="gw", direction="outbound", attributes={"signal": "SIGTERM"})
    a("lifecycle", "dut.exited", channel="gw", attributes={"run": 1, "exit_code": -9, "expected": False})
    a("lifecycle", "test.call_finished")
    a("lifecycle", "tcp.closed", channel="mqtt", connection_id="mqtt-1",
      attributes={"closed_by": "client", "packets_from_client": 3, "packets_from_server": 2})  # fmt: skip
    j.finish_test("failed", "AssertionError: gallery\nmore")
    last = j.last_seq
    j.close()
    set_times(path, {seq: seq * 0.01 + (0.8 if seq > last // 2 else 0) for seq in range(1, last + 1)})
    source = tmp_path / "tests" / "test_gallery.py"
    source.parent.mkdir()
    source.write_text("def helper():\n    pass\n\n\ndef test_t42_every_kind_of_record(x):\n    assert x\n    y = 1\n")
    return path


def test_the_sequence_model_draws_every_kind_of_record(gallery, tmp_path):
    model = sequence.build(gallery, "t42", None, tmp_path)
    assert loose_ends(model) == [] and not [p for p in model["participants"] if p["side"] == "other"]
    roles = {p["id"]: p["role"] for p in model["participants"]}
    assert roles["broker"] == "MQTT broker" and roles["token"] == "PKCS#11 token"
    assert roles["prov"] == "HTTPS service" and roles["spool"] == "directory" and roles["gw"] == "device under test"
    labels = [s["label"] for s in model["steps"]]
    for expected in ("MQTT session accepted", "TLS handshake rejected", "TLS HelloRetryRequest",
                     "599", "connection refused", "CONNACK · Not authorized", "test sends SUBACK unprompted",
                     "test fault: other", "test writes r-001…003.json", "custom.thing",
                     "2 private keys in the token", "check failed: log event never",
                     "test stops the broker", "broker stopped", "test will mutate the server's SUBACK",
                     "test mutates SUBACK", "test trickles the server's bytes", "test stalls the server's bytes",
                     "the server's bytes flow again"):  # fmt: skip
        assert any(expected in label for label in labels), expected
    secret = next(s for s in model["steps"] if s["label"] == "created c.json")
    assert "removed from the record: token" in secret["detail"]
    request = next(s for s in model["steps"] if s["record"]["type"] == "http.request")
    assert "as gw-001 (serial abcdef12…)" in request["detail"] and "CSR for gw-001" in request["detail"]
    response = next(s for s in model["steps"] if s["label"] == "200 OK")
    assert "certificate gw-001 from Gallery CA, valid 2 h" in response["detail"]
    assert model["source"]["asserts"] == [1]
    assert model["data_budgets"][0]["limits"] == {"total": 9}
    assert "{{" not in sequence.render(model)
    text = sequence.mermaid(model)
    assert "s later" in text and "--x" in text and "-->>" in text
    # The device's log events are a group of their own, shown on request; the
    # default Mermaid view leaves them out.
    events = [st for st in model["steps"] if st["record"]["type"] == "log.event"]
    assert [st["label"] for st in events] == ["started", "slow"]
    assert all(st["group"] == "events" for st in events)
    assert "started" not in text and "slow" not in text


def loose_ends(model) -> list[str]:
    """The steps that begin or end at nobody: the page draws them past its edge."""
    drawn = {p["id"] for p in model["participants"]}
    return [s["label"] for s in model["steps"] if s["kind"] != "marker"
            and (s["source"] not in drawn or (s["kind"] == "arrow" and s["target"] not in drawn))]  # fmt: skip


def without_a_device(tmp_path, brokers: tuple[str, ...]) -> dict:
    path = tmp_path / "nobody.db"
    j = Journal(path)
    j.start_test("tests/test_x.py::test_servers_only")
    for port, broker in enumerate(brokers, 1):
        j.append("lifecycle", "broker.started", channel=broker, attributes={"port": port})
    j.append("lifecycle", "test.call_started")
    j.append("lifecycle", "mqtt.connected", channel="cloud")
    for direction in ("outbound", "inbound"):
        j.append("message", "mqtt.publish", channel="cloud", direction=direction,
                 attributes={"topic": direction}, body=b"x")  # fmt: skip
    j.append("message", "http.request", channel="web", connection_id="web-1", direction="inbound",
             attributes={"method": "GET", "target": "/"})  # fmt: skip
    j.append("message", "http.response", channel="web", connection_id="web-1", direction="outbound",
             attributes={"status": 200})  # fmt: skip
    j.append("message", "file.created", channel="spool", attributes={"name": "a"}, body=b"x")
    j.append("expectation", "expect.passed", attributes={"expected": "little data"})
    j.append("lifecycle", "test.call_finished")
    j.finish_test("passed")
    j.close()
    return sequence.build(path, "servers_only", None, tmp_path)


def test_without_a_device_every_arrow_has_two_ends(tmp_path):
    model = without_a_device(tmp_path, ("broker",))
    assert loose_ends(model) == []
    [other] = [p for p in model["participants"] if p["side"] == "other"]
    assert (other["label"], other["role"]) == ("other side", "no device recorded")
    other = other["id"]
    arrows = {s["label"]: (s["source"], s["target"], s["via"]) for s in model["steps"] if s["kind"] == "arrow"}
    assert arrows == {
        "CONNECT": ("cloud", "broker", None),
        "PUBLISH outbound": ("cloud", "broker", None),  # the broker is as far as it is known to go
        "PUBLISH inbound": ("broker", "cloud", None),
        "GET /": (other, "web", None),
        "200 OK": ("web", other, None),
        "created a": (other, "spool", None),
    }
    assert ": GET /" in sequence.mermaid(model)  # it was left out before: nobody sent it


@pytest.mark.parametrize("brokers", [(), ("one", "two")])
def test_a_client_whose_broker_is_not_known_connects_in_a_note(tmp_path, brokers):
    model = without_a_device(tmp_path, brokers)
    assert loose_ends(model) == []
    assert [(s["kind"], s["source"]) for s in model["steps"] if s["label"] == "CONNECT"] == [("note", "cloud")]


@pytest.mark.parametrize(
    ("attributes", "label", "detail"),
    [
        ({"acl": ["topic read a", "topic write b"]}, "test replaces the access rules", "topic read a, topic write b"),
        ({"acl": []}, "test replaces the access rules", "no rules"),
        ({"acl": None, "revocation_lists": [{"revoked": []}, {"revoked": []}]},
         "test replaces the revocation lists", "no certificate revoked"),
        ({"acl": None, "revocation_lists": [{"revoked": ["1d52868e77"]}, {"revoked": []}]},
         "test replaces the revocation lists", "1 certificate revoked (serial 1d52868e…)"),
        ({"acl": ["topic read a"], "revocation_lists": [{"revoked": ["a1", "a2"]}, {"revoked": ["a3", "a4", "a5"]}]},
         "test replaces the access rules and the revocation lists",
         "topic read a · 5 certificates revoked (serials a1, a2, a3 and 2 more)"),
        ({"acl": None}, "test reloads the broker's configuration", ""),
    ],
)  # fmt: skip
def test_a_change_of_the_brokers_rules_is_in_view(tmp_path, attributes, label, detail):
    """What the test changed explains why the broker refuses a device from
    then on, so it is shown without being asked for."""
    path = tmp_path / "reload.db"
    j = Journal(path)
    j.start_test("tests/test_x.py::test_reload")
    j.append("lifecycle", "broker.started", channel="broker",
             attributes={"port": 1, "revocation_lists": [{"revoked": ["b1"]}]})  # fmt: skip
    j.append("lifecycle", "test.call_started")
    j.append("lifecycle", "broker.reload_requested", channel="broker", direction="outbound", attributes=attributes)
    j.append("lifecycle", "broker.reloaded", channel="broker")
    j.append("lifecycle", "test.call_finished")
    j.finish_test("passed")
    j.close()
    model = sequence.build(path, "test_reload", None, tmp_path)
    steps = {s["record"]["type"]: s for s in model["steps"]}
    assert steps["broker.started"]["detail"] == "1 certificate revoked (serial b1)"
    change = steps["broker.reload_requested"]
    assert (change["label"], change["detail"], change["kind"], change["group"]) == (label, detail, "action", "")
    assert steps["broker.reloaded"]["group"] == "connections"
    assert label in sequence.mermaid(model)


def test_the_sequence_command_line(gallery, tmp_path, monkeypatch, capsys):
    for fmt, name in (("html", "out.html"), ("mermaid", "out.mmd")):
        monkeypatch.setattr(sys, "argv", ["sequence", str(gallery), "t42", "--format", fmt,
                                          "--source-root", str(tmp_path), "-o", str(tmp_path / name)])  # fmt: skip
        sequence.main()
        assert (tmp_path / name).stat().st_size > 0
    assert "steps" in capsys.readouterr().out

    # Without -o, the file is named for its format.
    monkeypatch.chdir(tmp_path)
    for fmt, name in (("html", "sequence.html"), ("mermaid", "sequence.mmd")):
        monkeypatch.setattr(sys, "argv", ["sequence", str(gallery), "t42", "--format", fmt])
        sequence.main()
        text = (tmp_path / name).read_text()
        assert text.startswith("sequenceDiagram") if fmt == "mermaid" else "<title>" in text


def test_a_test_that_reached_no_device_is_still_drawn(tmp_path, capsys, monkeypatch):
    # For example, the broker failed to start, so only its log was recorded.
    path = tmp_path / "early.db"
    j = Journal(path)
    j.start_test("tests/test_x.py::test_broker_fails")
    j.append("lifecycle", "test.call_started")
    j.append("message", "log.text", channel="broker", direction="inbound",
             attributes={"line": "Error: Unable to open config file /x."})  # fmt: skip
    j.append("lifecycle", "test.call_finished")
    j.finish_test("error", "broker did not start")
    j.close()
    monkeypatch.chdir(tmp_path)
    for fmt in ("html", "mermaid"):
        monkeypatch.setattr(sys, "argv", ["sequence", str(path), "broker_fails", "--format", fmt])
        sequence.main()
    assert "nothing was recorded at the device's edges" in (tmp_path / "sequence.mmd").read_text()
    assert "<title>" in (tmp_path / "sequence.html").read_text()


def test_body_and_certificate_descriptions():
    assert sequence._duration(86400) == "1 d" and sequence._duration(7200) == "2 h"
    assert sequence._duration(300) == "5 min" and sequence._duration(5) == "5 s"
    assert sequence.describe_pem("-----BEGIN CERTIFICATE-----\nnot base64\n-----END CERTIFICATE-----") is None
    assert sequence.describe_pem("-----BEGIN SOMETHING-----") is None
    assert sequence.describe_body(None) == ("", "")
    assert sequence.describe_body(b"\xff\xfe")[0] == "2 B binary"
    assert sequence.describe_body(b"plain text") == ("", "plain text")
    assert sequence.describe_body(b"[1, 2]")[0] == ""
    # CBOR: a map, summed up as JSON is, then the bytes as sent.
    summary, preview = sequence.describe_body(bytes.fromhex("a2617601636d6170a1616b4101"))
    assert summary == "CBOR, v=1"
    assert '"map": {\n    "k": "h\'01\'"' in preview
    assert preview.endswith("As sent, 13 B:\na2 61 76 01 63 6d 61 70 a1 61 6b 41 01")
    assert sequence.describe_body(bytes(200) + b"\xa0")[0] == "201 B binary"  # not one CBOR item
    assert sequence.describe_body(b"\x18\xff")[0] == "2 B binary"  # one number: likely not CBOR
    summary, preview = sequence.describe_body(json.dumps({f"k{i}": "v" * 3000 for i in range(5)}).encode())
    assert summary.count("=") == 4 and preview.endswith("…")
    assert sequence.describe_body(("x" * (sequence.MAX_PREVIEW + 10)).encode())[1].endswith("…")
    assert sequence.title_of("t.py::test_tour_of_a_gateway") == ("Tour of a sequence", "Tour of a gateway")
    assert sequence._span("r-1-2.json", "r-3.json") == "r-1-2.json … r-3.json"
    assert sequence._span("same-1", "same-1") == "same-1"
    assert sequence.test_source("missing.py::test_x", sequence.TEMPLATE.parent) is None
    assert sequence.test_source("sequence.py::not_there", sequence.TEMPLATE.parent) is None
    assert sequence.mqtt_label("UNKNOWN", {}, None, 0) == ("UNKNOWN", "")


def test_certificates_are_not_described_without_cryptography(monkeypatch):
    issued = CertificateAuthority("CA").issue("gw-1")
    assert sequence.describe_pem(issued.chain_pem.decode())
    monkeypatch.setitem(sys.modules, "cryptography", None)  # as if it were not installed
    assert sequence.describe_pem(issued.chain_pem.decode()) is None


@pytest.mark.parametrize(
    ("kind", "fields", "version", "expected"),
    [
        ("CONNECT", {"client_id": "d", "keep_alive": 60, "protocol_level": 4},
         4, ("CONNECT · MQTT 3.1.1", "client 'd' · keep-alive 60 s")),
        ("CONNECT", {"client_id": "d", "keep_alive": 5, "protocol_level": 5, "clean_start": True,
                     "will": {"topic": "s", "qos": 1, "retain": False}, "username": ""},
         5, ("CONNECT · MQTT 5.0", "client 'd' · keep-alive 5 s · clean start · will s QoS 1 · user ")),
        ("PUBLISH", {"topic": "t", "qos": 0}, 5, ("PUBLISH t", "QoS 0 · 3 B")),
        ("PUBLISH", {"topic": "t", "qos": 1, "packet_id": 9, "retain": True, "dup": True},
         5, ("PUBLISH t", "QoS 1 · id 9 · retained · DUP · 3 B")),
        ("PUBACK", {"packet_id": 9, "reason_code": 0}, 5, ("PUBACK id 9", "")),
    ],
)  # fmt: skip
def test_mqtt_packets_are_labelled_with_what_matters(kind, fields, version, expected):
    assert sequence.mqtt_label(kind, fields, version, 3) == expected


# --- The multi-run reports -------------------------------------------------------


def make_run(directory, name, label, outcomes: dict[str, tuple[str, str | None]], durations: dict[str, float]):
    """One journal: each test has a call, an HTTP exchange, a log event and a
    closed connection, with a wait between them."""
    path = directory / f"{name}.db"
    j = Journal(path)
    j.set_metadata(label=label, dut="gateway")
    times, extra = {}, 0.0
    for test_id, (outcome, message) in outcomes.items():
        if outcome == "missing":
            continue
        j.start_test(test_id)
        first = j.append("lifecycle", "test.call_started")
        j.append("lifecycle", "dut.started", channel="gw", attributes={"run": 1})
        j.append("message", "http.request", channel="prov", direction="inbound",
                 attributes={"method": "GET", "target": "/x"}, body=b'{"id": 1}')  # fmt: skip
        j.append("message", "http.response", channel="prov", direction="outbound", attributes={"status": 200},
                 body=b'{"id": 1}')  # fmt: skip
        j.append("message", "log.event", channel="gw", direction="inbound", attributes={"event": "event_a"})
        j.append("message", "mqtt.publish", channel="cloud", direction="outbound", attributes={"topic": "c"},
                 body=b'{"command": "reboot"}')  # fmt: skip
        j.append("lifecycle", "fault.hold", channel="link")
        j.append("lifecycle", "file.write", channel="spool", attributes={"name": "r-001.json"})
        j.append("lifecycle", "tcp.closed", channel="link", attributes={"bytes_to_server": 100, "bytes_to_client": 50})
        last = j.append("lifecycle", "test.call_finished")
        if outcome != "unfinished":
            j.finish_test(outcome, message)
        for seq in range(first.seq, last.seq + 1):
            times[seq] = extra + (seq - first.seq) * 0.01 + (0.5 if seq == first.seq + 3 else 0)
        extra += 10
    j.close()
    set_times(path, times)
    with closing(sqlite3.connect(path)) as db, db:
        for test_id, seconds in durations.items():
            db.execute("UPDATE tests SET started_at = 1.8e9 - 1, finished_at = 1.8e9 - 1 + ? WHERE test_id = ?",
                       (seconds, test_id))  # fmt: skip
    return path


@pytest.fixture
def runs_dir(tmp_path):
    directory = tmp_path / "runs"
    directory.mkdir()
    ids = [f"tests/t.py::test_t{n}_thing_{n}" for n in (1, 2, 3)] + ["tests/t.py::" + "test_" + "x" * 60]
    passed = {i: ("passed", None) for i in ids}
    make_run(directory, "none-0", "no bug", passed, {ids[0]: 1.0, ids[1]: 2.0})
    make_run(directory, "none-1", "no bug",
             {**passed, ids[2]: ("failed", "AssertionError: /tmp/abc/x 0xdeadbeef01 took 1.5 s")},
             {ids[0]: 3.0, ids[1]: 2.1})  # fmt: skip
    make_run(directory, "bug-a-0", "bug-a", {**passed, ids[0]: ("failed", "AssertionError: wrong 42"),
                                             ids[1]: ("unfinished", None), ids[3]: ("missing", None)}, {})  # fmt: skip
    same_failure = ("failed", "AssertionError: /tmp/abc/x 0xdeadbeef01 took 1.5 s")
    make_run(directory, "bug-b-0", "bug-b", {**passed, ids[2]: same_failure}, {})
    return directory


def run_main(module, monkeypatch, capsys, *args) -> str:
    monkeypatch.setattr(sys, "argv", [module.__name__, *map(str, args)])
    module.main()
    return capsys.readouterr().out


def test_multi_run_reports_from_the_command_line(runs_dir, tmp_path, monkeypatch, capsys):
    source = tmp_path / "dut.py"
    source.write_text('log("event_a")\nlog("event_b")\nlog("event_a")\n')
    latencies = tmp_path / "latencies.toml"
    latencies.write_text("""
[[latency]]
name = "Request to response"
from = { type = "http.request" }
to = { type = "http.response", status = 200 }
same = ["id"]
[[latency]]
name = "Never happens"
from = { type = "dut.started" }
to = { type = "log.event", event = "nope" }
""")
    out = tmp_path / "out.html"
    assert "4 runs" in run_main(stability, monkeypatch, capsys, runs_dir, "-o", out)
    page = out.read_text()
    assert "flaky" in page and "also in clean runs" in page and "varies" in page
    assert "4 runs" in run_main(timing, monkeypatch, capsys, runs_dir, "-o", out)
    assert "4 runs" in run_main(performance, monkeypatch, capsys, runs_dir, "--latencies", latencies, "-o", out)
    assert "Never happens" in out.read_text()
    assert "4 runs" in run_main(coverage, monkeypatch, capsys, runs_dir, "--events-from", source, "-o", out)
    assert "event_b" in out.read_text()
    assert coverage.catalogue([source]) == ["event_a", "event_b"]


def test_an_inconclusive_test_is_flaky_but_catches_no_bug(tmp_path):
    unclear = {"t::test_t1_x": ("inconclusive", "Inconclusive: 3 log lines are missing")}
    runs = [make_run(tmp_path, "none-0", "no bug", unclear, {}), make_run(tmp_path, "bug-a-0", "bug-a", unclear, {})]
    page = stability.render(_dataset.load(runs))
    assert "1 flaky</text>" in page and "Inconclusive: &lt;n&gt; log lines are missing" in page
    assert '"chip bad">missed' in page and '"chip ok">caught' not in page

    # Nor does it hide one: a failure under the bug is still a catch.
    failed = {"t::test_t1_x": ("failed", "AssertionError")}
    runs[1] = make_run(tmp_path, "bug-b-0", "bug-b", failed, {})
    assert '"chip ok">caught' in stability.render(_dataset.load(runs))


def test_timing_without_usable_runs(tmp_path):
    path = tmp_path / "none-0.db"
    j = Journal(path)
    j.start_test("t::test_x")
    j.finish_test("passed")
    j.close()
    assert "No clean runs with test.call_* records" in timing.render(_dataset.load([path]))


def test_dataset_and_page_helpers():
    def rec(type, direction=None, body=None, **attributes):
        return Record(seq=1, kind="message", type=type, wall_time=0, mono_time=0, channel="c",
                      direction=direction, attributes=attributes, body=body)  # fmt: skip

    assert _dataset.brief(rec("http.request", method="GET", target="/a")) == "GET /a"
    assert _dataset.brief(rec("http.response", status=204)) == "HTTP 204"
    assert _dataset.brief(rec("mqtt.publish", "outbound", topic="a/b")) == "publish …/b"
    assert _dataset.brief(rec("mqtt.publish", "inbound", topic="a/b")) == "message …/b"
    assert _dataset.brief(rec("log.event", event="e")) == "log e"
    assert _dataset.brief(rec("log.text")) == "c log"
    assert _dataset.brief(rec("file.created", name="r-12.json")) == "created r-*.json"
    assert _dataset.brief(rec("test.section", title="x" * 40)).endswith("…")
    assert _dataset.brief(rec("test.call_started")) == "test function start"
    assert _dataset.brief(rec("other.thing")) == "other.thing"
    assert _dataset.stimulus_label(rec("dut.started", run=2)) == "process restarted"
    assert _dataset.stimulus_label(rec("http.response", status=200, cut_after=3)) == "HTTP 200 (cut short)"
    assert _dataset.stimulus_label(rec("fault.connection_dropped")) == "HTTP connection dropped"
    assert _dataset.stimulus_label(rec("fault.hold")) == "hold"
    assert _dataset.stimulus_label(rec("mqtt.publish", "outbound", body=b"not json", topic="a")) == "publish …/a"
    assert _dataset.stimulus_label(rec("file.write", name="a.json")) == "test writes a.json"
    assert _dataset.stimulus_label(rec("log.event")) is None
    assert _dataset.percentile([4.0], 95) == 4.0
    assert _dataset.TestRun("t.py::test_t3_x", "passed", None, 0, 1).name == "T3 x"
    assert [_page.seconds(v) for v in (12, 1.5, 0.5, 0.005)] == ["12.0 s", "1.50 s", "500 ms", "5.0 ms"]
    assert [_page.size(v) for v in (2e6, 20000, 1500, 10)] == ["2.0 MB", "20 kB", "1.5 kB", "10 B"]
    assert _charts.bar(0, 0, 0, 10, "red", True) == ""
    assert stability.signature(None) == "(no message)"
    assert _db.text(None) is None and _db.text(b"\xff") is None


def test_report_database_errors(tmp_path):
    with pytest.raises(SystemExit, match="no such file"):
        _db.connect(tmp_path / "missing.db")
    path = tmp_path / "j.db"
    j = Journal(path)
    for name in ("t::test_one", "t::test_two"):
        j.start_test(name)
        j.finish_test("passed")
    j.close()
    db = _db.connect(path)
    with pytest.raises(SystemExit, match="no test matches"):
        _db.find_test(db, "three")
    with pytest.raises(SystemExit, match="matches several tests"):
        _db.find_test(db, "test_")
    db.close()


def test_log_events_between_two_programs_are_arrows(tmp_path):
    """LOG-9: an event sent `to` or received `from` a peer is an arrow; a
    message both sides log is drawn once, by its sender."""
    path = tmp_path / "peers.db"
    j = Journal(path)
    j.start_test("tests/test_tls.py::test_hello")
    a = j.append
    a("lifecycle", "test.call_started")
    for name in ("client", "server"):
        a("lifecycle", "dut.started", channel=name, direction="outbound", attributes={"run": 1})

    def event(channel, **fields):
        a("message", "log.event", channel=channel, direction="inbound", attributes={"level": "info", **fields})

    event("client", event="tls.sent", to="server", message="ClientHello", sni="api.example")
    event("server", event="tls.received", **{"from": "client"}, message="ClientHello", sni="api.example")
    event("server", event="tls.sent", to="client", message="ServerHello", alpn="hello/2")
    event("client", event="tls.received", **{"from": "server"}, message="ServerHello")
    event("client", event="tls.received", **{"from": "server"}, message="Finished")  # the server didn't log it
    event("client", event="hello.sent", to="resolver")  # a peer with no records of its own
    event("client", event="tls.state", state="connected")
    a("lifecycle", "test.call_finished")
    j.finish_test("passed", None)
    j.close()
    model = sequence.build(path, "test_hello", None, tmp_path)
    roles = {p["id"]: p["role"] for p in model["participants"]}
    assert roles == {"client": "device under test", "server": "device under test", "resolver": "peer"}
    arrows = [(s["source"], s["target"], s["label"], s["detail"]) for s in model["steps"] if s["kind"] == "arrow"]
    assert arrows == [
        ("client", "server", "ClientHello", "sni=api.example"),
        ("server", "client", "ServerHello", "alpn=hello/2"),
        ("server", "client", "Finished", ""),
        ("client", "resolver", "hello.sent", ""),
    ]
    received = [s for s in model["steps"] if s["label"].startswith("received ")]
    assert [(s["source"], s["label"], s["group"]) for s in received] == [
        ("server", "received ClientHello", "events"),
        ("client", "received ServerHello", "events"),
    ]
    text = sequence.mermaid(model)
    assert "->>p1: ClientHello" in text and "received ClientHello" not in text


def _peer_steps(tmp_path, events):
    """The steps drawn for (seconds, program, "to" or "from", message) events
    between a client and a server."""
    j = Journal(tmp_path / "swapped.db")
    j.start_test("t")
    records = []
    for name in ("client", "server"):
        records.append(j.append("lifecycle", "dut.started", channel=name, direction="outbound", attributes={"run": 1}))
    start = records[0].mono_time
    for seconds, program, way, message in events:
        peer = "server" if program == "client" else "client"
        attributes = {"event": "tls", way: peer, "message": message}
        r = j.append("message", "log.event", channel=program, direction="inbound", attributes=attributes)
        records.append(replace(r, mono_time=start + seconds))
    j.finish_test("passed", None)
    j.close()
    steps = [s for s in sequence._Builder(records).build() if s.record["type"] == "log.event"]
    return [(s.kind, s.source, s.target, s.label, s.group) for s in steps]


def test_a_message_recorded_by_its_receiver_first_is_drawn_once(tmp_path):
    """LOG-9: the two programs' logs are read independently, so a receiver's
    event can come before its sender's."""
    steps = _peer_steps(
        tmp_path,
        [
            (0.001, "server", "from", "ping"),  # received, recorded first
            (0.002, "client", "to", "ping"),
            (0.003, "client", "to", "ping"),  # the same message again, in order
            (0.004, "server", "from", "ping"),
            (0.005, "server", "from", "ping"),  # and swapped again
            (0.006, "client", "to", "ping"),
        ],
    )
    arrow = ("arrow", "client", "server", "ping", "")
    note = ("note", "server", None, "received ping", "events")
    assert steps == [note, arrow, arrow, note, note, arrow]


def test_a_message_sent_long_after_one_received_is_another_message(tmp_path):
    steps = _peer_steps(tmp_path, [(0.0, "server", "from", "ping"), (5.0, "client", "to", "ping")])
    assert steps == [("arrow", "client", "server", "ping", "")] * 2


def test_a_log_event_can_explain_itself(tmp_path):
    """LOG-10: `about` is shown as text with links, not among the attributes."""
    j = Journal(tmp_path / "about.db")
    j.start_test("t")

    def event(**attributes):
        return j.append(
            "message", "log.event", channel="dut", direction="inbound", attributes={"event": "e", **attributes}
        )

    records = [
        event(about="One.\n\nTwo.", n=1),
        event(
            to="peer", about={"text": "Sent.", "links": {"RFC": "https://a.example/#1", "No": "javascript:alert(1)"}}
        ),
        event(about={"links": {"RFC": "https://a.example"}}),  # no text: an attribute like any other
        event(about=7),
        event(about={"text": "Odd.", "links": ["https://a.example"]}),
    ]
    j.finish_test("passed", None)
    j.close()
    steps = sequence._Builder(records).build()
    assert [s.about for s in steps] == [
        {"text": ["One.", "Two."], "links": []},
        {"text": ["Sent."], "links": [{"title": "RFC", "url": "https://a.example/#1"}]},
        None,
        None,
        {"text": ["Odd."], "links": []},
    ]
    assert ["about" in s.record["attributes"] for s in steps] == [False, False, True, True, False]
    assert [s.detail for s in steps] == ["n=1", "", "", "", ""]
    assert records[0].attributes["about"] == "One.\n\nTwo."  # the journal keeps it


def test_a_report_can_use_its_own_words():
    """RUN-8: each word has its place in the page, and a wrong name is refused."""
    page = sequence.TEMPLATE.read_text()
    for name in sequence.WORDS - {"notes", "outcome", "duration", "checks"}:
        assert page.count(f'data-word="{name}"') == 1, name
    for name in ("notes", "outcome", "duration", "checks"):
        assert f"words.{name}" in page
    assert set(re.findall(r'data-word="(\w+)"', page)) <= sequence.WORDS
    # How the test ended, in other words, keeps the colour of its outcome.
    assert 'pill.className = "pill " + t.outcome; pill.textContent = words.outcome ?? t.outcome;' in page
    assert all(f".pill.{outcome}" in page for outcome in (*OUTCOMES, "unfinished"))

    def model():
        return {"test": {"id": "a.py::test_b"}}

    given = {"events": "Inside </script>", "stimulus": "", "notes": ["One."]}
    drawn = sequence.render(model(), given)
    data = json.loads(re.search(r'id="seq-data">(.*?)</script>', drawn, re.DOTALL)[1])
    assert data["words"] == given
    assert '"words"' in sequence.render(model())
    with pytest.raises(ValueError, match="eventz"):
        sequence.render(model(), {"eventz": "x"})


def test_the_model_is_as_its_description_says(gallery, tmp_path, monkeypatch):
    """What `sequence.build` promises: every field, and every value of those
    that have a few. The two journals together have them all."""
    path = tmp_path / "more.db"
    j = Journal(path)
    j.start_test("t::test_more")
    started = j.append("lifecycle", "test.call_started")
    for name in ("r-001.json", "r-002.json"):
        j.append("lifecycle", "file.created", channel="spool", attributes={"name": name})
    j.append("result", "expect.inconclusive", channel="gw", related_to=started.seq, attributes={"expected": "x"})
    j.append("message", "log.event", channel="gw", direction="inbound",
             attributes={"event": "on", "about": {"text": "One.", "links": {"RFC": "https://a.example/"}}})  # fmt: skip
    j.append("lifecycle", "test.section", attributes={"title": "Part"})
    j.append("lifecycle", "test.call_finished")
    j.finish_test("inconclusive")
    j.close()
    monkeypatch.chdir(tmp_path)  # where the test IDs' paths start, unless told
    models = [sequence.build(gallery, "t42"), sequence.build(path, "more")]
    assert models[0]["source"] == sequence.test_source(GALLERY, tmp_path) is not None

    steps = [s for m in models for s in m["steps"]]
    parts = {
        "The model": models,
        "`test`": [m["test"] for m in models],
        "A participant": [p for m in models for p in m["participants"]],
        "A step": steps,
        "A step's check": [c for s in steps for c in s["checks"]],
        "A step's record": [s["record"] for s in steps],
        "A participant's data use": [u for m in models for u in m["data_use"]],
    }
    described = dict(re.findall(r"^- \*\*(.+?)[:,]\*\* ?(.*?)(?=^- |\Z)", inspect.getdoc(sequence.build), re.M | re.S))
    assert described.keys() == parts.keys()
    for part, items in parts.items():
        found = {key for item in items for key in item}
        if part == "A step":  # its explanation is described with it
            found |= {key for s in steps if s["about"] for key in (*s["about"], *s["about"]["links"][0])}
        assert set(re.findall(r"`(\w+)`", described[part])) == found, part
        for key in ("outcome", "side", "kind", "style", "phase", "group"):
            if values := re.search(rf"`{key}`\s+\(([^)]*\"[^)]*)\)", described[part]):
                assert {i[key] for i in items} <= set(re.findall(r'"(\w*)"', values[1])), key


def test_an_event_that_breaks_its_contract_shows_a_failed_check(tmp_path):
    db = tmp_path / "violation.db"
    j = Journal(db)
    j.start_test("t::test_violation")
    broken = j.append("message", "log.event", channel="gw", direction="inbound", attributes={"event": "started"})
    found = {"event": "started", "expected": "log contract gateway 1", "problem": "port is missing"}
    j.append("result", "log.violation", channel="gw", related_to=broken.seq, attributes=found)
    j.finish_test("failed")
    j.close()
    checks = [c for step in sequence.build(db, "violation", None, tmp_path)["steps"] for c in step["checks"]]
    assert [(c["passed"], c["expected"]) for c in checks] == [(False, "log contract gateway 1: port is missing")]


def test_an_inconclusive_check_is_drawn_on_the_gap_apart_from_failures(tmp_path):
    db = tmp_path / "gap.db"
    j = Journal(db)
    j.start_test("t::test_gap")
    j.append("lifecycle", "test.call_started")
    event = j.append("message", "log.event", channel="gw", direction="inbound", attributes={"event": "started"})
    gap = j.append("lifecycle", "log.gap", channel="gw", related_to=event.seq, attributes={"missing": 3, "since": 1})
    found = {"expected": "no log event failed", "problem": "3 log lines are missing"}
    j.append("result", "expect.inconclusive", channel="gw", related_to=gap.seq, attributes=found)
    j.append("result", "expect.inconclusive", channel="gw", attributes=found)
    j.append("lifecycle", "test.call_finished")
    j.finish_test("inconclusive")
    j.close()
    model = sequence.build(db, "gap", None, tmp_path)
    drawn = {step["label"]: step for step in model["steps"] if step["checks"]}
    text = "no log event failed: 3 log lines are missing"
    assert set(drawn) == {"3 log lines missing", f"inconclusive: {text}"}
    assert all(step["style"] == "warn" and step["checks"][0]["inconclusive"] for step in drawn.values())
    assert "3 log lines missing ?" in sequence.mermaid(model)
