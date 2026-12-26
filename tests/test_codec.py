"""Tests of payloads in formats other than JSON (CH-4), with a small binary
format, as the harness brings no codec of its own."""

from __future__ import annotations

import ast
import http.client
import zlib

import pytest

from tiny_test_harness import Codec, Directory, ExpectationFailed, HttpServer, expect_sequence, step
from tiny_test_harness.mqtt import MqttClient
from tiny_test_harness.mqtt_proxy import MqttProxy

# Python literals, compressed: binary, and with values that JSON hasn't, such as bytes.
PACKED = Codec(
    "Packed",
    lambda value: zlib.compress(repr(value).encode()),
    lambda data: ast.literal_eval(zlib.decompress(data).decode()),
    content_type="application/x-packed",
)
VALUE = {"seq": 1, "key": b"\x00\xff", 7: "a number as the key"}


def test_mqtt_messages_and_packets(journal, plain_mosquitto):
    with (
        MqttProxy(journal, "127.0.0.1", plain_mosquitto) as proxy,
        MqttClient(journal, "127.0.0.1", plain_mosquitto, name="cloud", subscribe=["dev/#"]) as cloud,
        MqttClient(journal, "127.0.0.1", proxy.port, name="device", subscribe=["none"]) as device,
    ):
        sent = device.publish("dev/packed", VALUE, codec=PACKED)
        assert PACKED.decode(sent.body) == VALUE
        assert "content_type" not in sent.attributes  # only when the test gives one
        assert cloud.wait_for_publish("dev/packed").decode(PACKED) == VALUE
        assert proxy.wait_for_packet("PUBLISH", sender="client").decode(PACKED) == VALUE
        device.publish("dev/packed", "text", codec=PACKED)  # text is a value like any other
        assert cloud.wait_for_publish("dev/packed").decode(PACKED) == "text"
        device.publish("dev/packed", b"\x01")
        with pytest.raises(ExpectationFailed, match="dev/packed: payload is not valid Packed: Error -5"):
            cloud.wait_for_publish("dev/packed").decode(PACKED)


def test_http_requests_and_answers(journal):
    with HttpServer(journal, name="api") as server:
        client = http.client.HTTPConnection("127.0.0.1", server.port, timeout=5)

        def answer(**response):
            client.request("POST", "/", body=PACKED.encode(VALUE))
            request = server.wait_for_http_request()
            assert request.decode(PACKED) == VALUE
            for wrong in ({}, {"json_body": {}}, {"body": b""}):
                with pytest.raises(ValueError, match="codec needs a body"):
                    request.respond(200, codec=PACKED, **wrong)
            request.respond(200, codec=PACKED, **response)
            received = client.getresponse()
            return PACKED.decode(received.read()), received.getheader("content-type")

        assert answer(body={}) == ({}, "application/x-packed")  # empty, but a value
        assert answer(body=VALUE, headers={"content-type": "x/y"}) == (VALUE, "x/y")
        client.request("POST", "/", body=b"no")
        request = server.wait_for_http_request()
        with pytest.raises(ExpectationFailed, match="request body is not valid Packed"):
            request.decode(PACKED)
        request.respond(400)
        client.close()


def test_files(journal, tmp_path):
    with Directory(journal, tmp_path, name="dir") as directory:
        directory.write("a", VALUE, codec=PACKED)
        assert directory.wait_for_change("a", "created").decode(PACKED) == VALUE
        directory.delete("a")
        with pytest.raises(ExpectationFailed, match="no content was recorded"):
            directory.wait_for_change("a", "deleted").decode(PACKED)


def test_a_codec_that_returns_text_is_a_mistake_in_the_test(journal, tmp_path):
    with Directory(journal, tmp_path, name="dir") as directory:
        with pytest.raises(TypeError, match=r"the repr codec's encode\(\) returned str, not bytes"):
            directory.write("a", 1, codec=Codec("repr", repr, ast.literal_eval))
        assert directory.names() == []


def test_a_sequence_reads_bodies_with_the_codec(journal):
    def message(body: bytes):
        return journal.append("message", "mqtt.publish", channel="cloud", attributes={"topic": "t"}, body=body)

    message(b"broken")
    message(PACKED.encode([1]))
    expected = message(PACKED.encode(VALUE))
    wanted = step("report", type="mqtt.publish", topic="t", codec=PACKED, body={"key": b"\x00\xff", 7: VALUE[7]})
    assert expect_sequence(journal, [wanted], timeout=0) == [expected]
    # The check is stored, though JSON has no bytes.
    stored = journal.records()[-1].attributes["sequence"]["selector"]
    assert stored["body"] == {"key": repr(b"\x00\xff"), "7": VALUE[7]}

    with pytest.raises(ExpectationFailed) as failed:
        expect_sequence(
            journal,
            [step("other", type="mqtt.publish", topic="t", codec=PACKED, body={"seq": 2, "tags": ("a", b"b")})],
            timeout=0,
        )
    text = str(failed.value)
    assert "body seq: expected 2, got 1" in text
    assert "got a body that is not valid Packed: Error -3" in text
    assert "got Packed that holds list, not a dictionary" in text


def test_a_step_with_a_codec_needs_a_body():
    with pytest.raises(ValueError, match="needs one to compare"):
        step("report", type="mqtt.publish", codec=PACKED)
