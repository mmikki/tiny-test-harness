"""A tour of the sensor gateway's normal operation, drawn as a sequence diagram.

One test walks through a gateway's life once, with no faults: enrollment,
connecting, telemetry, a command, a configuration update, certificate renewal
and a clean stop. Each part is marked with journal.section(), so the diagram
shows it as a heading. docs/sequence-diagrams.md explains how to run it and
draw the diagram.
"""

from __future__ import annotations

import json
from datetime import timedelta

from tiny_test_harness import expect_data_at_most, expect_sequence, step

from .helpers import (
    DEVICE_ID,
    STATUS,
    bundle,
    check_batches,
    collect_batches,
    expires,
    provisioned,
    send_command,
    wait_for_deleted,
    wait_for_reply,
    wait_until_online,
    write_readings,
)  # fmt: skip

# Renewal starts when a third of the certificate's lifetime is left, so a
# 12-second certificate is renewed about 8 seconds into the tour.
SHORT_LIVED = timedelta(seconds=12)


def test_tour_of_a_gateway_from_first_start_to_stop(
    journal, gateway, provisioning, update_server, device_ca, cloud, spool, state, link, mqtt_proxy
):
    journal.section("1. First start: the gateway enrolls with its factory certificate")
    gateway.remove_identity()
    gateway.start()
    enroll = provisioning.wait_for_http_request()
    assert (enroll.method, enroll.target) == ("POST", "/v1/enroll")
    issued = device_ca.sign_csr(enroll.body, valid_for=SHORT_LIVED)
    enroll.respond(200, json_body=provisioned(issued, link.port))
    gateway.wait_for_log("enrolled")

    journal.section("2. It connects to the broker with its new certificate and reports online")
    assert wait_until_online(cloud)["certificate_expires"] == expires(issued)
    connect = mqtt_proxy.wait_for_packet("CONNECT", sender="client")
    assert (connect["protocol_level"], connect["client_id"]) == (5, DEVICE_ID)
    # Installation time is expensive in the field: from power-on to online,
    # every step must follow the previous one quickly.
    expect_sequence(journal, [
        step("gateway starts", type="dut.started"),
        step("asks to enroll", type="http.request", target="/v1/enroll", within=2),
        step("stores its certificate", type="log.event", event="enrolled", within=1),
        step("connects to the broker", type="log.event", event="mqtt_connected", within=1),
        step("reports online", type="mqtt.publish", topic="devices/+/status",
             body={"state": "online"}, within=1),
    ], name="installation", total=3)  # fmt: skip

    journal.section("3. Telemetry: readings are sent in batches and deleted once acknowledged")
    write_readings(spool, range(1, 13))
    check_batches(collect_batches(cloud, range(1, 13)), range(1, 13))
    wait_for_deleted(spool, range(1, 13))

    journal.section("4. A command from the cloud: get_diagnostics")
    send_command(cloud, "c-1", "get_diagnostics")
    assert wait_for_reply(cloud, "c-1")["status"] == "done"

    journal.section("5. A configuration update: the gateway downloads and installs a bundle")
    content = json.dumps({"batch_interval": 0.2}).encode()
    send_command(cloud, "c-2", "install_bundle",
                 **bundle(update_server, "/bundles/c2.json", content, "config"))  # fmt: skip
    assert wait_for_reply(cloud, "c-2")["status"] == "accepted"
    update_server.wait_for_http_request().respond(200, body=content, headers={"Content-Type": "application/json"})
    assert wait_for_reply(cloud, "c-2")["status"] == "done"
    assert state.wait_for_change("config.json", "created").content == content

    journal.section("6. Before the certificate expires, the gateway renews it and reconnects")
    renew = provisioning.wait_for_http_request(timeout=12)
    assert (renew.method, renew.target) == ("POST", "/v1/renew")
    renewed = device_ca.sign_csr(renew.body, valid_for=timedelta(hours=1))
    renew.respond(200, json_body=provisioned(renewed))
    gateway.wait_for_log("renewed")
    assert wait_until_online(cloud)["certificate_expires"] == expires(renewed)

    journal.section("7. A clean stop: the gateway announces that it is offline")
    assert gateway.stop().code == 0
    assert cloud.wait_for_publish(STATUS).json() == {"state": "offline"}
    expect_data_at_most(journal, link, provisioning, update_server, total=45_000)
