"""Stage 3 provisioning scenarios T13 to T16 (docs/reference-app.md, section 6)."""

from __future__ import annotations

import hashlib
import os
from datetime import timedelta

from cryptography.hazmat.primitives import serialization

from tiny_test_harness import Directory
from tiny_test_harness.pki import common_name, load_csr

from .conftest import TEST_CONFIG
from .helpers import DEVICE_ID, expires, provisioned, wait_until_online

HOUR = timedelta(hours=1)


def public_key(key) -> bytes:
    return key.public_bytes(serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo)


def test_t13_first_start_enrolls_with_a_new_key(journal, gateway, provisioning, device_ca, cloud, broker, link, keys):
    gateway.remove_identity()
    with Directory(journal, gateway.identity, name="identity") as identity:
        gateway.start()
        request = provisioning.wait_for_http_request()
        assert (request.method, request.target) == ("POST", "/v1/enroll")
        assert request.header("Content-Type") == "application/pkcs10"
        assert request.peer_certificate["common_name"] == f"factory-{DEVICE_ID}"
        csr = load_csr(request.body)
        assert common_name(csr.subject) == DEVICE_ID
        assert csr.public_key().curve.name == "secp256r1"
        issued = device_ca.sign_csr(request.body, valid_for=HOUR)
        request.respond(200, json_body=provisioned(issued, link.port))

        gateway.wait_for_log("enrolled", certificate_expires=expires(issued))
        key, cert, _ = identity.wait_for_changes(["device.key", "device.crt", "mqtt.json"], "created")
        assert cert.content == issued.chain_pem
        if keys.token is None:
            assert key.record.attributes["removed"] == ["private key"]  # REC-9
        else:  # the key is in the token: only its URI is on disk
            assert key.content.startswith(b"-----BEGIN PKCS#11 PROVIDER URI-----")

    mode = os.stat(gateway.identity / "device.key").st_mode & 0o777
    assert mode == 0o600, f"device.key has mode {mode:o}"
    stored = keys.public_key_sha256(gateway.identity / "device.key")
    assert stored == hashlib.sha256(public_key(csr.public_key())).hexdigest()

    # MQTT uses the new certificate: the broker takes its user name from it.
    assert wait_until_online(cloud)["certificate_expires"] == expires(issued)
    broker.wait_for_log(f"as {DEVICE_ID} ")


def test_t14_enrollment_is_retried_as_specified(gateway, provisioning, device_ca, link):
    gateway.remove_identity()
    gateway.start()

    # A rejection: retry only after backoff_max.
    first = provisioning.wait_for_http_request()
    rejected = first.respond(403)
    gateway.wait_for_log("enrollment_rejected", status=403)
    second = provisioning.wait_for_http_request()
    waited = second.record.mono_time - rejected.mono_time
    assert TEST_CONFIG["backoff_max"] <= waited < TEST_CONFIG["backoff_max"] + 0.25, waited

    # A server error and a dropped connection: retry with backoff.
    retry = second
    for fail in (lambda r: r.respond(503), lambda r: r.drop_connection()):
        failed = fail(retry)
        logged = gateway.wait_for_log("enrollment_failed")
        retry = provisioning.wait_for_http_request()
        waited = retry.record.mono_time - failed.mono_time
        assert logged["delay"] - 0.01 <= waited <= logged["delay"] + 0.25, (waited, logged)
        assert retry.body == first.body, "the CSR changed between attempts"
    retry.respond(200, json_body=provisioned(device_ca.sign_csr(retry.body, valid_for=HOUR),
                                             link.port))  # fmt: skip
    gateway.wait_for_log("enrolled")


def test_t15_certificate_is_renewed_before_it_expires(gateway, provisioning, device_ca, cloud):
    short = device_ca.issue(DEVICE_ID, valid_for=timedelta(seconds=6))
    gateway.use_identity(short)
    gateway.start()
    assert wait_until_online(cloud)["certificate_expires"] == expires(short)

    request = provisioning.wait_for_http_request(timeout=8)
    expiry = short.certificate.not_valid_after_utc.timestamp()
    assert request.record.wall_time < expiry, "renewal started only after expiry"
    assert (request.method, request.target) == ("POST", "/v1/renew")
    assert request.peer_certificate["serial"] == format(short.certificate.serial_number, "x")
    csr = load_csr(request.body)
    assert public_key(csr.public_key()) != public_key(short.certificate.public_key()), "the renewal reuses the old key"
    renewed = device_ca.sign_csr(request.body, valid_for=HOUR)
    request.respond(200, json_body=provisioned(renewed))

    gateway.wait_for_log("renewed", certificate_expires=expires(renewed))
    assert wait_until_online(cloud)["certificate_expires"] == expires(renewed)
    assert (gateway.identity / "device.crt").read_bytes() == renewed.chain_pem
    assert (gateway.identity / "previous" / "device.crt").read_bytes() == short.chain_pem


def test_t16_a_certificate_the_broker_rejects_is_rolled_back(
    gateway, provisioning, device_ca, untrusted_device_ca, cloud
):
    short = device_ca.issue(DEVICE_ID, valid_for=timedelta(seconds=6))
    stored_key = gateway.use_identity(short)
    gateway.start()
    wait_until_online(cloud)

    request = provisioning.wait_for_http_request(timeout=8)
    rejected = untrusted_device_ca.sign_csr(request.body, valid_for=HOUR)
    request.respond(200, json_body=provisioned(rejected))
    gateway.wait_for_log("renewed")
    gateway.wait_for_log("renewal_rolled_back", certificate_expires=expires(short))

    assert wait_until_online(cloud)["certificate_expires"] == expires(short)
    assert (gateway.identity / "device.crt").read_bytes() == short.chain_pem
    assert (gateway.identity / "device.key").read_bytes() == stored_key


def test_t20_a_failed_renewal_is_retried_while_connected(gateway, provisioning, device_ca, cloud):
    short = device_ca.issue(DEVICE_ID, valid_for=timedelta(seconds=6))
    gateway.use_identity(short)
    gateway.start()
    wait_until_online(cloud)

    provisioning.wait_for_http_request(timeout=8).respond(503)
    logged = gateway.wait_for_log("renewal_failed", reason="503 Service Unavailable", attempt=0)
    # From the failure to the next attempt's start: the delay alone, not the
    # new key and CSR, which a PKCS#11 token on a busy runner can take most
    # of a second to make (issue #43).
    started = gateway.wait_for_log("renewal_started", attempt=1)
    waited = started.record.mono_time - logged.record.mono_time
    assert logged["delay"] - 0.01 <= waited <= logged["delay"] + 0.25, (waited, logged)
    retry = provisioning.wait_for_http_request()
    # The gateway keeps its connection and its current certificate meanwhile.
    gateway.expect_no_log("mqtt_disconnected", duration=0.1)
    assert (gateway.identity / "device.crt").read_bytes() == short.chain_pem

    renewed = device_ca.sign_csr(retry.body, valid_for=HOUR)
    retry.respond(200, json_body=provisioned(renewed))
    gateway.wait_for_log("renewed", certificate_expires=expires(renewed))
    assert wait_until_online(cloud)["certificate_expires"] == expires(renewed)
