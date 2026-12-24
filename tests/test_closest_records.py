"""A failure shows the records that came closest to what was expected (EXP-6)."""

from __future__ import annotations

import pytest

from tiny_test_harness import Directory, ExpectationFailed, Journal, expect_sequence, step
from tiny_test_harness.logs import LogChannel
from tiny_test_harness.mqtt import _compare_topic
from tiny_test_harness.mqtt_proxy import MqttProxy


def closest(error, heading="Closest records:"):
    """The part of the failure that shows the closest records, without its times."""
    text = str(error.value)
    if heading not in text:
        return []
    lines = text.split(heading + "\n")[1].split("\nLatest records:")[0].split("\nClosest to")[0].splitlines()
    return [line.split(", ")[0].strip() if line.startswith("  #") else line.strip() for line in lines]


@pytest.fixture
def journal(tmp_path):
    journal = Journal(tmp_path / "closest.db")
    yield journal
    journal.close()


@pytest.fixture
def app(journal):
    return LogChannel(journal, "app")


def log(journal, event, channel="app", **fields):
    return journal.append("message", "log.event", channel=channel, direction="inbound",
                          attributes={"event": event, **fields})  # fmt: skip


def line(journal, text, channel="app"):
    return journal.append("message", "log.text", channel=channel, direction="inbound", attributes={"line": text})


def test_the_field_that_differs_is_named_with_both_values(journal, app):
    record = log(journal, "upload_finished", status=503)
    log(journal, "unrelated", status=200)
    with pytest.raises(ExpectationFailed) as error:
        app.wait_for_log("upload_finished", status=200, timeout=0.01)
    assert closest(error) == [f"#{record.seq} log.event", "status: expected 200, got 503"]
    assert "s before the wait began" in str(error.value)


def test_the_fewest_differences_come_first_and_repeats_are_shown_once(journal, app):
    log(journal, "sent", status=1, id="b")
    log(journal, "sent", status=1, id="a")
    last = log(journal, "sent", status=1, id="a")
    far = log(journal, "sent", status=2)
    with pytest.raises(ExpectationFailed) as error:
        app.wait_for_log("sent", status=0, id="a", timeout=0.01)
    shown = closest(error)
    assert shown[:2] == [f"#{last.seq} log.event", "status: expected 0, got 1"]
    assert shown[2:5] == [f"#{far.seq} log.event", "status: expected 0, got 2", "id: expected 'a', got no such field"]
    assert len([s for s in shown if s.startswith("#")]) == 3


def test_a_misspelt_event_is_close_and_other_events_are_not(journal, app):
    record = log(journal, "upload_finished")
    log(journal, "started")
    log(journal, "upload_finshed", channel="another")
    with pytest.raises(ExpectationFailed) as error:
        app.wait_for_log("upload_finshed", timeout=0.01)
    assert closest(error) == [f"#{record.seq} log.event", "event: expected 'upload_finshed', got 'upload_finished'"]
    with pytest.raises(ExpectationFailed) as error:
        app.wait_for_log("rebooted", timeout=0.01)
    assert "Closest" not in str(error.value) and "Latest records" in str(error.value)


def test_a_wait_for_any_event_compares_only_those_with_the_field(journal, app):
    record = log(journal, "measured", value=4)
    log(journal, "started")
    line(journal, "value=5")
    with pytest.raises(ExpectationFailed) as error:
        app.wait_for_log(value=5, timeout=0.01)
    assert closest(error) == [f"#{record.seq} log.event", "value: expected 5, got 4"]


def test_a_match_that_an_earlier_wait_went_past_is_pointed_out(journal, app):
    first = log(journal, "connected")
    log(journal, "sent")
    app.wait_for_log("sent")
    with pytest.raises(ExpectationFailed) as error:
        app.wait_for_log("connected", timeout=0.01)
    assert closest(error) == [f"#{first.seq} log.event", "it matches, but an earlier wait returned it or went past it"]


def test_a_line_in_other_letters_is_close(journal, app):
    record = line(journal, "ERROR: disk full")
    line(journal, "all well")
    log(journal, "error")
    with pytest.raises(ExpectationFailed) as error:
        app.wait_for_line("error: disk", timeout=0.01)
    assert closest(error) == [f"#{record.seq} log.text", "line: expected 'error: disk', got 'ERROR: disk full'"]
    app.wait_for_line("ERROR")
    with pytest.raises(ExpectationFailed, match="it matches, but an earlier wait"):
        app.wait_for_line("ERROR", timeout=0.01)


def test_long_values_are_cut_and_secrets_stay_out(journal, app):
    journal.add_secret("hunter2-hunter2", "password")
    log(journal, "login", password="wrong", note="n" * 200)
    with pytest.raises(ExpectationFailed) as error:
        app.wait_for_log("login", note="m" * 200, password="hunter2-hunter2", timeout=0.01)
    shown = "\n".join(closest(error))
    assert "hunter2" not in shown and "password: expected '[removed: password]', got 'wrong'" in shown
    assert "..." in shown and "n" * 100 not in shown


