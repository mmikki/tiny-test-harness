"""Tests of the Mosquitto broker and the MQTT client channel."""

from __future__ import annotations

import gc
import socket
import ssl
import threading

import pytest

from tiny_test_harness import ExpectationFailed, HarnessError, Journal
from tiny_test_harness import mqtt as mqtt_module
from tiny_test_harness.mqtt import Mosquitto, MqttClient
from tiny_test_harness.mqtt_codec import Packet
from tiny_test_harness.mqtt_proxy import MqttProxy
from tiny_test_harness.pki import CertificateAuthority
from tiny_test_harness.tcp_proxy import reserve


def client_context(ca, name: str) -> ssl.SSLContext:
    context = ssl.create_default_context()
    ca.configure_trust(context)
    ca.issue_cert(name, common_name=name).configure_cert(context)
    return context


def broker_files(ca, directory):
    directory.mkdir(parents=True, exist_ok=True)
    cert = ca.issue_cert("localhost")
    cert.cert_chain_pems[0].write_to_path(directory / "cert.pem")
    cert.private_key_pem.write_to_path(directory / "key.pem")
    ca.cert_pem.write_to_path(directory / "ca.pem")
    return {"certfile": directory / "cert.pem", "keyfile": directory / "key.pem", "cafile": directory / "ca.pem"}


@pytest.fixture
def broker(journal, ca, tmp_path):
    with Mosquitto(journal, tmp_path / "broker", **broker_files(ca, tmp_path / "broker")) as broker:
        broker.start()
        yield broker


def test_messages_flow_between_clients_and_are_recorded(broker, ca):
    with MqttClient(broker.journal, "localhost", broker.port, name="cloud", subscribe=["devices/#"],
                    ssl_context=client_context(ca, "cloud")) as cloud, \
         MqttClient(broker.journal, "localhost", broker.port, name="device", subscribe=["none"],
                    ssl_context=client_context(ca, "device")) as device:  # fmt: skip
        device.publish("devices/1/json", {"temperature": 21})
        device.publish("devices/1/text", "hello", qos=0)
        device.publish("devices/1/bytes", b"\xff", retain=True)
        message = cloud.wait_for_publish("devices/+/json")
        assert (message.topic, message.qos, message.retain, message.json()) == (
            "devices/1/json", 1, False, {"temperature": 21})  # fmt: skip
        assert cloud.wait_for_publish("devices/1/text").payload == b"hello"
        binary = cloud.wait_for_publish("devices/1/bytes")
        assert binary.retain
        with pytest.raises(ExpectationFailed, match="payload is not valid JSON"):
            binary.json()
        cloud.expect_no_publish("devices/#", duration=0.2)
        assert broker.wait_for_log("as harness-cloud")
        assert broker.log_lines("u'device'")


@pytest.mark.parametrize(
    ("host", "reached"),
    [("127.0.0.1", {"127.0.0.1"}), ("127.0.0.2", {"127.0.0.2"}), ("0.0.0.0", {"127.0.0.1", "127.0.0.2"})],
)
def test_the_broker_listens_where_it_is_told(journal, ca, tmp_path, host, reached):
    def answers(address: str) -> bool:
        try:
            socket.create_connection((address, broker.port), 1).close()
        except ConnectionRefusedError:
            return False
        return True

    empty = CertificateAuthority("Test CA").revocation_list()
    with Mosquitto(journal, tmp_path / "b", **broker_files(ca, tmp_path / "b"), host=host,
                   revocation_lists=[empty]) as broker:  # fmt: skip
        broker.start()
        assert {a for a in ("127.0.0.1", "127.0.0.2") if answers(a)} == reached
        broker.reload(revocation_lists=[empty])  # which connects to it, to see that it has read them
        broker.restart()
        assert {a for a in ("127.0.0.1", "127.0.0.2") if answers(a)} == reached


