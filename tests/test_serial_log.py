"""Tests of the serial log channel (LOG-1): a pseudo-terminal stands in for a
USB serial device, and a TCP socket for QEMU's UART."""

from __future__ import annotations

import json
import os
import socket
import sys
import threading
import time

import pytest

from tiny_test_harness import Board, Dut, DutProcess, ExpectationFailed, HarnessError, Inconclusive, SerialLog
from tiny_test_harness.tcp_proxy import reserve


def event(name: str, **fields: object) -> bytes:
    return json.dumps({"event": name, **fields}).encode() + b"\n"


@pytest.fixture
def pty():
    """A pseudo-terminal: the test writes to `master` as the device would,
    and the channel opens `path` as it would open /dev/ttyACM0."""
    master, slave = os.openpty()
    path = os.ttyname(slave)
    yield master, path
    os.close(master)
    os.close(slave)


class Uart:
    """A TCP server that plays a board's UART, as QEMU's `-serial tcp::PORT,server`."""

    def __init__(self) -> None:
        self.server = socket.create_server(("127.0.0.1", 0))
        self.url = f"socket://127.0.0.1:{self.server.getsockname()[1]}"
        self.connection: socket.socket | None = None

    def accept(self) -> socket.socket:
        self.server.settimeout(5)
        self.connection, _ = self.server.accept()
        return self.connection

    def close(self) -> None:
        if self.connection:
            self.connection.close()
        self.server.close()


@pytest.fixture
def uart():
    server = Uart()
    yield server
    server.close()


def test_a_serial_device_logs_events_and_takes_console_input(journal, pty):
    master, path = pty
    start = journal.last_seq
    with SerialLog(journal, path, name="board") as board:
        os.write(master, event("boot", version="1.2"))
        assert board.wait_for_log("boot")["version"] == "1.2"
        board.write(b"reset\n")
        assert os.read(master, 100) == b"reset\n"
    types = [r.type for r in journal.records(start) if r.channel == "board"]
    assert types[0] == "serial.opened" and types[-1] == "serial.closed"
    assert "serial.written" in types


def test_qemus_uart_over_tcp(journal, uart):
    accepted = threading.Thread(target=uart.accept)
    accepted.start()
    with SerialLog(journal, uart.url, name="qemu") as qemu:
        accepted.join()
        assert uart.connection is not None
        uart.connection.sendall(event("started") + event("connected", broker="broker.test"))
        qemu.wait_for_log("started")
        assert qemu.wait_for_log("connected")["broker"] == "broker.test"


def test_what_a_simulated_board_sends_as_it_is_connected_is_kept(journal, uart, monkeypatch):
    # The board writes at once, and on a busy machine its line arrives before
    # opening the port has ended (issue #48).
    def boot() -> None:
        uart.accept().sendall(event("boot", board="mps2-an386"))

    booted = threading.Thread(target=boot)
    booted.start()
    connect = socket.create_connection

    def connect_slowly(*args, **kwargs):
        connection = connect(*args, **kwargs)
        booted.join(5)
        return connection

    monkeypatch.setattr(socket, "create_connection", connect_slowly)
    with SerialLog(journal, uart.url, name="qemu") as qemu:
        assert qemu.wait_for_log("boot", timeout=2)["board"] == "mps2-an386"


def test_every_line_ending_ends_a_line_and_empty_lines_are_skipped(journal, pty):
    master, path = pty
    with SerialLog(journal, path, plain_lines=True) as log:
        os.write(master, b"one\r\ntwo\rthree\n\n\r\nfo")
        log.wait_for_line("three")
        os.write(master, b"ur\n")
        log.wait_for_line("four")
        assert [r.attributes["line"] for r in log.log_lines()] == ["one", "two", "three", "four"]


def test_a_line_cut_short_is_recorded_as_partial(journal, pty):
    # A device that resets in the middle of a line, or a port closed in the
    # middle of one: what arrived is still recorded (LOG-6).
    master, path = pty
    log = SerialLog(journal, path, plain_lines=True, max_line=8)
    log.open()
    os.write(master, b"0123456789")  # no line ending after max_line bytes
    log.wait_for_line("01234567")
    os.write(master, b"abc\nunfin")
    log.wait_for_line("89abc")
    time.sleep(0.2)
    log.close()
    lines = [(r.attributes["line"], r.attributes.get("partial", False)) for r in log.log_lines()]
    assert lines == [("01234567", True), ("89abc", False), ("unfin", True)]


