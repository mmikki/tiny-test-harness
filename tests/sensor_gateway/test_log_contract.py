"""The gateway's log contract, examples/sensor_gateway/log-events.toml, agrees
with its source and its specification. Every other test here checks the
events that it causes; these also cover events that no test causes."""

from __future__ import annotations

import re

from tiny_test_harness import LogContract

from .conftest import GATEWAY, LOG_EVENTS

SPECIFICATION = GATEWAY.parents[2] / "docs" / "reference-app.md"


def test_the_contract_has_the_events_that_the_source_logs():
    logged = set(re.findall(r'\blog\("(\w+)"', GATEWAY.read_text()))
    assert set(LogContract.load(LOG_EVENTS).events) == logged


def test_the_specification_lists_the_same_events():
    section = SPECIFICATION.read_text().split("\n### Logs\n")[1].split("\n## ")[0]
    rows = [line.split("|")[1] for line in section.splitlines() if line.startswith("| `")]
    listed = {name for row in rows for name in re.findall(r"`(\w+)`", row)}
    assert listed == set(LogContract.load(LOG_EVENTS).events)
