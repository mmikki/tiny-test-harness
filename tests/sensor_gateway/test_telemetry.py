"""Stage 1 telemetry scenarios T1 to T4 (docs/reference-app.md, section 6)."""

from __future__ import annotations

from .helpers import (
    STATUS,
    TELEMETRY,
    check_batches,
    collect_batches,
    name,
    reading,
    values,
    wait_for_deleted,
    write_readings,
)  # fmt: skip


def test_t1_readings_are_batched_and_deleted_only_after_ack(gateway, cloud, spool, link):
    gateway.start()
    cloud.wait_for_publish(STATUS)

    write_readings(spool, range(1, 26))
    batches = collect_batches(cloud, range(1, 26))
    assert all(len(values(b)) <= 10 for b in batches), [values(b) for b in batches]
    assert [i for b in batches for i in values(b)] == list(range(1, 26))
    wait_for_deleted(spool, range(1, 26))

    # Hold back the broker's acknowledgements: the broker has the batch,
    # but the gateway must keep the files until it hears so.
    link.hold("to_client")
    write_readings(spool, range(26, 29))
    unacknowledged = cloud.wait_for_publish(TELEMETRY)
    assert values(unacknowledged) == [26, 27, 28]
    spool.expect_no_change(change="deleted", duration=1.0)

    link.release()
    wait_for_deleted(spool, range(26, 29))
    gateway.wait_for_log("batch_published", batch_id=unacknowledged.json()["batch_id"])


def test_t2_invalid_reading_is_rejected_and_others_published(gateway, cloud, spool):
    gateway.start()
    cloud.wait_for_publish(STATUS)

    invalid = {"r-002.json": b"{not json", "r-003.json": b'{"sensor": "temp1"}'}
    spool.write(name(1), reading(1))
    for file, content in invalid.items():
        spool.write(file, content)
    spool.write(name(4), reading(4))

    batch = cloud.wait_for_publish(TELEMETRY)
    assert values(batch) == [1, 4]
    for file, content in invalid.items():
        gateway.wait_for_log("reading_rejected", file=file)
        assert (spool.path / "rejected" / file).read_bytes() == content


def test_t3_readings_survive_a_lost_link_without_loss_or_duplicates(gateway, cloud, spool, link):
    gateway.start()
    cloud.wait_for_publish(STATUS)
    write_readings(spool, range(1, 6))
    check_batches(collect_batches(cloud, range(1, 6)), range(1, 6))
    wait_for_deleted(spool, range(1, 6))

    # The broker gets the next batch, but its acknowledgement is lost
    # with the connection.
    link.hold("to_client")
    write_readings(spool, range(6, 11))
    unacknowledged = cloud.wait_for_publish(TELEMETRY)
    assert values(unacknowledged) == list(range(6, 11))
    link.refuse_connections()
    link.drop_connections()
    gateway.wait_for_log("mqtt_disconnected")
    gateway.wait_for_log("mqtt_connect_failed")
    kept = spool.names()
    deleted = [name(i) for i in range(6, 11) if name(i) not in kept]
    assert not deleted, f"deleted before the broker acknowledged them: {deleted}"

    # More readings arrive while the gateway is offline.
    write_readings(spool, range(11, 16))
    link.release()
    link.accept_connections()
    batches = [unacknowledged, *collect_batches(cloud, range(6, 16))]
    check_batches(batches, range(6, 16))
    wait_for_deleted(spool, range(6, 16))


def test_t3_readings_survive_a_broker_restart(gateway, cloud, spool, broker):
    gateway.start()
    cloud.wait_for_publish(STATUS)

    broker.stop()
    gateway.wait_for_log("mqtt_disconnected")
    gateway.wait_for_log("mqtt_connect_failed")
    write_readings(spool, range(1, 6))
    spool.expect_no_change(change="deleted", duration=0.5)

    broker.start()
    check_batches(collect_batches(cloud, range(1, 6)), range(1, 6))
    wait_for_deleted(spool, range(1, 6))


def test_t4_oldest_readings_are_dropped_and_counted(gateway, cloud, spool, link):
    link.refuse_connections()
    gateway.start(max_spool_files=5)
    gateway.wait_for_log("mqtt_connect_failed")

    write_readings(spool, range(1, 9))
    wait_for_deleted(spool, range(1, 4))
    spool.expect_no_change(change="deleted", duration=0.5)
    assert sum(e["count"] for e in gateway.log_events("readings_dropped")) == 3

    link.accept_connections()
    status = cloud.wait_for_publish(STATUS).json()
    assert status["state"] == "online"
    assert status["dropped"] == 3
    check_batches(collect_batches(cloud, range(4, 9)), range(4, 9))