def test_lines_outside_the_contract_fail_on_close(journal, pty):
    master, path = pty
    log = SerialLog(journal, path)
    log.open()
    os.write(master, event("boot") + b"ets Jun  8 2016 00:22:57\n")
    log.wait_for_log("boot")
    time.sleep(0.2)
    with pytest.raises(ExpectationFailed, match="1 log lines that are not events"):
        log.close()


def test_a_decoder_reads_a_log_that_isnt_json(journal, pty):
    # Firmware often logs a compact form, decoded on the host (LOG-8).
    def compact(line: bytes) -> dict | None:
        if not line.startswith(b"E "):
            return None
        name, *values = line[2:].decode().split()
        return {"event": name, "values": [int(v) for v in values]}

    master, path = pty
    with SerialLog(journal, path, decoder=compact, plain_lines=True) as log:
        os.write(master, b"E conn.state 3\nboot banner\n")
        assert log.wait_for_log("conn.state")["values"] == [3]
        assert log.wait_for_line("banner").attributes["line"] == "boot banner"


def test_a_port_connected_to_itself_is_not_the_board(journal, monkeypatch):
    """While a simulated board isn't listening yet, the system may choose its
    port for the harness's own end, and TCP connects the two. That is no
    board, and the board can have its port at once."""
    with reserve() as reserved:
        address = reserved.getsockname()
    create_connection = socket.create_connection
    monkeypatch.setattr(
        socket, "create_connection", lambda to, **options: create_connection(to, source_address=address, **options)
    )
    log = SerialLog(journal, f"socket://127.0.0.1:{address[1]}", name="qemu")
    with pytest.raises(HarnessError, match="reached only itself"):
        log.open()
    monkeypatch.undo()
    with socket.socket() as board:
        board.bind(address)  # without SO_REUSEADDR: nothing is left of the connection
        board.listen()
        with log:
            connection, _ = board.accept()
            with connection:
                connection.sendall(event("boot"))
                log.wait_for_log("boot")
                log.close()


def test_a_port_that_goes_away_is_opened_again(journal, uart):
    # A USB serial adapter disappears while its board is power-cycled. The
    # half line from before the loss is kept, marked partial.
    accepted = threading.Thread(target=uart.accept)
    accepted.start()
    with SerialLog(journal, uart.url, name="board", plain_lines=True) as board:
        accepted.join()
        assert uart.connection is not None
        uart.connection.sendall(event("boot", n=1) + b"half a li")
        board.wait_for_log("boot", n=1)
        uart.connection.close()
        uart.accept()
        assert journal.wait(lambda r: r.type == "serial.reopened", after=0, timeout=5)
        uart.connection.sendall(event("boot", n=2))
        board.wait_for_log("boot", n=2)
    types = [r.type for r in journal.records() if r.channel == "board" and r.kind != "result"]
    assert types.index("log.text") < types.index("serial.lost") < types.index("serial.reopened")
    assert [(r.attributes["line"], r.attributes["partial"]) for r in board.log_lines()] == [("half a li", True)]


def test_a_lost_port_makes_the_absence_of_an_event_inconclusive(journal, uart):
    accepted = threading.Thread(target=uart.accept)
    accepted.start()
    with SerialLog(journal, uart.url, name="board") as board:
        accepted.join()
        assert uart.connection is not None
        uart.connection.sendall(event("boot", n=1))
        board.wait_for_log("boot", n=1)
        board.expect_no_log("failed", duration=0)  # before the loss: not in doubt
        start = journal.last_seq
        uart.connection.close()
        lost = journal.wait(lambda r: r.type == "serial.lost", after=start, timeout=5)
        assert lost
        with pytest.raises(Inconclusive, match=f"the serial port was lost at #{lost.seq}"):
            board.expect_no_log("failed", duration=0)
        uart.accept()
        back = journal.wait(lambda r: r.type == "serial.reopened", after=start, timeout=5)
        assert back
        with pytest.raises(Inconclusive, match=f"lost at #{lost.seq}, until #{back.seq}"):
            board.expect_no_log("failed", duration=0)
        uart.connection.sendall(event("boot", n=2))
        board.wait_for_log("boot", n=2)
        board.expect_no_log("failed", duration=0)  # after it