def test_each_topic_filter_is_followed_separately(broker, ca):
    with MqttClient(broker.journal, "localhost", broker.port, name="cloud", subscribe=["dev/#"],
                    ssl_context=client_context(ca, "cloud")) as cloud, \
         MqttClient(broker.journal, "localhost", broker.port, name="device", subscribe=["none"],
                    ssl_context=client_context(ca, "device")) as device:  # fmt: skip
        device.publish("dev/status", "online")
        device.publish("dev/telemetry", "1")
        device.publish("dev/status", "busy")
        device.publish("dev/telemetry", "2")
        # Waiting for telemetry first doesn't skip the statuses that came
        # before it: each topic filter has its own position.
        assert cloud.wait_for_publish("dev/telemetry").payload == b"1"
        assert cloud.wait_for_publish("dev/status").payload == b"online"
        assert cloud.wait_for_publish("dev/telemetry").payload == b"2"
        assert cloud.wait_for_publish("dev/status").payload == b"busy"
        # A filter that hasn't been waited on starts from the beginning.
        assert cloud.wait_for_publish("dev/#").payload == b"online"
        # Absence counts only what arrived after the latest message returned.
        cloud.expect_no_publish("dev/#", duration=0.2)
        device.publish("dev/status", "offline")
        with pytest.raises(ExpectationFailed, match="expected no message on dev/status"):
            cloud.expect_no_publish("dev/status", duration=2)


def test_clients_reconnect_and_subscribe_again_after_a_broker_restart(broker, ca):
    with MqttClient(broker.journal, "localhost", broker.port, name="cloud", subscribe=["t/#"],
                    ssl_context=client_context(ca, "cloud")) as cloud, \
         MqttClient(broker.journal, "localhost", broker.port, name="device", subscribe=["none"],
                    ssl_context=client_context(ca, "device")) as device:  # fmt: skip
        mark = broker.journal.last_seq
        broker.restart()
        # Both reconnect in the background, and subscribe again on connecting.
        for name in ("cloud", "device"):
            assert broker.journal.wait(
                lambda r, name=name: r.type == "mqtt.subscribed" and r.channel == name,
                after=mark, timeout=5,
            ), f"{name} did not subscribe again"  # fmt: skip
        device.publish("t/after", "x")
        assert cloud.wait_for_publish("t/after").payload == b"x"
    types = [r.type for r in broker.journal.records(mark) if r.channel == "cloud"]
    assert "mqtt.disconnected" in types and "mqtt.connected" in types


def test_an_acl_grants_each_client_only_its_own_topics(journal, ca, tmp_path):
    acl = ["pattern readwrite devices/%u/#", "user cloud", "topic read devices/#"]
    with Mosquitto(journal, tmp_path / "b", **broker_files(ca, tmp_path / "b"), acl=acl) as broker:
        broker.start()
        assert broker.acl_file.read_text() == "\n".join(acl) + "\n"
        assert f"acl_file {broker.acl_file}" in broker.config_file.read_text()
        with MqttClient(journal, "localhost", broker.port, name="cloud", subscribe=["devices/#"],
                        ssl_context=client_context(ca, "cloud")) as cloud, \
             MqttClient(journal, "localhost", broker.port, name="device", subscribe=["none"],
                        ssl_context=client_context(ca, "dev1")) as device:  # fmt: skip
            device.publish("devices/dev2/status", "not mine", qos=0)
            device.publish("devices/dev1/status", "mine", qos=0)
            assert cloud.wait_for_publish("devices/#").topic == "devices/dev1/status"
            cloud.expect_no_publish("devices/#", duration=0.3)  # dev2's was denied


def test_a_reload_changes_the_rules_for_clients_already_connected(journal, ca, tmp_path):
    cloud_reads = ["user cloud", "topic read devices/#"]
    granted = ["pattern readwrite devices/%u/#", *cloud_reads]
    with Mosquitto(journal, tmp_path / "b", **broker_files(ca, tmp_path / "b"), acl=granted) as broker:
        broker.start()
        with MqttClient(journal, "localhost", broker.port, name="cloud", subscribe=["devices/#"],
                        ssl_context=client_context(ca, "cloud")) as cloud, \
             MqttClient(journal, "localhost", broker.port, name="device", subscribe=["none"],
                        ssl_context=client_context(ca, "dev1")) as device:  # fmt: skip
            mark = journal.last_seq
            device.publish("devices/dev1/status", "allowed", qos=0)
            assert cloud.wait_for_publish("devices/#").payload == b"allowed"

            reloaded = broker.reload(cloud_reads)
            assert broker.acl_file.read_text() == "".join(f"{line}\n" for line in cloud_reads)
            device.publish("devices/dev1/status", "denied", qos=0)
            cloud.expect_no_publish("devices/#", duration=0.3)

            broker.reload(granted)
            device.publish("devices/dev1/status", "allowed again", qos=0)
            assert cloud.wait_for_publish("devices/#").payload == b"allowed again"

            assert not [r for r in journal.records(mark) if r.type == "mqtt.disconnected"]
            requested = next(r for r in journal.records(mark) if r.seq == reloaded.related_to)
            assert requested.type == "broker.reload_requested"
            assert requested.attributes["acl"] == cloud_reads


