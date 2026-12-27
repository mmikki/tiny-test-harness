"""A DUT that runs as a local process, and its structured log.

The process writes one JSON object per line to stderr. Each line becomes a
`log.event` record. A line that is not a JSON object with an "event" field is
recorded as `log.invalid`, and fails the test when the process is closed. So
does an event that breaks the `contract`, if one is given (logs.py). Lines on
stdout are recorded as `dut.stdout`.

An application that also logs plain text to stderr can be started with
`plain_lines=True`. Its JSON events are still `log.event` records, and its
other lines become `log.text` records, which wait_for_line() and log_lines()
check, without failing the test. A `decoder` reads a log that isn't JSON
(logs.py).

The process runs in a session of its own. stop() asks the process itself,
which may be a wrapper that stops what it started; kill() kills its whole
process group, as power loss would, so that a child, such as QEMU under a
wrapper script, does not outlive it and hold its output open.

Each exit is recorded as `dut.exited`, after every line the process wrote.
An exit that the test did not cause, with stop() or kill(), fails the test
when the process is closed.

A DutProcess is also a DUT adapter (device.py): reset() restarts it,
power_off() kills it as power loss would, and power_on() starts it.
flash() chooses the images it starts with, as flashing does for a board:
the image for `{firmware}` in the command, or, with an address, an image
that the `load` arguments add, such as QEMU's
`-device loader,file={firmware},addr={address}`. Images stay for later
starts, as they would in flash. `dut.flashed` holds the image's SHA-256 and
size, as two builds can have the same path.
"""

from __future__ import annotations

import hashlib
import os
import signal
import subprocess
import threading
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import IO, Any

from .channel import DEFAULT_TIMEOUT
from .contract import LogContract
from .journal import ExpectationFailed, HarnessError, Journal, Record
from .logs import Decoder, LogChannel, LogEvent

__all__ = ["DutProcess", "Exit", "LogEvent"]

STOP_TIMEOUT = 5.0
FIRMWARE = "{firmware}"
ADDRESS = "{address}"


def process_capabilities(command: Sequence[str], load: Sequence[str]) -> frozenset[str]:
    """Flashing, if the command or the load arguments take an image."""
    return frozenset({"flash"}) if load or any(FIRMWARE in str(part) for part in command) else frozenset()


def image_identity(image: str | Path, cwd: str | Path | None = None) -> dict[str, Any]:
    """The SHA-256 and size of an image to flash, which tell two builds at the
    same path apart. A relative path is read from `cwd`, as the command that
    flashes it reads it. None if the file can't be read: that is for the
    command to report."""
    path = Path(cwd or ".", image)
    try:
        if path.is_file():  # reading a device or a pipe could wait for ever
            with path.open("rb") as file:
                digest = hashlib.file_digest(file, "sha256").hexdigest()
                return {"sha256": digest, "size": file.tell()}
    except OSError:
        pass
    return {"sha256": None, "size": None}


@dataclass(frozen=True)
class Exit:
    """One end of the DUT's process. `record` is its journal entry."""

    record: Record

    @property
    def code(self) -> int:
        """The exit code, or minus the signal number, as in subprocess."""
        return self.record.attributes["exit_code"]

    @property
    def expected(self) -> bool:
        """Whether the test caused it, with stop() or kill(). An exit that
        wait_for_exit() awaited with a `code` is not marked here."""
        return self.record.attributes["expected"]


def _kill_group(process: subprocess.Popen) -> None:
    """SIGKILL to the process's group: the process and whatever it started."""
    try:
        os.killpg(process.pid, signal.SIGKILL)
    except ProcessLookupError:  # pragma: no cover - the whole group has gone already
        pass


