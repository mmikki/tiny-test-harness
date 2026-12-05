"""Stage 2 command and download scenarios T8 to T12 (docs/reference-app.md, section 6)."""

from __future__ import annotations

import hashlib
import json
import random

from .helpers import (
    COMMANDS,
    RESPONSES,
    TELEMETRY,
    bundle,
    collect_batches,
    send_command,
    values,
    wait_for_reply,
    wait_until_online,
    write_readings,
)  # fmt: skip


def test_t8_commands_reply_with_their_request_id_and_take_effect(gateway, cloud, spool, state):
    gateway.start()
    status = wait_until_online(cloud)

    send_command(cloud, "c-1", "set_batch_interval", seconds=2)
    assert wait_for_reply(cloud, "c-1")["status"] == "done"
    assert json.loads((state.path / "config.json").read_text()) == {"batch_interval": 2}

    write_readings(spool, [1, 2])
    send_command(cloud, "c-2", "get_diagnostics")
    reply = wait_for_reply(cloud, "c-2")
    assert reply["status"] == "done"
    diagnostics = reply["diagnostics"]
    assert diagnostics["spool_files"] == 2
    assert diagnostics["dropped"] == 0
    assert diagnostics["certificate_expires"] == status["certificate_expires"]
    assert diagnostics["uptime"] > 0

    # The new interval is in use: the readings wait about 2 s, not 0.5 s.
    cloud.expect_no_publish(TELEMETRY, duration=1.2)
    assert values(cloud.wait_for_publish(TELEMETRY, timeout=3)) == [1, 2]

    send_command(cloud, "c-3", "reboot")
    assert wait_for_reply(cloud, "c-3")["status"] == "failed"


def test_t9_a_repeated_command_is_not_run_again(gateway, cloud, state):
    gateway.start()
    wait_until_online(cloud)
    send_command(cloud, "c-1", "set_batch_interval", seconds=2)
    first = wait_for_reply(cloud, "c-1")
    send_command(cloud, "c-2", "set_batch_interval", seconds=3)
    wait_for_reply(cloud, "c-2")
    state.wait_for_change("config.json", "modified")

    # The cloud repeats c-1, for example because it missed the reply.
    send_command(cloud, "c-1", "set_batch_interval", seconds=2)
    assert wait_for_reply(cloud, "c-1") == first
    gateway.wait_for_log("command_repeated", request_id="c-1")
    state.expect_no_change("config.json", duration=0.5)

    # The results survive a restart.
    gateway.stop()
    gateway.start()
    wait_until_online(cloud)
    send_command(cloud, "c-1", "set_batch_interval", seconds=2)
    assert wait_for_reply(cloud, "c-1") == first
    state.expect_no_change("config.json", duration=0.5)
    assert json.loads((state.path / "config.json").read_text()) == {"batch_interval": 3}


def test_t10_config_bundle_is_installed_end_to_end(gateway, cloud, spool, state, update_server):
    state.write("config.json", {"batch_interval": 0.5})
    gateway.start()
    wait_until_online(cloud)

    content = json.dumps({"batch_max_readings": 3, "batch_interval": 0.2}).encode()
    send_command(cloud, "c-1", "install_bundle", **bundle(update_server, "/bundles/c2.json", content, "config"))
    assert wait_for_reply(cloud, "c-1")["status"] == "accepted"
    request = update_server.wait_for_http_request()
    assert (request.method, request.target) == ("GET", "/bundles/c2.json")
    request.respond(200, body=content, headers={"Content-Type": "application/json"})
    assert wait_for_reply(cloud, "c-1")["status"] == "done"

    # config.json is replaced in one step, never written in place.
    installed = state.wait_for_change("config.json", "modified")
    assert installed.content == content
    assert installed.record.attributes["replaced"], "config.json was written in place"

    write_readings(spool, range(1, 8))
    batches = collect_batches(cloud, range(1, 8))
    assert max(len(values(b)) for b in batches) == 3, [values(b) for b in batches]


def test_t11_download_resumes_and_respects_retry_after(gateway, cloud, state, update_server):
    gateway.start()
    wait_until_online(cloud)
    firmware = random.Random(11).randbytes(1024 * 1024)
    args = bundle(update_server, "/firmware/2.0.bin", firmware, "firmware")
    send_command(cloud, "c-1", "install_bundle", **args)
    assert wait_for_reply(cloud, "c-1")["status"] == "accepted"

    busy = update_server.wait_for_http_request()
    told = busy.respond(429, headers={"Retry-After": "1"})
    first = update_server.wait_for_http_request()
    waited = first.record.mono_time - told.mono_time
    assert waited >= 1.0, f"retried after {waited:.3f} s, but Retry-After was 1 s"

    # The connection breaks partway through the download.
    assert first.header("Range") is None
    first.respond(200, body=firmware, cut_after=400_000)
    resumed = update_server.wait_for_http_request()
    assert resumed.header("Range") == "bytes=400000-"
    resumed.respond(
        206, body=firmware[400_000:],
        headers={"Content-Range": f"bytes 400000-{len(firmware) - 1}/{len(firmware)}"},
    )  # fmt: skip
    assert wait_for_reply(cloud, "c-1")["status"] == "done"
    installed = state.path / "firmware" / f"{args['sha256']}.bin"
    assert installed.read_bytes() == firmware
    assert list((state.path / "downloads").iterdir()) == []


def test_t12_a_hash_mismatch_fails_and_installs_nothing(gateway, cloud, state, update_server):
    gateway.start()
    wait_until_online(cloud)
    firmware = random.Random(12).randbytes(10_000)
    corrupted = bytearray(firmware)
    corrupted[5000] ^= 1
    args = bundle(update_server, "/firmware/2.0.bin", firmware, "firmware")
    send_command(cloud, "c-1", "install_bundle", **args)
    assert wait_for_reply(cloud, "c-1")["status"] == "accepted"

    update_server.wait_for_http_request().respond(200, body=bytes(corrupted))
    reply = wait_for_reply(cloud, "c-1")
    assert reply["status"] == "failed", reply
    assert hashlib.sha256(corrupted).hexdigest() in reply["detail"]
    firmware_dir = state.path / "firmware"
    assert not firmware_dir.exists() or list(firmware_dir.iterdir()) == []
    assert list((state.path / "downloads").iterdir()) == []


def test_t18_an_invalid_command_is_logged_and_not_answered(gateway, cloud):
    gateway.start()
    wait_until_online(cloud)
    invalid = [
        (b"reboot now", "JSONDecodeError"),
        ({"command": "get_diagnostics"}, "KeyError"),
        ({"request_id": 7, "command": "get_diagnostics"}, "ValueError"),
    ]
    for payload, error in invalid:
        cloud.publish(COMMANDS, payload)
        logged = gateway.wait_for_log("command_invalid")
        assert logged["reason"].startswith(error), logged
    # Without a request ID there is nothing to reply to.
    cloud.expect_no_publish(RESPONSES, duration=0.5)

    send_command(cloud, "c-1", "get_diagnostics")
    assert wait_for_reply(cloud, "c-1")["status"] == "done"
