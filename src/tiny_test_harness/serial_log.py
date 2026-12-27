"""A DUT's log from a serial port (LOG-1).

    with SerialLog(journal, "/dev/ttyACM0", baudrate=115200) as console:
        console.wait_for_log("net.up")

The port is anything pyserial opens: a device such as `/dev/ttyACM0`, or a
URL such as `socket://localhost:4321`, which is how QEMU offers a board's
UART (`-serial tcp::4321,server=on,wait=off`). pyserial is an optional
dependency: `pip install tiny-test-harness[serial]`.

Lines are classified as a DUT process's are (logs.py): `log.event`,
`log.invalid` or `log.text`, a `decoder` reads a log that isn't JSON, and a
`contract` checks the events.
A line is recorded when its line ending is read, and its time is that
moment. Serial adds its own delays before then: USB serial adapters buffer
data for a few milliseconds, and a slow baud rate takes about 1 ms per 10
characters at 115200 baud.

What a serial line does differently from a process's stderr:
- **Line endings:** `\\n`, `\\r\\n` and `\\r` all end a line, as devices use
  each of them. Empty lines are skipped.
- **Partial lines:** a line still unfinished when the port closes or goes
  away, or still without a line ending after `max_line` bytes, is recorded
  with `partial: true`, and reading goes on (LOG-6).
- **The port going away:** a USB adapter disappears while its board is
  power-cycled. With `reopen=True`, the default, that is recorded as
  `serial.lost`, and the channel opens the port again as soon as it is
  back (`serial.reopened`). With `reopen=False`, reading stops.

`write()` sends bytes to the DUT, such as a command on its console, and
records them as `serial.written`.
"""

from __future__ import annotations

import threading
from pathlib import Path
from typing import Any

from .contract import LogContract
from .journal import ExpectationFailed, HarnessError, Journal, Record
from .logs import Decoder, LogChannel
from .tcp_proxy import refuse_itself

__all__ = ["SerialLog"]

READ_TIMEOUT = 0.05  # seconds; how quickly the reader notices close()
REOPEN_INTERVAL = 0.2  # seconds between attempts to open a port that went away
MAX_LINE = 4096


def _serial() -> Any:
    try:
        import serial
    except ImportError as error:  # pragma: no cover - the test environment has pyserial
        raise HarnessError("SerialLog needs pyserial: pip install tiny-test-harness[serial]") from error
    return serial


