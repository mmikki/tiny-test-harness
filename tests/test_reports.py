"""Smoke tests for the report prototypes, on a small hand-made journal."""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

from tiny_test_harness.journal import Journal
from tiny_test_harness.reports import _dataset, coverage, performance, sequence, stability, timing

TEST_ID = "tests/test_fake.py::test_t99_renewal"


def fake_journal(path, label=None, metadata=None):
    journal = Journal(path)
    if label:
        journal.set_metadata(label=label)
    if metadata:
        journal.set_metadata(**metadata)
    journal.start_test(TEST_ID)
    journal.append("lifecycle", "broker.started", channel="broker", attributes={"port": 1883})
    journal.append("lifecycle", "proxy.listening", channel="link",
                   attributes={"port": 9000, "upstream": "127.0.0.1:1883"})  # fmt: skip
    journal.append("lifecycle", "test.call_started")
    journal.append("lifecycle", "dut.started", channel="gw", attributes={"run": 1})
    journal.append("lifecycle", "tcp.connected", channel="link", connection_id="link-1")
    journal.append("message", "log.event", channel="gw", direction="inbound",
                   attributes={"event": "started", "level": "info"})  # fmt: skip
    request = journal.append("message", "http.request", channel="prov", connection_id="prov-1",
                             direction="inbound", attributes={"method": "POST", "target": "/v1/renew"},
                             body=b"csr")  # fmt: skip
    journal.append("result", "expect.passed", channel="prov", related_to=request.seq,
                   attributes={"expected": "an HTTP request"})  # fmt: skip
    journal.append("message", "http.response", channel="prov", connection_id="prov-1",
                   direction="outbound", related_to=request.seq, attributes={"status": 503})  # fmt: skip
    journal.append("message", "mqtt.publish", channel="cloud", direction="inbound",
                   attributes={"topic": "devices/gw/status", "qos": 1, "retain": True},
                   body=json.dumps({"state": "online"}).encode())  # fmt: skip
    journal.append("lifecycle", "test.call_finished")
    journal.append("lifecycle", "tcp.closed", channel="link", connection_id="link-1",
                   attributes={"bytes_to_server": 100, "bytes_to_client": 200})  # fmt: skip
    journal.append("lifecycle", "tcp.closed", channel="prov", connection_id="prov-1",
                   attributes={"reason": "client", "bytes_to_server": 30, "bytes_to_client": 40})  # fmt: skip
    journal.append("result", "expect.passed", attributes={
        "expected": "data use at most total 400 B",
        "data": {"channels": ["link", "prov"], "sent": 130, "received": 240, "limits": {"total": 400}},
    })  # fmt: skip
    journal.finish_test("passed")
    journal.close()


# What makes a browser fetch something when a page opens (RUN-7).
LOADS = re.compile(r"<(link|img|iframe|script)\b[^>]*(href|src)=|@import|url\((?!#)|\bfetch\(", re.IGNORECASE)


def test_sequence_model_draws_arrows_and_attaches_checks(tmp_path):
    fake_journal(tmp_path / "none-0.db")
    model = sequence.build(tmp_path / "none-0.db", "t99", None, tmp_path)
    steps = {s["record"]["type"]: s for s in model["steps"]}
    request = steps["http.request"]
    assert (request["source"], request["target"], request["phase"]) == ("gw", "prov", "test")
    assert [c["expected"] for c in request["checks"]] == ["an HTTP request"]
    assert steps["http.response"]["label"] == "503 Service Unavailable"
    assert steps["mqtt.publish"]["via"] == "broker"
    assert steps["tcp.connected"]["target"] == "broker"  # the proxy is drawn as the broker
    assert steps["broker.started"]["phase"] == "setup"
    assert steps["tcp.closed"]["phase"] == "teardown"
    page = sequence.render(model)
    assert "{{" not in page and not LOADS.search(page)
    assert "->>" in sequence.mermaid(model)


def test_sequence_model_sums_data_use_and_budgets(tmp_path):
    fake_journal(tmp_path / "none-0.db")
    model = sequence.build(tmp_path / "none-0.db", "t99", None, tmp_path)
    assert model["data_use"] == [
        {"participant": "broker", "connections": 1, "sent": 100, "received": 200},
        {"participant": "prov", "connections": 1, "sent": 30, "received": 40},
    ]
    [budget] = model["data_budgets"]
    assert (budget["passed"], budget["channels"], budget["limits"]) == (True, ["broker", "prov"], {"total": 400})
    note = next(s for s in model["steps"] if s["record"]["attributes"].get("data"))
    assert note["source"] == "gw"  # drawn on the device's lifeline


