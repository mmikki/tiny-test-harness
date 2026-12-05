"""Smoke tests for the report prototypes, on a small hand-made journal."""

from __future__ import annotations

import json

from tiny_test_harness.journal import Journal
from tiny_test_harness.reports import _dataset, coverage, performance, sequence, stability, timing

TEST_ID = "tests/test_fake.py::test_t99_renewal"


def fake_journal(path, label=None):
    journal = Journal(path)
    if label:
        journal.set_metadata(label=label)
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
    journal.finish_test("passed")
    journal.close()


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
    assert "{{" not in sequence.render(model)
    assert "->>" in sequence.mermaid(model)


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
    assert all(page.startswith("<title>") for page in pages)
    assert "renewed" in pages[3]


def test_label_comes_from_run_metadata(tmp_path):
    fake_journal(tmp_path / "anything.db", label="late-renewal")
    assert [r.label for r in _dataset.load([tmp_path / "anything.db"])] == ["late-renewal"]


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
