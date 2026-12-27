"""Tests that channels say what a test can do with them (CH-2)."""

from __future__ import annotations

import sys

import pytest

from tiny_test_harness import Board, Channel, Directory, DutProcess, HttpServer, SerialLog, TcpProxy
from tiny_test_harness.mqtt import Mosquitto, MqttClient
from tiny_test_harness.mqtt_proxy import MqttProxy
from tiny_test_harness.pkcs11 import SoftToken
from tiny_test_harness.tpm import TpmToken

DIRECTIONS = {  # what each can do: send, receive
    MqttClient: (True, True),
    MqttProxy: (True, True),
    HttpServer: (True, True),
    Directory: (True, True),
    SerialLog: (True, True),
    DutProcess: (False, True),
    Mosquitto: (False, True),
    SoftToken: (False, True),
    TpmToken: (False, True),
    TcpProxy: (False, True),
    Board: (False, False),
}


def kinds(base: type[Channel]) -> set[type[Channel]]:
    return {base}.union(*(kinds(c) for c in base.__subclasses__()))


def test_every_channel_of_the_harness_declares_what_it_can_do():
    own = {c for c in kinds(Channel) - {Channel} if c.__module__.startswith("tiny_test_harness.")}
    assert {c.__name__ for c in own} == {c.__name__ for c in DIRECTIONS} | {"LogChannel"}
    for channel, directions in DIRECTIONS.items():
        assert (channel.can_send, channel.can_receive) == directions, channel
        declaring = [c for c in channel.__mro__ if c is not Channel and "can_send" in vars(c)]
        assert declaring and "can_receive" in vars(declaring[0]), f"{channel} only inherits the defaults"


def test_a_projects_own_channel_receives_only_unless_it_says_otherwise(journal):
    class Bus(Channel):
        pass

    assert (Bus(journal, "bus").can_send, Bus.can_receive) == (False, True)


def test_sending_on_a_log_that_only_receives_says_so(journal):
    before = journal.last_seq  # the journal holds the whole run
    with DutProcess(journal, [sys.executable, "-c", ""], name="device") as dut:
        with pytest.raises(RuntimeError, match="device: can't send: this channel only receives"):
            dut.write(b"help\n")
    assert not [r for r in journal.records(before) if r.direction == "outbound"]