def test_file_changes(journal, tmp_path):
    folder = tmp_path / "spool"
    folder.mkdir()
    with Directory(journal, folder, name="spool") as spool:
        (folder / "001.json").write_text("{}")
        spool.wait_for_change("001.json", "created")
        (folder / "001.json").unlink()
        (folder / "notes.txt").write_text("x")
        spool.wait_for_change("notes.txt", "created")
        with pytest.raises(ExpectationFailed) as error:
            spool.wait_for_change("001.json", "modified", timeout=0.05)
        assert "Closest" not in str(error.value)  # all were before this wait's starting point
        (folder / "002.json").write_text("{}")
        with pytest.raises(ExpectationFailed) as error:
            spool.wait_for_changes(["002.json", "003.json", "other.bin"], "created", timeout=0.5)
        assert "name: expected '003.json', got '002.json'" in closest(error, "Closest to file 003.json created:")
        assert "Closest to file other.bin" not in str(error.value)


def packet(journal, type, sender, **fields):
    return journal.append("message", "mqtt.packet", channel="mqtt",
                          attributes={"packet": type, "sender": sender, "fields": fields})  # fmt: skip


@pytest.fixture
def proxy(journal):
    with MqttProxy(journal, "127.0.0.1", 1, name="mqtt") as proxy:
        yield proxy


def test_mqtt_packets(journal, proxy):
    other = packet(journal, "PUBLISH", "server", topic="a", qos=1)
    mine = packet(journal, "PUBLISH", "client", topic="a", qos=0)
    packet(journal, "PUBACK", "client", topic="a", qos=1)
    with pytest.raises(ExpectationFailed) as error:
        proxy.wait_for_packet("PUBLISH", sender="client", where={"topic": "a", "qos": 1}, timeout=0.01)
    assert closest(error) == [
        f"#{mine.seq} mqtt.packet", "qos: expected 1, got 0",
        f"#{other.seq} mqtt.packet", "sender: expected 'client', got 'server'",
    ]  # fmt: skip


def test_mqtt_packets_to_intercept(journal, proxy):
    early = packet(journal, "CONNACK", "server", reason_code=0)
    rule = proxy.intercept("CONNACK", where={"reason_code": 0})
    refused = packet(journal, "CONNACK", "server", reason_code=135)
    with pytest.raises(ExpectationFailed, match="no CONNACK to intercept") as error:
        rule.wait(timeout=0.01)
    assert closest(error) == [
        f"#{refused.seq} mqtt.packet", "reason_code: expected 0, got 135",
        f"#{early.seq} mqtt.packet", "it matches, but passed before intercept() was called",
    ]  # fmt: skip
    # What a function looks for isn't known, so nothing is called close to it.
    with pytest.raises(ExpectationFailed) as error:
        proxy.intercept("CONNACK", where=lambda packet: False).wait(timeout=0.01)
    assert "Closest" not in str(error.value)


@pytest.mark.parametrize(
    ("wanted", "close"),
    [
        ("devices/1/status", True),
        ("devices/+/state", True),
        ("devices/2/state", False),  # two levels differ
        ("devices/1", False),
    ],
)
def test_an_mqtt_topic_is_close_if_one_level_differs(journal, wanted, close):
    record = journal.append("message", "mqtt.publish", channel="cloud", direction="inbound",
                            attributes={"topic": "devices/1/stats"})  # fmt: skip
    sent = journal.append("message", "mqtt.publish", channel="cloud", direction="outbound",
                          attributes={"topic": "devices/1/stats"})  # fmt: skip
    assert _compare_topic(wanted)(record) == ({"topic": (wanted, "devices/1/stats")} if close else None)
    assert _compare_topic("devices/#")(record) == {}
    assert _compare_topic(wanted)(sent) is None


def test_a_sequence_shows_the_closest_to_the_step_that_is_missing(journal):
    def published(topic, body):
        return journal.append("message", "mqtt.publish", channel="cloud", direction="inbound",
                              attributes={"topic": topic}, body=body)  # fmt: skip

    log(journal, "started")
    record = published("devices/1/status", b'{"state": "offline"}')
    published("devices/1/telemetry", b"{}")
    with pytest.raises(ExpectationFailed) as error:
        expect_sequence(journal, [
            step("started", event="started"),
            step("online", type="mqtt.publish", topic="devices/+/status", body={"state": "online"}),
        ], timeout=0.01)  # fmt: skip
    assert closest(error) == [f"#{record.seq} mqtt.publish", "body state: expected 'online', got 'offline'"]

    with pytest.raises(ExpectationFailed) as error:
        expect_sequence(journal, [step("offline", type="mqtt.publish"), step("started", event="started")], timeout=0.01)
    assert closest(error)[-1] == "it matches, but came before step 1 (offline)"

    with pytest.raises(ExpectationFailed) as error:
        expect_sequence(journal, [step("stopped", event="stopped")], timeout=0.01)
    assert "Closest" not in str(error.value)  # another event, and records that have none
