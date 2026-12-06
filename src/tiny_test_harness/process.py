"""A DUT that runs as a local process, and its structured log.

The process writes one JSON object per line to stderr. Each line becomes a
`log.event` record. A line that is not a JSON object with an "event" field is
recorded as `log.invalid`, and fails the test when the process is closed,
because it breaks the log contract. Lines on stdout are recorded as
`dut.stdout`.

An application that also logs plain text to stderr can be started with
`log_contract=False`. Its JSON events are still `log.event` records, and its
other lines become `log.text` records, which wait_for_line() and log_lines()
check, without failing the test.

Each exit is recorded as `dut.exited`, after every line the process wrote.
An exit that the test did not cause, with stop() or kill(), fails the test
when the process is closed.
"""

from __future__ import annotations

import json
import os
import signal
import subprocess
import threading
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import IO, Any

from .channel import DEFAULT_TIMEOUT, Channel
from .journal import ExpectationFailed, Journal, Record

STOP_TIMEOUT = 5.0


@dataclass(frozen=True)
class LogEvent:
    """One line of the DUT's structured log. `record` is its journal entry."""

    record: Record

    @property
    def event(self) -> str:
        return self.record.attributes["event"]

    @property
    def fields(self) -> dict[str, Any]:
        return self.record.attributes

    def __getitem__(self, key: str) -> Any:
        return self.record.attributes[key]

    def get(self, key: str, default: Any = None) -> Any:
        return self.record.attributes.get(key, default)


@dataclass(frozen=True)
class Exit:
    record: Record

    @property
    def code(self) -> int:
        """The exit code, or minus the signal number, as in subprocess."""
        return self.record.attributes["exit_code"]

    @property
    def expected(self) -> bool:
        return self.record.attributes["expected"]


class DutProcess(Channel):
    """Starts, stops and kills a DUT process, and records what it writes."""

    def __init__(
        self,
        journal: Journal,
        command: Sequence[str | Path],
        *,
        name: str = "dut",
        env: dict[str, str] | None = None,
        cwd: str | Path | None = None,
        log_contract: bool = True,
    ):
        super().__init__(journal, name)
        self.command = [str(part) for part in command]
        self.env = env
        self.cwd = cwd
        self.log_contract = log_contract
        self._process: subprocess.Popen | None = None
        self._run = 0
        self._stopping = False
        self._waiter: threading.Thread | None = None
        self._exits_expected_by_test: set[int] = set()

    def __enter__(self) -> DutProcess:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    @property
    def running(self) -> bool:
        return self._process is not None and self._process.poll() is None

    def start(self) -> Record:
        if self.running:
            raise RuntimeError(f"{self.name} is already running")
        self._run += 1
        self._stopping = False
        attributes: dict[str, Any] = {"run": self._run, "command": self.command}

        def launch() -> None:
            self._process = subprocess.Popen(
                self.command,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                env={**os.environ, **(self.env or {})},
                cwd=self.cwd,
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
        return self._end(signal.SIGTERM, "dut.stop_requested", timeout)

    def kill(self, timeout: float = STOP_TIMEOUT) -> Exit:
        """Kill the process with SIGKILL, as a crash or power loss would."""
        return self._end(signal.SIGKILL, "fault.dut_killed", timeout)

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

    def wait_for_log(self, event: str | None = None, timeout: float = DEFAULT_TIMEOUT, **fields: Any) -> LogEvent:
        """Return the next log event with this name and these field values.

        Like other waits, this skips events that do not match.
        """
        described = " ".join(f"{k}={v!r}" for k, v in fields.items())
        what = f"log event {event or '(any)'}" + (f" with {described}" if fields else "")
        record = self._next(
            "log",
            what,
            lambda r: (
                r.type == "log.event"
                and event in (None, r.attributes["event"])
                and all(r.attributes.get(k) == v for k, v in fields.items())
            ),
            timeout,
        )
        self._result(True, what, record)
        return LogEvent(record)

    def wait_for_line(self, containing: str, timeout: float = DEFAULT_TIMEOUT) -> Record:
        """Return the next plain-text log line that contains this text.

        Plain-text lines are recorded only with log_contract=False. Like other
        waits, this skips lines that do not match.
        """
        what = f"log line containing {containing!r}"
        record = self._next(
            "line",
            what,
            lambda r: r.type == "log.text" and containing in r.attributes["line"],
            timeout,
        )
        self._result(True, what, record)
        return record

    def log_lines(self, containing: str = "") -> list[Record]:
        """Return the plain-text log lines so far that contain this text, without waiting."""
        return [
            r
            for r in self.journal.records(self._start)
            if r.channel == self.name and r.type == "log.text" and containing in r.attributes["line"]
        ]

    def log_events(self, event: str | None = None) -> list[LogEvent]:
        """Return all log events with this name so far, without waiting."""
        return [
            LogEvent(r)
            for r in self.journal.records(self._start)
            if r.channel == self.name and r.type == "log.event" and event in (None, r.attributes["event"])
        ]

    def expect_no_log(self, event: str, duration: float) -> None:
        """Fail if this event is logged before `duration` seconds have passed.

        Events that are already logged and not yet returned by wait_for_log()
        also count.
        """
        self._absent(
            "log",
            f"no log event {event}",
            lambda r: r.type == "log.event" and r.attributes["event"] == event,
            duration,
        )

    def close(self) -> None:
        """Stop the process if it runs. Fail if it broke its contract."""
        if self.running:
            self.stop()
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
        invalid = [r for r in records if r.type == "log.invalid"]
        if invalid:
            lines = "\n".join(f"    {(r.body or b'').decode(errors='replace')}" for r in invalid[:20])
            problems.append(f"wrote {len(invalid)} log lines that break the contract:\n{lines}")
        if problems:
            raise ExpectationFailed(f"{self.name} " + "; ".join(problems))

    def _end(self, sig: signal.Signals, type: str, timeout: float) -> Exit:
        process = self._process
        if process is None or process.poll() is not None:
            raise RuntimeError(f"{self.name} is not running")

        def send() -> None:
            self._stopping = True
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
            process.kill()
            raise

    def _read_log(self, stream: IO[bytes]) -> None:
        try:
            for line in stream:
                line = line.rstrip(b"\r\n")
                try:
                    event = json.loads(line)
                except ValueError:
                    event = None
                if isinstance(event, dict) and isinstance(event.get("event"), str):
                    self.journal.append(
                        "message", "log.event", channel=self.name,
                        direction="inbound", attributes=event,
                    )  # fmt: skip
                elif not self.log_contract:
                    self.journal.append(
                        "message", "log.text", channel=self.name, direction="inbound",
                        attributes={"line": line.decode(errors="replace")},
                    )  # fmt: skip
                else:
                    self.journal.append(
                        "message", "log.invalid", channel=self.name,
                        direction="inbound", body=line,
                    )  # fmt: skip
        except Exception as error:
            self.journal.fail(error)

    def _read_stdout(self, stream: IO[bytes]) -> None:
        try:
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
