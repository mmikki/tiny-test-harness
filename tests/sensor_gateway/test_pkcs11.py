"""PKCS#11 scenarios T30 and T31 (docs/reference-app.md, section 6).

The gateway keeps its keys in a token: SoftHSM2 here, standing in for a TPM,
OP-TEE or a secure element behind the same PKCS#11 interface. These tests
always use the token. The rest of the suite uses it with
GATEWAY_KEY_STORAGE=pkcs11.
"""

from __future__ import annotations

import hashlib
from datetime import timedelta

from cryptography.hazmat.primitives import serialization

from tiny_test_harness.pkcs11 import uri_attribute, uri_from_pem
from tiny_test_harness.pki import load_csr

from .helpers import DEVICE_ID, provisioned, wait_until_online

HOUR = timedelta(hours=1)


def sha256_of(public_key) -> str:
    der = public_key.public_bytes(serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo)
    return hashlib.sha256(der).hexdigest()


def label_of(keyfile) -> str:
    uri = uri_from_pem(keyfile.read_bytes())
    assert uri is not None, f"{keyfile} is not a PKCS#11 URI file"
    return uri_attribute(uri, "object")


def test_t30_first_start_generates_its_key_in_the_token(gateway, token, provisioning, device_ca, cloud, broker, link):
    gateway.remove_identity()
    gateway.start()
    request = provisioning.wait_for_http_request()
    # The factory key that authenticates enrollment is in the token too.
    assert request.peer_certificate["common_name"] == f"factory-{DEVICE_ID}"
    csr = load_csr(request.body)
    issued = device_ca.sign_csr(request.body, valid_for=HOUR)
    request.respond(200, json_body=provisioned(issued, link.port))
    gateway.wait_for_log("enrolled")

    # Only the key's URI is on disk, and no private key is anywhere in the
    # gateway's files.
    label = label_of(gateway.identity / "device.key")
    state = gateway.identity.parent
    for path in state.rglob("*"):
        if path.is_file():
            assert b"PRIVATE KEY-----" not in path.read_bytes(), path

    # The key was generated in the token, and can never leave it.
    key = token.expect_protected_key(label)
    assert key["public_key_sha256"] == sha256_of(csr.public_key()) == sha256_of(issued.certificate.public_key())

    # TLS to the broker signs with the token key.
    wait_until_online(cloud)
    broker.wait_for_log(f"as {DEVICE_ID} ")


def test_t31_renewal_and_rollback_keep_only_the_keys_in_use(
    gateway, token, provisioning, device_ca, untrusted_device_ca, cloud
):
    short = device_ca.issue(DEVICE_ID, valid_for=timedelta(seconds=6))
    gateway.use_identity(short)
    installed = label_of(gateway.identity / "device.key")
    # After a rollback, the next renewal starts backoff_max later, with a new
    # key. A longer backoff_max keeps that key out of the token until the
    # test has listed the keys.
    gateway.start(backoff_max=5)
    wait_until_online(cloud)

    # An accepted renewal: a new key, generated in the token. The previous
    # key stays, in case the broker rejects the new certificate.
    request = provisioning.wait_for_http_request(timeout=8)
    renewed = device_ca.sign_csr(request.body, valid_for=timedelta(seconds=6))
    request.respond(200, json_body=provisioned(renewed))
    gateway.wait_for_log("renewed")
    wait_until_online(cloud)
    current = label_of(gateway.identity / "device.key")
    assert label_of(gateway.identity / "previous" / "device.key") == installed
    token.expect_protected_key(current)
    # "factory" and "initial" were installed by the test setup.
    assert {k.label for k in token.private_keys()} == {"factory", "initial", installed, current}

    # A renewal the broker rejects: rolled back, and the rejected key deleted.
    # The key before the current one is deleted when the new one is stored.
    request = provisioning.wait_for_http_request(timeout=8)
    request.respond(200, json_body=provisioned(untrusted_device_ca.sign_csr(request.body, valid_for=HOUR)))
    gateway.wait_for_log("renewal_rolled_back")
    wait_until_online(cloud)
    assert label_of(gateway.identity / "device.key") == current
    assert {k.label for k in token.private_keys()} == {"factory", "initial", current}
