"""Readings and checks shared by the sensor gateway tests."""

from __future__ import annotations

import hashlib
from collections.abc import Iterable
from typing import Any

from tiny_test_harness import Directory, ExpectationFailed, HttpServer
from tiny_test_harness.mqtt import MqttClient, Publish
from tiny_test_harness.pki import Issued

DEVICE_ID = "gw-001"
TELEMETRY = f"devices/{DEVICE_ID}/telemetry"
STATUS = f"devices/{DEVICE_ID}/status"
COMMANDS = f"devices/{DEVICE_ID}/commands"
RESPONSES = f"devices/{DEVICE_ID}/responses"


def name(i: int) -> str:
    return f"r-{i:03}.json"


def reading(i: int) -> dict:
    """Reading number i. Its value identifies it."""
    return {"sensor": "temp1", "time": f"2026-12-03T10:{i // 60:02}:{i % 60:02}Z", "value": float(i)}


def write_readings(spool: Directory, numbers: Iterable[int]) -> None:
    for i in numbers:
        spool.write(name(i), reading(i))


def values(batch: Publish) -> list[int]:
    return [int(r["value"]) for r in batch.json()["readings"]]


def collect_batches(cloud: MqttClient, wanted: Iterable[int], timeout: float = 5) -> list[Publish]:
    """Wait for telemetry batches until every wanted reading has arrived."""
    missing = set(wanted)
    batches = []
    while missing:
        batch = cloud.wait_for_publish(TELEMETRY, timeout=timeout)
        batches.append(batch)
        missing -= set(values(batch))
    return batches


def check_batches(batches: list[Publish], expected: Iterable[int]) -> None:
    """Check that each expected reading arrived, with no other readings.

    A batch may arrive more than once, but only with the same ID and content.
    A reading in two batches with different IDs is a duplicate that the cloud
    cannot recognise.
    """
    by_id: dict[str, list[int]] = {}
    for batch in batches:
        batch_id = batch.json()["batch_id"]
        if by_id.setdefault(batch_id, values(batch)) != values(batch):
            raise ExpectationFailed(f"batch {batch_id} was sent again with other readings")
    seen: dict[int, str] = {}
    for batch_id, numbers in by_id.items():
        for i in numbers:
            if i in seen:
                raise ExpectationFailed(
                    f"reading {i} was published in batch {seen[i]} and again in {batch_id}"
                )
            seen[i] = batch_id
    expected = set(expected)
    if set(seen) != expected:
        raise ExpectationFailed(
            f"missing readings {sorted(expected - set(seen))}, "
            f"unexpected readings {sorted(set(seen) - expected)}"
        )


def wait_for_deleted(spool: Directory, numbers: Iterable[int]) -> None:
    spool.wait_for_changes([name(i) for i in numbers], "deleted")


def wait_until_online(cloud: MqttClient) -> dict:
    """Wait for an online status, skipping offline ones. Return the status."""
    while (status := cloud.wait_for_publish(STATUS).json())["state"] != "online":
        pass
    return status


def send_command(cloud: MqttClient, request_id: str, command: str, **args: Any) -> None:
    cloud.publish(COMMANDS, {"request_id": request_id, "command": command, "args": args})


def wait_for_reply(cloud: MqttClient, request_id: str, timeout: float = 5) -> dict:
    """Return the next reply, which must be for `request_id`."""
    reply = cloud.wait_for_publish(RESPONSES, timeout=timeout).json()
    if reply.get("request_id") != request_id:
        raise ExpectationFailed(f"expected a reply to {request_id}, got {reply}")
    return reply


def expires(issued: Issued) -> str:
    """The certificate's expiry time, as the gateway reports it."""
    return issued.certificate.not_valid_after_utc.isoformat().replace("+00:00", "Z")


def provisioned(issued: Issued, port: int | None = None) -> dict:
    """A provisioning service reply with this certificate, and the broker's port."""
    reply: dict[str, Any] = {"certificate": issued.chain_pem.decode()}
    if port is not None:
        reply["mqtt"] = {"host": "localhost", "port": port}
    return reply


def bundle(server: HttpServer, path: str, content: bytes, target: str) -> dict:
    """The install_bundle arguments for `content`, served at `path`."""
    return {
        "url": f"https://localhost:{server.port}{path}",
        "sha256": hashlib.sha256(content).hexdigest(),
        "size": len(content),
        "target": target,
    }