def test_multi_run_reports_render(tmp_path):
    fake_journal(tmp_path / "none-0.db")
    fake_journal(tmp_path / "some-bug-0.db")
    runs = _dataset.load(_dataset.journals([tmp_path]))
    assert [r.label for r in runs] == ["no bug", "some-bug"]
    measured = timing.measure(runs[0].tests[TEST_ID])
    assert measured["body"] > 0 and measured["waiting"] == 0
    latencies = [performance.Latency("Error to status", {"type": "http.response", "status": 503},
                                     {"type": "mqtt.publish", "topic": "devices/+/status"})]  # fmt: skip
    pages = [timing.render(runs), stability.render(runs), performance.render(runs, latencies, "x.toml"),
             coverage.render(runs, ["started", "renewed"], [])]  # fmt: skip
    for page in pages:
        assert not LOADS.search(page)
    assert all(page.startswith("<title>") for page in pages)
    assert "renewed" in pages[3]


def test_label_comes_from_run_metadata(tmp_path):
    fake_journal(tmp_path / "anything.db", label="late-renewal")
    assert [r.label for r in _dataset.load([tmp_path / "anything.db"])] == ["late-renewal"]


@pytest.mark.parametrize(
    ("name", "metadata", "label"),
    [
        ("harness.db", {"host": "h"}, "no bug"),  # the plugin's own name for a journal
        ("nightly-3.db", {"host": "h"}, "no bug"),
        ("harness.db", {"host": "h", "bugs": []}, "no bug"),
        ("harness.db", {"host": "h", "bugs": ["b-1", "b-2"]}, "b-1, b-2"),
        ("harness.db", {"label": "b-3", "bugs": ["b-1"]}, "b-3"),
        ("harness.db", {"label": "none"}, "no bug"),
        # From before run metadata: named by scripts/bug_matrix.py, or not.
        ("late-renewal-0.db", {}, "late-renewal"),
        ("none-0.db", {}, "no bug"),
        ("harness.db", {}, "no bug"),
    ],
)
def test_a_run_is_clean_unless_it_says_which_bug_it_has(name, metadata, label):
    assert _dataset.label_of(Path(name), metadata) == label


def test_runs_without_a_label_are_measured_and_no_bug_is_missed(tmp_path):
    """As a project that injects no bugs runs its suite: twice, into the
    journal the plugin names."""
    for _ in range(2):
        fake_journal(tmp_path / "harness.db", metadata={"host": "h"})
    runs = _dataset.load([tmp_path / "harness.db"])
    page = stability.render(runs)
    assert "2 test results without injected bugs" in page and "none given" in page
    assert "missed" not in page and "bugs caught" not in page and "catch each bug" not in page
    assert "No clean runs" not in timing.render(runs)
    assert "2 clean runs" in coverage.render(runs, [], [])


def test_latency_pairs_records_by_selector_and_same_fields(tmp_path):
    fake_journal(tmp_path / "none-0.db")
    records = _dataset.load([tmp_path / "none-0.db"])[0].tests[TEST_ID].records
    latency = performance.Latency("Error to status", {"type": "http.response", "status": 503},
                                  {"type": "mqtt.publish", "topic": "devices/+/status",
                                   "body": {"state": "online"}})  # fmt: skip
    assert len(performance.measure(latency, records)) == 1
    latency.same = ["state"]  # the response has no state, so nothing pairs
    assert performance.measure(latency, records) == []
    assert performance.topic_matches("devices/#", "devices/gw/status")
    assert not performance.topic_matches("devices/+", "devices/gw/status")


def test_tls_summary_groups_identical_offers_and_notes_legacy_options():
    from tiny_test_harness.journal import Record

    offer = {"versions": ["TLS 1.3", "TLS 1.2"], "ciphers": ["TLS_AES_128_GCM_SHA256", "TLS_RSA_WITH_AES_128_CBC_SHA"],
             "groups": ["X25519MLKEM768"], "key_shares": [], "signature_algorithms": ["rsa_pkcs1_sha1"],
             "server_name": "localhost", "alpn": []}  # fmt: skip

    def record(seq, type, channel, attributes):
        return Record(seq=seq, kind="lifecycle", type=type, wall_time=0, mono_time=0, test_id=None,
                      channel=channel, connection_id=None, direction=None, attributes=attributes,
                      body=None, related_to=None)  # fmt: skip

    records = [
        record(1, "tls.client_hello", "link", offer),
        record(
            2, "tls.server_hello", "link", {"version": "TLS 1.3", "cipher": "TLS_AES_128_GCM_SHA256", "group": "x25519"}
        ),
        record(3, "tls.client_hello", "prov", offer),
        record(4, "tls.handshake", "prov", {"version": "TLSv1.3", "cipher": "TLS_AES_128_GCM_SHA256"}),
    ]
    [group] = sequence.tls_summary(records, {"link": "broker"})
    assert group["participants"] == ["broker", "prov"]
    assert [a["version"] for a in group["agreed"]] == ["TLS 1.3", "TLS 1.3"]
    texts = [n["text"] for n in group["notes"]]
    assert texts == [
        "offers TLS 1.2 as well as TLS 1.3",
        "offers 1 CBC cipher suite (TLS 1.2)",
        "offers 1 cipher suite without forward secrecy",
        "accepts 1 legacy signature algorithm: rsa_pkcs1_sha1",
        "offers post-quantum key exchange: X25519MLKEM768",
    ]