class ClosingPart:
    """An adapter or a port that reports a problem when it is closed."""

    def __init__(self, journal, problem: Exception | None):
        self.journal, self.name, self.problem = journal, "part", problem

    def close(self) -> None:
        if self.problem:
            raise self.problem


@pytest.mark.parametrize("other", [ExpectationFailed("crashed"), HarnessError("bench broke")])
def test_a_device_reports_a_failure_before_an_inconclusive_result(journal, other):
    def device(adapter: Exception | None, serial: Exception | None) -> Dut:
        return Dut(ClosingPart(journal, adapter), ClosingPart(journal, serial))

    unclear = Inconclusive("a gap")
    for problems in ((unclear, other), (other, unclear)):
        with pytest.raises(type(other)):
            device(*problems).close()
    with pytest.raises(Inconclusive), device(None, unclear):
        pass
    with pytest.raises(ZeroDivisionError), device(None, unclear):
        raise ZeroDivisionError


def test_without_reopen_reading_stops_when_the_port_goes_away(journal, uart):
    accepted = threading.Thread(target=uart.accept)
    accepted.start()
    board = SerialLog(journal, uart.url, name="board", reopen=False)
    board.open()
    accepted.join()
    assert uart.connection is not None
    uart.connection.close()
    assert journal.wait(lambda r: r.type == "serial.lost", after=0, timeout=5)
    deadline = time.monotonic() + 5
    while board.is_open and time.monotonic() < deadline:
        time.sleep(0.01)
    assert not board.is_open
    with pytest.raises(RuntimeError, match="not open"):
        board.write(b"x")
    board.close()


class ProbedBoard(Board):
    """A board on a pseudo-terminal, which is there whether the board runs or
    not, as a debug probe's port is. Its firmware logs as soon as it is reset,
    before the reset tool has finished."""

    def __init__(self, journal, master: int):
        super().__init__(journal, {"reset": ["true"]})
        self.master = master

    def run(self, action, **kwargs):
        os.write(self.master, event("boot", n=1))
        return super().run(action, **kwargs)


def test_the_first_line_after_a_start_is_kept(journal, pty):
    master, path = pty
    os.write(master, event("boot", n=0))  # from before the test
    with Dut(ProbedBoard(journal, master), SerialLog(journal, path)) as dut:
        start = journal.last_seq
        dut.start()
        assert dut.log.wait_for_log("boot", timeout=2)["n"] == 1
        opened, reset = (journal.wait(lambda r, t=t: r.type == t, after=start, timeout=1)
                         for t in ("serial.opened", "device.reset"))  # fmt: skip
        assert opened and reset and opened.seq < reset.seq
        dut.start()  # the port is open already
        assert dut.log.wait_for_log("boot", timeout=2)["n"] == 1  # or the test ends in the middle of the line


def test_a_port_that_cant_be_opened_is_a_harness_error(journal, tmp_path):
    with pytest.raises(HarnessError, match="could not open"):
        SerialLog(journal, str(tmp_path / "ttyACM9")).open()


def test_a_port_is_opened_once(journal, pty):
    _, path = pty
    with SerialLog(journal, path) as log, pytest.raises(RuntimeError, match="already open"):
        log.open()


def test_a_process_log_can_have_a_decoder_too(journal):
    code = "import sys; print('E ready 1', file=sys.stderr)"

    def compact(line: bytes) -> dict:
        return {"event": line.split()[1].decode()}

    with DutProcess(journal, [sys.executable, "-c", code], decoder=compact) as dut:
        dut.start()
        assert dut.wait_for_log("ready").event == "ready"
        dut.wait_for_exit(code=0)
