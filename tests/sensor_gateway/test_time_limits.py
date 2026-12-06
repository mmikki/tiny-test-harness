"""Scenarios T32 to T35: every wait has a time limit (docs/reference-app.md,
section 5, "Time limits").

A peer that accepts a connection and then says nothing is the fault that a
missing time limit turns into a hang. Each test makes one peer go silent,
checks that the gateway gives up after the configured time, not before and
not much later, and that it then recovers.
"""

from __future__ import annotations

import time
from datetime import timedelta

from .conftest import TEST_CONFIG
from .helpers import (
    STATUS,
    TELEMETRY,
    bundle,
    provisioned,
    send_command,
    values,
    wait_for_deleted,
    wait_for_reply,
    wait_until_online,
    write_readings,
)  # fmt: skip
from .test_mqtt import wait_for_status

KEEPALIVE = TEST_CONFIG["keepalive"]
CONNECT_TIMEOUT = TEST_CONFIG["connect_timeout"]
HTTP_TIMEOUT = TEST_CONFIG["http_timeout"]
LATE = 0.5  # how much later than its limit the gateway may give up


def test_t32_a_silent_broker_is_detected_and_each_attempt_gives_up(gateway, cloud, link):
    gateway.start()
    wait_until_online(cloud)

    # The network stops carrying anything, without closing the connection,
    # as when a mobile link or a NAT entry dies.
    silence = link.hold()
    lost = gateway.wait_for_log("mqtt_disconnected", timeout=2 * KEEPALIVE + 2)
    assert lost["reason"] == "Keep alive timeout"
    # A PINGREQ after at most `keepalive` of silence, then `keepalive` for its PINGRESP.
    waited = lost.record.mono_time - silence.mono_time
    assert KEEPALIVE <= waited <= 2 * KEEPALIVE + LATE, waited

    # The hold applies to new connections too: TCP connects, and the TLS
    # handshake gets no answer.
    failed = gateway.wait_for_log("mqtt_connect_failed", timeout=CONNECT_TIMEOUT + 2)
    assert "handshake operation timed out" in failed["reason"], failed["reason"]
    waited = failed.record.mono_time - lost.record.mono_time - lost["delay"]
    assert CONNECT_TIMEOUT - 0.1 <= waited <= CONNECT_TIMEOUT + LATE, waited

    link.drop_connections()
    link.release()
    wait_until_online(cloud)


def test_t32_the_gateway_stops_promptly_while_the_broker_is_silent(gateway, cloud, link):
    gateway.start()
    wait_until_online(cloud)
    link.hold()

    # On SIGTERM, the gateway publishes its offline status and waits for the
    # acknowledgement, which cannot arrive. It must give up and exit.
    asked = time.monotonic()
    exit = gateway.stop(timeout=CONNECT_TIMEOUT + 3)
    assert exit.code == 0
    took = exit.record.mono_time - asked
    assert CONNECT_TIMEOUT - 0.1 <= took <= CONNECT_TIMEOUT + 1, took

    # Its DISCONNECT never arrived, so the broker publishes the will when the
    # connection breaks: the cloud still learns that the gateway is offline.
    link.drop_connections()
    wait_for_status(cloud, state="offline")


def test_t33_a_missing_connack_fails_the_attempt(gateway, mqtt_proxy, cloud):
    rule = mqtt_proxy.intercept("CONNACK")
    gateway.start()
    rule.wait().drop()
    connect = mqtt_proxy.packets("CONNECT")[0]
    failed = gateway.wait_for_log("mqtt_connect_failed", timeout=CONNECT_TIMEOUT + 2)
    assert failed["reason"] == "no CONNACK"
    waited = failed.record.mono_time - connect.record.mono_time
    assert CONNECT_TIMEOUT - 0.1 <= waited <= CONNECT_TIMEOUT + LATE, waited

    wait_until_online(cloud)
    assert len(mqtt_proxy.packets("CONNECT")) == 2


