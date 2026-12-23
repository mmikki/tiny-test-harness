"""Connection scenarios T6, T7 and T21 (docs/reference-app.md, section 6)."""

from __future__ import annotations

import itertools
import ssl
from datetime import timedelta

import pytest

from tiny_test_harness import HttpServer
from tiny_test_harness.tls_hello import ClientHello

from .helpers import DEVICE_ID, name, provisioned, write_readings


@pytest.mark.parametrize(
    ("broker_cert", "reason"),
    [
        pytest.param("untrusted", "unable to get local issuer certificate", id="untrusted"),
        pytest.param("wrong-host", "Hostname mismatch", id="wrong-host"),
        pytest.param("expired", "certificate has expired", id="expired"),
        pytest.param("not-yet-valid", "certificate is not yet valid", id="not-yet-valid"),
    ],
    indirect=["broker_cert"],
)
def test_t6_gateway_refuses_a_bad_broker_certificate(broker_cert, reason, gateway, cloud, spool):
    gateway.start()
    write_readings(spool, range(1, 4))

    failure = gateway.wait_for_log("mqtt_connect_failed")
    assert failure["reason"].startswith(f"certificate verification failed: {reason}"), failure["reason"]
    cloud.expect_no_publish(f"devices/{DEVICE_ID}/#", duration=2.0)
    assert spool.names() == [name(i) for i in range(1, 4)]


def test_t7_retry_delays_grow_stay_within_limits_and_vary(gateway, link):
    base, maximum = 0.05, 0.8
    link.refuse_connections()
    gateway.start(backoff_base=base, backoff_max=maximum)
    failures = [gateway.wait_for_log("mqtt_connect_failed") for _ in range(10)]
    # Each failure is followed by a delay and another attempt: 11 attempts in
    # all. Waits return attempts in order, so the last one waited for is the
    # attempt after the last failure.
    attempts = [link.wait_for_attempt() for _ in range(11)]

    assert [f["attempt"] for f in failures] == list(range(10))
    caps = [min(maximum, base * 2 ** f["attempt"]) for f in failures]
    delays = [f["delay"] for f in failures]
    for attempt, (delay, cap) in enumerate(zip(delays, caps, strict=True)):
        assert 0 <= delay <= cap + 0.001, f"attempt {attempt}: delay {delay} is over {cap}"

    # The proxy measures the actual delays, so the logs cannot hide them.
    gaps = [b.mono_time - a.mono_time for a, b in itertools.pairwise(attempts)]
    for attempt, (gap, delay) in enumerate(zip(gaps, delays, strict=True)):
        assert delay - 0.01 <= gap <= delay + 0.25, (
            f"attempt {attempt}: logged a delay of {delay} s, but waited {gap:.3f} s"
        )

    ratios = [delay / cap for delay, cap in zip(delays, caps, strict=True)]
    assert min(ratios) < 0.9 and len({round(r, 2) for r in ratios}) > 1, f"delays do not vary: {delays}"
    assert any(d > base * 2 for d in delays[3:]), f"delays do not grow: {delays}"

    # After a successful connection, delays start again from the base.
    link.accept_connections()
    gateway.wait_for_log("mqtt_connected")
    link.refuse_connections()
    link.drop_connections()
    gateway.wait_for_log("mqtt_disconnected")
    assert gateway.wait_for_log("mqtt_connect_failed")["attempt"] == 0


# The gateway's TLS policy (docs/reference-app.md, "TLS policy").
POLICY = {
    "versions": ["TLS 1.3"],
    "ciphers": ["TLS_AES_256_GCM_SHA384"],
    "groups": ["X25519MLKEM768"],
    "signature_algorithms": [
        "ecdsa_secp256r1_sha256", "ecdsa_secp384r1_sha384", "ed25519",
        "rsa_pss_rsae_sha256", "rsa_pss_rsae_sha384",
    ],
}  # fmt: skip


def policy_differences(hello: ClientHello) -> dict[str, list[str]]:
    """What a ClientHello offers beyond, or instead of, the policy."""
    offered = {key: getattr(hello, key) for key in POLICY}
    return {key: value for key, value in offered.items() if value != POLICY[key]}


def test_t21_gateway_offers_exactly_its_tls_policy(gateway, provisioning, device_ca, link):
    gateway.remove_identity()
    gateway.start()
    enroll_hello = provisioning.wait_for_client_hello()
    enroll = provisioning.wait_for_http_request()
    issued = device_ca.sign_csr(enroll.body, valid_for=timedelta(hours=1))
    enroll.respond(200, json_body=provisioned(issued, link.port))
    mqtt_hello = link.wait_for_client_hello()

    for service, hello in (("provisioning", enroll_hello), ("broker", mqtt_hello)):
        assert policy_differences(hello) == {}, service
        assert hello.server_name == "localhost", service
    connection = provisioning.wait_for_connection()
    assert (connection.tls_version, connection.cipher) == ("TLSv1.3", "TLS_AES_256_GCM_SHA384")
    agreed = link.wait_for_server_hello().attributes
    assert (agreed["version"], agreed["cipher"], agreed["group"]) == (
        "TLS 1.3", "TLS_AES_256_GCM_SHA384", "X25519MLKEM768",
    )  # fmt: skip


def test_t21_gateway_refuses_a_server_without_tls_1_3(journal, gateway, ca):
    context = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
    ca.issue_cert("localhost").configure_cert(context)
    context.maximum_version = ssl.TLSVersion.TLSv1_2
    with HttpServer(journal, name="old-provisioning", ssl_context=context) as old:
        gateway.remove_identity()
        gateway.start(provisioning_url=f"https://localhost:{old.port}")
        assert "UNSUPPORTED_PROTOCOL" in old.wait_for_handshake_failure().attributes["error"]
        failure = gateway.wait_for_log("enrollment_failed")
        assert "VERSION" in failure["reason"].upper(), failure["reason"]