def test_a_reload_without_rules_reads_the_configuration_again(broker):
    reloaded = broker.reload()
    assert reloaded.type == "broker.reloaded"
    assert broker.log_lines("Reloading config")
    assert broker.running


def test_a_reload_needs_a_running_broker_with_rules_to_change(broker):
    with pytest.raises(RuntimeError, match="no access rules to change"):
        broker.reload(["topic read #"])
    broker.stop()
    with pytest.raises(RuntimeError, match="is not running"):
        broker.reload()


def test_a_reload_not_seen_in_time_is_an_error(broker, monkeypatch):
    monkeypatch.setattr(mqtt_module, "_reloaded", lambda name: lambda r: False)
    with pytest.raises(HarnessError, match="did not reload in 0.2 s"):
        broker.reload(timeout=0.2)


def test_without_an_acl_every_client_may_use_every_topic(broker):
    assert broker.acl_file is None
    assert "acl_file" not in broker.config_file.read_text()


def test_the_broker_refuses_a_second_start_and_a_stop_when_stopped(broker):
    with pytest.raises(RuntimeError, match="already running"):
        broker.start()
    broker.stop()
    with pytest.raises(RuntimeError, match="is not running"):
        broker.stop()
    broker.close()  # nothing to stop


def test_a_broker_that_cannot_start_reports_its_log(journal, ca, tmp_path):
    files = broker_files(ca, tmp_path / "b")
    files["cafile"] = tmp_path / "missing.pem"
    with Mosquitto(journal, tmp_path / "b", **files) as broker:
        with pytest.raises(HarnessError, match="did not start"):
            broker.start(timeout=3)


def test_a_broker_that_is_missing_or_confined_says_what_to_do(journal, ca, tmp_path):
    files = broker_files(ca, tmp_path / "b")
    with Mosquitto(journal, tmp_path / "b", **files, executable="no-such-mosquitto") as broker:
        with pytest.raises(HarnessError, match="'no-such-mosquitto' not found. Install Mosquitto"):
            broker.start()

    # What Mosquitto prints when AppArmor keeps it from reading its
    # configuration: the message alone doesn't name the cause.
    confined = tmp_path / "confined-mosquitto"
    confined.write_text('#!/bin/sh\necho "1796: Error: Unable to open config file $2."\nexit 1\n')
    confined.chmod(0o755)
    with Mosquitto(journal, tmp_path / "b", **files, executable=str(confined)) as broker:
        with pytest.raises(HarnessError, match="(?s)Unable to open config file.*AppArmor confines"):
            broker.start(timeout=3)


def test_a_failing_broker_log_reader_fails_the_run(tmp_path, ca, monkeypatch):
    own = Journal(tmp_path / "own.db")
    original = own.append

    def append(kind, type, **fields):
        if type == "log.text":
            raise OSError("disk full")
        return original(kind, type, **fields)

    monkeypatch.setattr(own, "append", append)
    broker = Mosquitto(own, tmp_path / "b", **broker_files(ca, tmp_path / "b"))
    with pytest.raises(HarnessError):
        broker.start()
    broker._terminate()
    own.close()


def test_a_brokers_port_is_kept_for_it(journal, ca, tmp_path):
    """Nobody else gets the port before the broker starts, or while it is
    stopped, such as another suite's server on the same machine (#48)."""

    def taken_by_another(port: int) -> bool:
        with socket.socket() as other:
            try:
                other.bind(("127.0.0.1", port))
            except OSError:
                return False
        return True

    with Mosquitto(journal, tmp_path / "broker", **broker_files(ca, tmp_path / "broker")) as broker:
        assert not taken_by_another(broker.port)
        broker.start()
        broker.stop()
        assert not taken_by_another(broker.port)
        with pytest.raises(ConnectionRefusedError):  # kept, but nothing listens there
            socket.create_connection(("127.0.0.1", broker.port), timeout=5)
        broker.start()
    assert taken_by_another(broker.port)
    broker.close()  # a second close does nothing

    # A broker that is never closed gives its port back with the object.
    forgotten = Mosquitto(journal, tmp_path / "forgotten", **broker_files(ca, tmp_path / "forgotten"))
    port = forgotten.port
    del forgotten
    gc.collect()
    assert taken_by_another(port)