class DutProcess(LogChannel):
    """Starts, stops and kills a DUT process, and records what it writes."""

    can_send = False
    can_receive = True

    _ADAPTER_CAPABILITIES = frozenset({"reset", "power"})

    def __init__(
        self,
        journal: Journal,
        command: Sequence[str | Path],
        *,
        name: str = "dut",
        env: dict[str, str] | None = None,
        cwd: str | Path | None = None,
        log_contract: bool = True,
        decoder: Decoder | None = None,
        capabilities: Iterable[str] = (),
        load: Sequence[str] = (),
        plain_lines: bool = False,
        contract: LogContract | str | Path | None = None,
        violations: str = "fail",
    ):
        super().__init__(
            journal, name, log_contract=log_contract, decoder=decoder, plain_lines=plain_lines,
            contract=contract, violations=violations,
        )  # fmt: skip
        self._declared = frozenset(capabilities)
        self.command = [str(part) for part in command]
        self.load = [str(part) for part in load]
        self._firmware: str | None = None
        self._images: dict[int, str] = {}
        self.env = env
        self.cwd = cwd
        self._process: subprocess.Popen | None = None
        self._run = 0
        self._stopping = False
        self._waiter: threading.Thread | None = None
        self._exits_expected_by_test: set[int] = set()

    def __enter__(self) -> DutProcess:
        return self

    @property
    def running(self) -> bool:
        """Whether the process runs now."""
        return self._process is not None and self._process.poll() is None

    @property
    def capabilities(self) -> frozenset[str]:
        """What the process can do as a DUT adapter, and what it was declared to have."""
        return self._ADAPTER_CAPABILITIES | self._declared | process_capabilities(self.command, self.load)

    def reset(self) -> Record:
        """Stop the process if it runs, then start it again."""
        self._stop_if_running()
        return self.start()

    def power_off(self) -> Exit:
        """Kill the process, as power loss would."""
        return self.kill()

    def power_on(self) -> Record:
        """Start the process, as start() does."""
        return self.start()

    def flash(self, firmware: str | Path, address: int | None = None) -> Record:
        """Choose an image for the next start: the firmware, or with an
        address, an image the `load` arguments place there."""
        if address is None and not any(FIRMWARE in part for part in self.command):
            raise HarnessError(f"{self.name}: its command has no {FIRMWARE} to flash an image into")
        if address is not None and not self.load:
            raise HarnessError(f"{self.name}: it has no load arguments to flash an image at an address")
        attributes: dict[str, Any] = {"firmware": str(firmware)}
        if address is None:
            self._firmware = str(firmware)
        else:
            self._images[address] = str(firmware)
            attributes["address"] = f"{address:#x}"
        attributes.update(image_identity(firmware, self.cwd))
        return self.journal.append("lifecycle", "dut.flashed", channel=self.name, attributes=attributes)

    def _command(self) -> list[str]:
        """The command with the flashed images in it."""
        command = list(self.command)
        if any(FIRMWARE in part for part in command):
            if self._firmware is None:
                raise HarnessError(f"{self.name}: flash() an image before starting it")
            command = [part.replace(FIRMWARE, self._firmware) for part in command]
        for address, image in sorted(self._images.items()):
            command += [
                part.replace(FIRMWARE, image).replace(ADDRESS, f"{address:#x}") for part in self.load
            ]  # fmt: skip
        return command

    def start(self) -> Record:
        """Start the process, with the images that flash() chose. Doesn't wait
        until the DUT is ready: wait for a log event for that."""
        if self.running:
            raise RuntimeError(f"{self.name} is already running")
        command = self._command()
        self._run += 1
        self._stopping = False
        attributes: dict[str, Any] = {"run": self._run, "command": command}

        def launch() -> None:
            self._process = subprocess.Popen(
                command,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                env={**os.environ, **(self.env or {})},
                cwd=self.cwd,
                start_new_session=True,
            )
            attributes["pid"] = self._process.pid

        record = self.journal.append_after(launch, "lifecycle", "dut.started", channel=self.name, attributes=attributes)
        process, run = self._process, self._run
        assert process and process.stdout and process.stderr
        readers = [
            threading.Thread(target=self._read_log, args=(process.stderr,)),
            threading.Thread(target=self._read_stdout, args=(process.stdout,)),
        ]
        for reader in readers:
            reader.start()
        self._waiter = threading.Thread(target=self._wait, args=(process, run, readers), name=f"{self.name}-wait")
        self._waiter.start()
        return record

    def stop(self, timeout: float = STOP_TIMEOUT) -> Exit:
        """Ask the process to stop with SIGTERM, and wait until it has."""
        return self._was_running(self._stop_if_running(timeout))

    def kill(self, timeout: float = STOP_TIMEOUT) -> Exit:
        """Kill the process and its process group with SIGKILL, as a crash or
        power loss would."""
        return self._was_running(self._end(signal.SIGKILL, "fault.dut_killed", timeout))

    def wait_for_exit(self, timeout: float = DEFAULT_TIMEOUT, code: int | None = None) -> Exit:
        """Wait until the current run of the process ends.

        With `code`, the process is expected to exit by itself with that code,
        for example after an invalid configuration. The exit then fails the
        test if the code differs, and does not count as a crash on close().
        """
        run = self._run
        record = self._next(
            "exit",
            f"exit of run {run}",
            lambda r: r.type == "dut.exited" and r.attributes["run"] == run,
            timeout,
        )
        if code is not None:
            what = f"exit with code {code}"
            passed = record.attributes["exit_code"] == code
            self._result(passed, what, record)
            if not passed:
                raise ExpectationFailed(
                    f"{self.name}: expected {what}, but it exited with code {record.attributes['exit_code']}"
                )
            self._exits_expected_by_test.add(run)
        return Exit(record)

    def close(self) -> None:
        """Stop the process if it runs. Fail if it crashed, or its log broke its
        rules. Inconclusive if a gap in the log puts a passed check in doubt."""
        self._stop_if_running()
        if self._waiter:
            self._waiter.join()
        problems = []
        records = [r for r in self.journal.records(self._start) if r.channel == self.name]
        crashes = [
            r for r in records
            if r.type == "dut.exited" and not r.attributes["expected"]
            and r.attributes["run"] not in self._exits_expected_by_test
        ]  # fmt: skip
        if crashes:
            codes = ", ".join(str(r.attributes["exit_code"]) for r in crashes)
            problems.append(f"exited without being asked to, with code {codes}")
        log = self._contract_problem()
        if log:
            problems.append(log)
        if problems:
            raise ExpectationFailed(f"{self.name} " + "; ".join(problems))
        self._look_again()

    def _was_running(self, exit: Exit | None) -> Exit:
        if exit is None:
            raise RuntimeError(f"{self.name} is not running")
        return exit

    def _stop_if_running(self, timeout: float = STOP_TIMEOUT) -> Exit | None:
        return self._end(signal.SIGTERM, "dut.stop_requested", timeout)

    def _end(self, sig: signal.Signals, type: str, timeout: float) -> Exit | None:
        """End the process, if it runs. It is asked only once whether it does:
        it can exit by itself at any time, also between two questions."""
        process = self._process
        if process is None or process.poll() is not None:
            return None

        def send() -> None:
            self._stopping = True
            if sig == signal.SIGKILL:
                _kill_group(process)
            else:
                process.send_signal(sig)

        self.journal.append_after(
            send,
            "lifecycle",
            type,
            channel=self.name,
            direction="outbound",
            attributes={"run": self._run, "signal": sig.name},
        )
        try:
            return self.wait_for_exit(timeout)
        except ExpectationFailed:
            _kill_group(process)
            raise

    def _read_log(self, stream: IO[bytes]) -> None:
        try:
            with stream:
                for line in stream:
                    self._record_line(line.rstrip(b"\r\n"))
        except Exception as error:
            self.journal.fail(error)

    def _read_stdout(self, stream: IO[bytes]) -> None:
        try:
            with stream:
                for line in stream:
                    self.journal.append(
                        "message", "dut.stdout", channel=self.name,
                        direction="inbound", body=line.rstrip(b"\r\n"),
                    )  # fmt: skip
        except Exception as error:
            self.journal.fail(error)

    def _wait(self, process: subprocess.Popen, run: int, readers: list[threading.Thread]) -> None:
        try:
            for reader in readers:
                reader.join()
            exit_code = process.wait()
            self.journal.append(
                "lifecycle",
                "dut.exited",
                channel=self.name,
                attributes={"run": run, "exit_code": exit_code, "expected": self._stopping},
            )
        except Exception as error:
            self.journal.fail(error)