def test_t34_a_missing_puback_leads_to_a_new_connection_and_the_same_batch(gateway, mqtt_proxy, cloud, spool):
    gateway.start()
    wait_until_online(cloud)
    # Wait until the status is acknowledged, so that the next PUBACK is the batch's.
    status = mqtt_proxy.wait_for_packet("PUBLISH", sender="client", where={"topic": STATUS})
    mqtt_proxy.wait_for_packet("PUBACK", sender="server", where={"packet_id": status["packet_id"]})

    # The broker takes the batch, but its PUBACK is lost. The connection
    # stays alive: pings are answered, so only a time limit notices.
    rule = mqtt_proxy.intercept("PUBACK", sender="server")
    write_readings(spool, range(1, 4))
    sent = mqtt_proxy.wait_for_packet("PUBLISH", sender="client", where={"topic": TELEMETRY})
    first = cloud.wait_for_publish(TELEMETRY)  # the broker has it
    rule.wait().drop()
    lost = gateway.wait_for_log("mqtt_disconnected", timeout=CONNECT_TIMEOUT + 2)
    assert lost["reason"] == f"no PUBACK within {CONNECT_TIMEOUT:g} s"
    waited = lost.record.mono_time - sent.record.mono_time
    assert CONNECT_TIMEOUT - 0.1 <= waited <= CONNECT_TIMEOUT + LATE, waited
    disconnect = mqtt_proxy.wait_for_packet("DISCONNECT", sender="client")
    assert disconnect["reason_code"] == 0x04  # Disconnect with Will Message
    wait_for_status(cloud, state="offline")

    # On the new connection, the same batch goes first, with the same ID, so
    # the cloud can recognise the duplicate.
    again = cloud.wait_for_publish(TELEMETRY)
    assert values(first) == values(again) == [1, 2, 3]
    assert again.json()["batch_id"] == first.json()["batch_id"]
    wait_for_deleted(spool, range(1, 4))


def test_t35_enrollment_gives_up_on_a_silent_provisioning_service(gateway, provisioning, device_ca, link, cloud):
    gateway.remove_identity()
    gateway.start()

    unanswered = provisioning.wait_for_http_request()
    unanswered.leave_unanswered()  # the gateway's time limit is what's tested
    failed = gateway.wait_for_log("enrollment_failed", timeout=HTTP_TIMEOUT + 2)
    assert "timed out" in failed["reason"], failed["reason"]
    waited = failed.record.mono_time - unanswered.record.mono_time
    assert HTTP_TIMEOUT - 0.1 <= waited <= HTTP_TIMEOUT + LATE, waited

    retry = provisioning.wait_for_http_request()
    assert retry.body == unanswered.body, "the CSR changed between attempts"
    retry.respond(200, json_body=provisioned(device_ca.sign_csr(retry.body, valid_for=timedelta(hours=1)), link.port))
    wait_until_online(cloud)


def test_t35_a_download_gives_up_on_a_silent_update_server(gateway, cloud, state, update_server):
    gateway.start()
    wait_until_online(cloud)
    firmware = b"firmware 2.0\n" * 1000
    args = bundle(update_server, "/firmware/2.0.bin", firmware, "firmware")
    send_command(cloud, "c-1", "install_bundle", **args)
    assert wait_for_reply(cloud, "c-1")["status"] == "accepted"

    unanswered = update_server.wait_for_http_request()
    unanswered.leave_unanswered()  # the gateway's time limit is what's tested
    retrying = gateway.wait_for_log("download_retry", timeout=HTTP_TIMEOUT + 2)
    assert "timed out" in retrying["reason"], retrying["reason"]
    waited = retrying.record.mono_time - unanswered.record.mono_time
    assert HTTP_TIMEOUT - 0.1 <= waited <= HTTP_TIMEOUT + LATE, waited

    update_server.wait_for_http_request().respond(200, body=firmware)
    assert wait_for_reply(cloud, "c-1")["status"] == "done"
    assert (state.path / "firmware" / f"{args['sha256']}.bin").read_bytes() == firmware
