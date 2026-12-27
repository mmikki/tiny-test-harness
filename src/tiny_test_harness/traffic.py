"""Data use: how many bytes the device sent and received over the network.

Channels that carry the device's network traffic (TcpProxy, HttpServer)
count the bytes on the wire, including TLS overhead, but not TCP/IP headers.
`sent` is from the device to the server, `received` from the server to the
device.

expect_data_at_most() turns a data budget into a check:

    expect_data_at_most(journal, link, update_server, total=60_000)
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol

from .journal import ExpectationFailed, HarnessError, Journal, Record

__all__ = ["Traffic", "expect_data_at_most"]


@dataclass(frozen=True)
class Traffic:
    """Bytes that the device sent and received, with TLS overhead but without
    TCP/IP headers. Two of them can be added."""

    sent: int = 0
    received: int = 0

    @property
    def total(self) -> int:
        """The bytes in both directions together."""
        return self.sent + self.received

    def __add__(self, other: Traffic) -> Traffic:
        return Traffic(self.sent + other.sent, self.received + other.received)


class Metered(Protocol):
    name: str

    def traffic(self) -> Traffic: ...


def expect_data_at_most(
    journal: Journal,
    *channels: Metered,
    total: int | None = None,
    sent: int | None = None,
    received: int | None = None,
) -> Traffic:
    """Fail if the device used more data on `channels` than allowed.

    Counts every byte since each channel started, on open and closed
    connections. Give at least one limit, in bytes. Returns the traffic, so
    the test can check it further.
    """
    if not channels:
        raise HarnessError("name the channels that carry the device's traffic")
    given = {"total": total, "sent": sent, "received": received}
    limits: dict[str, int] = {k: v for k, v in given.items() if v is not None}
    if not limits:
        raise HarnessError("give a limit: total, sent or received")
    used = Traffic()
    for channel in channels:
        used += channel.traffic()
    over = {k: getattr(used, k) for k, limit in limits.items() if getattr(used, k) > limit}
    what = "data use at most " + ", ".join(f"{k} {v:,} B" for k, v in limits.items())
    record = _record(journal, not over, what, channels, used, limits)
    if over:
        details = ", ".join(f"{k} {v:,} B > {limits[k]:,} B" for k, v in over.items())
        raise ExpectationFailed(
            f"the device used too much data on {', '.join(c.name for c in channels)}: {details} (#{record.seq})"
        )
    return used


def _record(
    journal: Journal,
    passed: bool,
    what: str,
    channels: tuple[Metered, ...],
    used: Traffic,
    limits: dict[str, int],
) -> Record:
    return journal.append(
        "result",
        "expect.passed" if passed else "expect.failed",
        attributes={
            "expected": what,
            "data": {
                "channels": [c.name for c in channels],
                "sent": used.sent,
                "received": used.received,
                "limits": limits,
            },
        },
    )