def test_client_failures_are_harness_errors(journal, broker, ca, monkeypatch):
    with reserve() as closed, pytest.raises(HarnessError, match="could not connect"):
        MqttClient(journal, "127.0.0.1", closed.getsockname()[1], name="nobody")

    # A server that accepts, but never answers CONNECT.
    silent = socket.create_server(("127.0.0.1", 0))
    accepted = []
    threading.Thread(target=lambda: accepted.append(silent.accept()), daemon=True).start()
    with pytest.raises(HarnessError, match="did not subscribe within 0.3 s"):
        MqttClient(journal, "127.0.0.1", silent.getsockname()[1], name="waiting", timeout=0.3)
    silent.close()

    # Publishing while the broker is down.
    monkeypatch.setattr(mqtt_module, "SEND_TIMEOUT", 0.3)
    with MqttClient(journal, "localhost", broker.port, name="lonely", subscribe=["x"],
                    ssl_context=client_context(ca, "lonely")) as client:  # fmt: skip
        broker.stop()
        with pytest.raises(HarnessError, match="lonely could not publish"):
            client.publish("x", "lost")


def test_a_refused_client_and_an_unacknowledged_message_are_harness_errors(journal, plain_mosquitto, monkeypatch):
    # The test plays the broker through an MQTT proxy.
    with MqttProxy(journal, "127.0.0.1", plain_mosquitto, name="mqtt") as proxy:
        rule = proxy.intercept("CONNECT")
        refusal = Packet("CONNACK", {"session_present": False, "reason_code": 0x87})
        threading.Thread(target=lambda: rule.wait().answer(refusal), daemon=True).start()
        with pytest.raises(HarnessError, match="refused the connection: Not authorized"):
            MqttClient(journal, "127.0.0.1", proxy.port, name="refused")

        monkeypatch.setattr(mqtt_module, "SEND_TIMEOUT", 0.3)
        with MqttClient(journal, "127.0.0.1", proxy.port, name="cloud", subscribe=["x"]) as client:
            proxy.intercept("PUBACK", sender="server")  # held, never answered
            with pytest.raises(HarnessError, match="the broker did not take the message to x"):
                client.publish("x", "unacknowledged")
        failed = next(r for r in journal.records() if r.type == "mqtt.publish_failed")
        assert journal.records()[failed.related_to - 1].body == b"unacknowledged"


def test_a_failing_client_callback_fails_the_run(tmp_path):
    own = Journal(tmp_path / "own.db")
    client = MqttClient.__new__(MqttClient)
    client.journal = own
    client._guard(lambda *args: 1 / 0)("any", "arguments")
    with pytest.raises(HarnessError, match="ZeroDivisionError"):
        own.check()
    own.close()


def test_mqtt5_properties_are_sent_and_recorded_both_ways(broker, ca):
    with MqttClient(broker.journal, "localhost", broker.port, name="cloud", subscribe=["devices/#"],
                    ssl_context=client_context(ca, "cloud")) as cloud, \
         MqttClient(broker.journal, "localhost", broker.port, name="device", subscribe=["none"],
                    ssl_context=client_context(ca, "device")) as device:  # fmt: skip
        sent = device.publish(
            "devices/1/props",
            {"t": 1},
            content_type="application/json",
            payload_format=1,
            message_expiry=60,
            user_properties=[("k", "v"), ("k", "w")],
        )
        device.publish("devices/1/plain", "x")
        assert sent.attributes["content_type"] == "application/json"
        assert sent.attributes["user_properties"] == [["k", "v"], ["k", "w"]]
        message = cloud.wait_for_publish("devices/1/props")
        assert (message.content_type, message.payload_format) == ("application/json", 1)
        assert 0 < message.message_expiry <= 60  # the broker counts down the time it held the message
        assert message.user_properties == [("k", "v"), ("k", "w")]
        plain = cloud.wait_for_publish("devices/1/plain")
        assert (plain.content_type, plain.payload_format, plain.message_expiry, plain.user_properties) == (
            None, None, None, [])  # fmt: skip
        assert "content_type" not in plain.record.attributes
