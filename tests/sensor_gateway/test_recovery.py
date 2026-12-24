"""Scenario T17: the gateway is killed and restarted (docs/reference-app.md, section 6)."""

from __future__ import annotations

import random

from .helpers import (
    bundle,
    check_batches,
    collect_batches,
    send_command,
    wait_for_deleted,
    wait_for_reply,
    wait_until_online,
    write_readings,
)  # fmt: skip


def test_t17_killed_while_publishing_loses_and_duplicates_nothing(gateway, cloud, spool, link):
    gateway.start()
    wait_until_online(cloud)

    # The batch never reaches the broker: the gateway dies with it in flight.
    link.hold("to_server")
    write_readings(spool, range(1, 6))
    gateway.wait_for_log("batch_sent")
    # Looked at before the kill: a gateway that deletes too early does it just
    # after that log line, and the kill sometimes came first.
    spool.expect_no_change(change="deleted", duration=0.5)
    gateway.kill()
    link.drop_connections()
    link.release()

    gateway.start()
    check_batches(collect_batches(cloud, range(1, 6)), range(1, 6))
    wait_for_deleted(spool, range(1, 6))


def test_t17_killed_while_downloading_resumes_after_restart(gateway, cloud, state, update_server):
    gateway.start()
    wait_until_online(cloud)
    firmware = random.Random(17).randbytes(1024 * 1024)
    args = bundle(update_server, "/firmware/2.0.bin", firmware, "firmware")
    send_command(cloud, "c-1", "install_bundle", **args)
    assert wait_for_reply(cloud, "c-1")["status"] == "accepted"
    update_server.wait_for_http_request().respond(200, body=firmware, cut_after=300_000)
    gateway.wait_for_log("download_retry")
    gateway.kill()

    restarted = gateway.start()
    wait_until_online(cloud)
    # The cloud asks for c-1's result, then tries again with a new request.
    send_command(cloud, "c-1", "install_bundle", **args)
    assert wait_for_reply(cloud, "c-1")["detail"] == "interrupted by a restart"
    send_command(cloud, "c-2", "install_bundle", **args)
    assert wait_for_reply(cloud, "c-2")["status"] == "accepted"

    # The killed gateway may already have sent its retry: skip that request.
    while (resumed := update_server.wait_for_http_request()).record.seq < restarted.seq:
        pass
    assert resumed.header("Range") == "bytes=300000-"
    resumed.respond(
        206, body=firmware[300_000:],
        headers={"Content-Range": f"bytes 300000-{len(firmware) - 1}/{len(firmware)}"},
    )  # fmt: skip
    assert wait_for_reply(cloud, "c-2")["status"] == "done"
    assert (state.path / "firmware" / f"{args['sha256']}.bin").read_bytes() == firmware
    assert list((state.path / "downloads").iterdir()) == []