class SerialLog(LogChannel):
    """Records the lines a DUT writes to a serial port."""

    can_send = True
    can_receive = True

    def __init__(
        self,
        journal: Journal,
        port: str,
        *,
        name: str = "serial",
        baudrate: int = 115200,
        log_contract: bool = True,
        decoder: Decoder | None = None,
        reopen: bool = True,
        max_line: int = MAX_LINE,
        plain_lines: bool = False,
        contract: LogContract | str | Path | None = None,
        violations: str = "fail",
    ):
        super().__init__(
            journal, name, log_contract=log_contract, decoder=decoder, plain_lines=plain_lines,
            contract=contract, violations=violations,
        )  # fmt: skip
        self.port = port
        """The serial port, such as "/dev/ttyACM0", or a pyserial URL."""
        self.baudrate = baudrate
        self.reopen = reopen
        self.max_line = max_line
        self._serial: Any = None
        self._closing = threading.Event()
        self._reader: threading.Thread | None = None
        self._write_lock = threading.Lock()

    def __enter__(self) -> SerialLog:
        self.open()
        return self

    @property
    def is_open(self) -> bool:
        """Whether the port is being read. Stays true while the harness waits for
        a lost port to return."""
        return self._reader is not None and self._reader.is_alive()

    def open(self) -> Record:
        """Open the port and start recording what arrives on it."""
        if self.is_open:
            raise RuntimeError(f"{self.name} is already open")
        try:
            self._serial = self._connect()
        except Exception as error:
            raise HarnessError(f"{self.name}: could not open {self.port}: {error}") from error
        self._closing.clear()
        record = self.journal.append(
            "lifecycle", "serial.opened", channel=self.name, attributes={"port": self.port, "baudrate": self.baudrate}
        )
        self._reader = threading.Thread(target=self._read, name=f"{self.name}-read", daemon=True)
        self._reader.start()
        return record

    def write(self, data: bytes) -> Record:
        """Send bytes to the DUT, such as a line on its console."""
        port = self._serial
        if not self.is_open or port is None:
            raise RuntimeError(f"{self.name} is not open")

        def send() -> None:
            with self._write_lock:
                port.write(data)
                port.flush()

        return self.journal.append_after(
            send, "message", "serial.written", channel=self.name, direction="outbound", body=data
        )

    def close(self) -> None:
        """Stop reading and close the port. Fail if the log broke its rules, or
        Inconclusive if a gap in it puts a passed check in doubt (logs.py)."""
        if self._reader is not None:
            self._closing.set()
            self._reader.join()
            self._reader = None
            self.journal.append("lifecycle", "serial.closed", channel=self.name, attributes={"port": self.port})
        problem = self._contract_problem()
        if problem:
            raise ExpectationFailed(f"{self.name} {problem}")
        self._look_again()

    def _connect(self) -> Any:
        port = _serial().serial_for_url(self.port, baudrate=self.baudrate, timeout=READ_TIMEOUT, do_not_open=True)
        if self.port.lower().startswith("socket://"):
            # pyserial's socket open() ends by discarding what has arrived. A
            # simulated board writes as soon as it is connected, as QEMU's UART
            # does, so that would be its first lines. A real port keeps the
            # flush: what waits there is from before the test.
            port.reset_input_buffer = lambda: None
        port.open()
        sock = getattr(port, "_socket", None)
        if sock is not None:  # a simulated board's: it may not listen yet
            try:
                refuse_itself(sock)
            except ConnectionRefusedError:
                port.is_open = False  # already closed: its close() would wait
                raise
        return port

    def _read(self) -> None:
        serial = _serial()
        pending = b""
        try:
            while not self._closing.is_set():
                try:
                    data = self._serial.read(max(1, self._serial.in_waiting))
                except (serial.SerialException, OSError) as error:
                    if self._closing.is_set():
                        break
                    if pending:
                        self._record_line(pending, partial=True)
                        pending = b""
                    if not self._lost(error):
                        return
                    continue
                pending = self._split(pending + data)
            if pending:
                self._record_line(pending, partial=True)
        except Exception as error:
            self.journal.fail(error)
        finally:
            self._close_port()

    def _split(self, data: bytes) -> bytes:
        """Record each complete line in `data`. Returns what is left."""
        while True:
            ends = [i for i in (data.find(b"\n"), data.find(b"\r")) if i >= 0]
            if not ends:
                break
            end = min(ends)
            line, data = data[:end], data[end + 1 :]
            if line:
                self._record_line(line)
        while len(data) > self.max_line:
            self._record_line(data[: self.max_line], partial=True)
            data = data[self.max_line :]
        return data

    def _lost(self, error: BaseException) -> bool:
        """The port went away. Record it, and open it again when it is back,
        unless reopen is off. Returns whether reading goes on."""
        self.journal.append(
            "lifecycle", "serial.lost", channel=self.name, attributes={"port": self.port, "error": str(error)}
        )
        self._close_port()
        if not self.reopen:
            return False
        while not self._closing.wait(REOPEN_INTERVAL):
            try:
                self._serial = self._connect()
            except Exception:
                continue
            self.journal.append("lifecycle", "serial.reopened", channel=self.name, attributes={"port": self.port})
            return True
        return False

    def _close_port(self) -> None:
        port, self._serial = self._serial, None
        if port is not None:
            try:
                port.close()
            except Exception:  # pragma: no cover - closing a port that is already gone
                pass
