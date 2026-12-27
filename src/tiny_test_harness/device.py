"""A DUT behind a replaceable adapter: a board or a simulated one (DEV-4 to DEV-6).

A test controls the DUT through the same methods whatever it runs on:

    dut.flash("build/firmware.elf")
    dut.start()
    dut.log.wait_for_log("net.up")
    dut.power_off()
    dut.power_on()

Two adapters provide them:
- `Board` runs the bench's own tools for each action, such as openocd or
  probe-rs to flash and reset, and uhubctl to switch a USB port's power. Each
  action is recorded as `device.<action>` before its command runs, then as
  `device.<action>_done` with its exit code, duration and output, or as
  `device.<action>_failed`. A tool that fails, or does not finish within its
  time limit, raises HarnessError: the bench failed, so the test proves
  nothing. `device.flash` holds the image's SHA-256 and size.
- `DutProcess` runs the DUT as a local process, such as the application
  built for the host or QEMU. Power off kills it, as power loss would, and
  power on starts it again.

Which adapter a run uses is configuration, not code (`load_dut`): a `[dut]`
table in a TOML file, named by `--tth-dut` or the `TTH_DUT` environment
variable. The pytest plugin then provides a `dut` fixture, and skips a test
marked `@pytest.mark.needs("power")` with a reason when the DUT lacks a
capability it needs.

Capabilities are what the configuration declares, plus what the adapter can
do: `flash`, `reset` and `power` for a board with those commands, and
`reset` and `power` for a process, with `flash` if its command has
`{firmware}` or it has `load` arguments.

A log that isn't JSON, such as a compact form that the firmware writes to
save space, is read by a decoder that the table names, `decoder =
"tools/log.py:decode"` or `"package.module:decode"` (LOG-8). It decodes
whichever channel carries the log. `contract = "log-events.toml"` checks the
events against a log contract (contract.py).
"""

from __future__ import annotations

import contextlib
import importlib
import importlib.util
import json
import os
import subprocess
import time
import tomllib
import warnings
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, NoReturn, Protocol, runtime_checkable

from .channel import Channel
from .contract import LogContract
from .journal import ExpectationFailed, HarnessError, Inconclusive, Journal, Record
from .logs import _PLAIN_LINES_RENAMED, Decoder, LogChannel, _close_after
from .process import ADDRESS, FIRMWARE, DutProcess, image_identity, process_capabilities
from .serial_log import SerialLog

__all__ = ["Adapter", "Board", "Dut", "load_dut", "read_dut_config"]

ACTIONS = ("flash", "reset", "power_on", "power_off", "start", "stop")
ACTION_TIMEOUT = 120.0  # seconds; flashing a large image over SWD takes a while
MAX_OUTPUT = 64 * 1024  # bytes of a tool's output kept in its record
OPEN_TIMEOUT = 5.0  # seconds to wait for a simulated DUT's serial port to appear


@runtime_checkable
class Adapter(Protocol):
    """What a test can do to a DUT, whatever it runs on."""

    name: str

    @property
    def capabilities(self) -> frozenset[str]:
        """What the DUT can do, such as `flash`, `reset` and `power`."""

    def start(self) -> Record:
        """Start the DUT, and return the record of it."""

    def stop(self) -> Any:
        """Stop the DUT."""

    def reset(self) -> Any:
        """Restart the DUT, with its power on."""

    def power_off(self) -> Any:
        """Cut the DUT's power, without a warning to it."""

    def power_on(self) -> Any:
        """Give the DUT its power back."""

    def flash(self, firmware: str | Path, address: int | None = None) -> Any:
        """Write an image to the DUT: the firmware, or data at an address."""

    def close(self) -> None:
        """Release what the adapter holds, at the end of the test."""


class Board(Channel):
    """A DUT on a bench, controlled by running a command for each action.

    `commands` maps an action to its command, a list of arguments. In the
    flash command, `{firmware}` stands for the image's path, and `{address}`
    for where it goes, in hex, for an image flashed at an address. `start` runs the
    `start` command, or else `power_on`, or else `reset`; `stop` runs the
    `stop` command, or else `power_off`. While the test has the power off,
    `start` runs `power_on`, and so does closing the board, so that the next
    test has one.
    """

    can_send = False
    can_receive = False

    def __init__(
        self,
        journal: Journal,
        commands: Mapping[str, Sequence[str | Path]],
        *,
        name: str = "board",
        capabilities: Iterable[str] = (),
        timeout: float = ACTION_TIMEOUT,
        env: Mapping[str, str] | None = None,
        cwd: str | Path | None = None,
    ):
        super().__init__(journal, name)
        unknown = sorted(set(commands) - set(ACTIONS))
        if unknown:
            raise HarnessError(f"{name}: unknown actions {unknown}; known: {', '.join(ACTIONS)}")
        self.commands = {action: [str(part) for part in command] for action, command in commands.items()}
        self.timeout = timeout
        self.env = dict(env or {})
        self.cwd = cwd
        self._declared = frozenset(capabilities)
        self._power_cut = False  # by this object, and not given back

    def __enter__(self) -> Board:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    @property
    def capabilities(self) -> frozenset[str]:
        """What the board can do: `flash` and `reset` with those commands,
        `power` with both power commands, and what it was declared to have."""
        return self._declared | board_capabilities(self.commands)

    def flash(self, firmware: str | Path, address: int | None = None) -> Record:
        """Write an image to the board: the firmware, or data at an address."""
        return self.run("flash", firmware=firmware, address=address)

    def reset(self) -> Record:
        """Run the `reset` command. Returns when the command has finished: wait
        for a log event to know that the firmware runs."""
        return self.run("reset")

    def power_off(self) -> Record:
        """Run the `power_off` command, which cuts the board's power."""
        return self.run("power_off")

    def power_on(self) -> Record:
        """Run the `power_on` command. Returns when the command has finished:
        wait for a log event to know that the firmware runs."""
        return self.run("power_on")

    def start(self) -> Record:
        """Run the `start` command, or else `power_on`, or else `reset`. After
        `power_off`, which `stop` may have run, it is `power_on` that starts the
        board: the other two often need its power, as a debug probe's reset does."""
        order = ("power_on", "start", "reset") if self._power_cut else ("start", "power_on", "reset")
        return self.run(next((a for a in order if a in self.commands), "start"))

    def stop(self) -> Record:
        """Run the `stop` command, or else `power_off`, which gives the firmware
        no warning."""
        return self.run(next((a for a in ("stop", "power_off") if a in self.commands), "stop"))

    def close(self) -> None:
        """Give the board its power back with the `power_on` command, if there is
        one and `power_off` was the last of the two to run. A test that failed
        with the power off would otherwise fail the tests after it."""
        if self._power_cut and "power_on" in self.commands:
            self._power_cut = False  # tried once, also if it fails
            self.power_on()

    def run(self, action: str, *, firmware: str | Path | None = None, address: int | None = None) -> Record:
        """Run an action's command and record it. Returns the `_done` record."""
        command = self.commands.get(action)
        if command is None:
            raise HarnessError(f"{self.name} has no {action} command")
        if address is not None and not any(ADDRESS in part for part in command):
            raise HarnessError(f"{self.name}: its {action} command has no {ADDRESS} to flash at an address")
        if address is None and action == "flash" and any(ADDRESS in part for part in command):
            raise HarnessError(f"{self.name}: its flash command has {ADDRESS}, so flash() needs an address")
        attributes: dict[str, Any] = {}
        if firmware is not None:
            command = [part.replace(FIRMWARE, str(firmware)) for part in command]
            attributes["firmware"] = str(firmware)
            attributes.update(image_identity(firmware, self.cwd))
        if address is not None:
            command = [part.replace(ADDRESS, f"{address:#x}") for part in command]
            attributes["address"] = f"{address:#x}"
        attributes = {"command": command, **attributes}
        requested = self.journal.append(
            "lifecycle", f"device.{action}", channel=self.name, direction="outbound", attributes=attributes
        )
        if action in ("power_off", "power_on"):
            self._power_cut = action == "power_off"  # also if it fails: the power may be off
        began = time.monotonic()
        try:
            completed = subprocess.run(
                command,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                env={**os.environ, **self.env},
                cwd=self.cwd,
                timeout=self.timeout,
                check=False,
            )
        except subprocess.TimeoutExpired as error:
            self._failed(action, requested, began, error.output, reason=f"did not finish within {self.timeout:g} s")
        except OSError as error:
            self._failed(action, requested, began, b"", reason=f"could not run {command[0]}: {error}")
        if completed.returncode != 0:
            self._failed(
                action, requested, began, completed.stdout,
                reason=f"exited with code {completed.returncode}", exit_code=completed.returncode,
            )  # fmt: skip
        return self.journal.append(
            "lifecycle",
            f"device.{action}_done",
            channel=self.name,
            attributes={"exit_code": 0, "duration": round(time.monotonic() - began, 3)},
            body=_shorten(completed.stdout),
            related_to=requested.seq,
        )

    def _failed(
        self, action: str, requested: Record, began: float, output: bytes | None, **attributes: Any
    ) -> NoReturn:
        attributes["duration"] = round(time.monotonic() - began, 3)
        self.journal.append(
            "lifecycle",
            f"device.{action}_failed",
            channel=self.name,
            attributes=attributes,
            body=_shorten(output or b""),
            related_to=requested.seq,
        )
        tail = (output or b"").decode(errors="replace").strip()[-500:]
        raise HarnessError(f"{self.name}: {action} {attributes['reason']}" + (f"\n{tail}" if tail else ""))


def board_capabilities(commands: Mapping[str, Any]) -> set[str]:
    """What a board's commands let it do."""
    derived = {action for action in ("flash", "reset") if action in commands}
    if {"power_on", "power_off"} <= commands.keys():
        derived.add("power")
    return derived


def _shorten(output: bytes) -> bytes:
    return output if len(output) <= MAX_OUTPUT else output[: MAX_OUTPUT // 2] + b"\n...\n" + output[-MAX_OUTPUT // 2 :]


@dataclass
class Dut:
    """The configured DUT: its adapter, and the serial port its log comes on,
    if it has one."""

    adapter: Adapter
    serial: SerialLog | None = None
    open_timeout: float = OPEN_TIMEOUT
    id: str | None = None
    """What records name the DUT by (Journal.set_dut): set from when the
    DUT is built until it is closed. None: the adapter's name."""
    _closed: bool = field(default=False, repr=False)

    def __post_init__(self) -> None:
        self.id = self.id or self.adapter.name
        self._journal().set_dut(self.id)

    def _journal(self) -> Journal:
        journal = getattr(self.adapter, "journal", None)
        if not isinstance(journal, Journal):
            raise HarnessError(f"{self.adapter.name}: an adapter needs a journal")
        return journal

    def __enter__(self) -> Dut:
        return self

    def __exit__(self, exc_type: type[BaseException] | None, *_: object) -> None:
        _close_after(self, exc_type)

    @property
    def name(self) -> str:
        """The adapter's name, which is also its channel's in the records."""
        return self.adapter.name

    @property
    def capabilities(self) -> frozenset[str]:
        """What the adapter can do, and `serial` if there is a serial port. A
        test marked `needs` is skipped if one it names is missing."""
        return self.adapter.capabilities | ({"serial"} if self.serial else set())

    @property
    def log(self) -> LogChannel:
        """Where the DUT's log arrives: its serial port, or a process's stderr."""
        if self.serial is not None:
            return self.serial
        if isinstance(self.adapter, LogChannel):
            return self.adapter
        raise HarnessError(f"{self.name} has no log: configure [dut.serial]")

    def start(self) -> Record:
        """Start the DUT, with its serial port open. A port that is there already
        is opened first, so that the DUT's first lines are not lost. If the DUT was
        running, what it logs until the start restarts it is recorded too. A port
        that appears only once the DUT runs, such as a simulated DUT's, is opened
        after the start, and that is retried for `open_timeout` seconds."""
        if self.serial is not None and not self.serial.is_open:
            with contextlib.suppress(HarnessError):  # not there yet
                self.serial.open()
        record = self.adapter.start()
        if self.serial is not None and not self.serial.is_open:
            deadline = time.monotonic() + self.open_timeout
            while True:
                try:
                    self.serial.open()
                    break
                except HarnessError:
                    if time.monotonic() >= deadline:
                        raise
                    time.sleep(0.05)
        return record

    def stop(self) -> Any:
        """Stop the DUT. A process is asked to stop, and can clean up. A board
        runs its `stop` command, or else loses its power. The serial port
        stays open."""
        return self.adapter.stop()

    def reset(self) -> Any:
        """Restart the DUT. A board runs its `reset` command. A process is
        stopped with stop(), so unlike a board it can clean up first."""
        return self.adapter.reset()

    def power_off(self) -> Any:
        """Cut the DUT's power, without a warning to it. A process is killed,
        with all that it started, and must be running. What it wrote to a file
        is kept, though a board may lose what it had not yet stored."""
        return self.adapter.power_off()

    def power_on(self) -> Any:
        """Give the DUT its power back. A process is started, and must not be
        running. Doesn't wait until the DUT is ready, or open its serial port:
        start() does the latter."""
        return self.adapter.power_on()

    def flash(self, firmware: str | Path, address: int | None = None) -> Any:
        """Write an image to the DUT: the firmware, or data at an address. A
        board is written now. A process gets the image at its next start."""
        return self.adapter.flash(firmware, address)

    def close(self) -> None:
        """Close the adapter, then the serial port. A board that the test left
        without power gets it back. Raises the first problem
        either reports, after closing both; an inconclusive result only if
        there is no other."""
        if self._closed:
            return
        self._closed = True
        problems: list[BaseException] = []
        for part in (self.adapter, self.serial):
            if part is None:
                continue
            try:
                part.close()
            except (ExpectationFailed, HarnessError, Inconclusive) as error:
                problems.append(error)
        self._journal().set_dut(None)
        if problems:
            raise min(problems, key=lambda problem: isinstance(problem, Inconclusive))


def read_dut_config(path: str | Path) -> dict[str, Any]:
    """The `[dut]` table of a TOML file, with `base` set to the file's folder,
    which relative paths in it are read from."""
    path = Path(path)
    try:
        with path.open("rb") as file:
            document = tomllib.load(file)
    except (OSError, tomllib.TOMLDecodeError) as error:
        raise HarnessError(f"could not read the DUT configuration {path}: {error}") from error
    config = document.get("dut")
    if not isinstance(config, dict):
        raise HarnessError(f"{path} has no [dut] table")
    return {**config, "base": str(path.parent.resolve())}


def dut_config_metadata(config: Mapping[str, Any]) -> dict[str, Any]:
    """What a run's metadata says of its `[dut]` table (REC-4): the table as
    written, except that `env` is only the variables' names, as their values
    are where a password is most likely to be. The file's folder is left out,
    as it often holds a user's name."""
    stored = {key: value for key, value in config.items() if key != "base"}
    if "env" in stored:
        stored["env"] = sorted(stored["env"]) if isinstance(stored["env"], Mapping) else None
    # TOML has dates and times, which JSON doesn't.
    return json.loads(json.dumps(stored, default=str))


def dut_capabilities(config: Mapping[str, Any]) -> frozenset[str]:
    """What the configured DUT can do, without starting anything."""
    declared = frozenset(config.get("capabilities", ()))
    kind = config.get("kind")
    if kind == "board":
        derived = board_capabilities(config.get("commands", {}))
    elif kind == "process":
        derived = set(
            DutProcess._ADAPTER_CAPABILITIES | process_capabilities(config.get("command", ()), config.get("load", ()))
        )
    else:
        raise HarnessError(f"DUT kind must be 'board' or 'process', not {kind!r}")
    return declared | derived | ({"serial"} if "serial" in config else set())


def load_decoder(spec: str, base: str | Path = ".") -> Decoder:
    """The decoder a `[dut]` table names (LOG-8): `"file.py:function"`, with
    the file read from `base`, the table's folder, or
    `"package.module:function"`, imported. The function takes one log line,
    without its line ending, and returns an event or None (logs.Decoder).
    A name that doesn't lead to a function raises HarnessError."""
    where, _, name = str(spec).rpartition(":")
    if not where or not name:
        raise HarnessError(f"decoder {spec!r}: expected 'file.py:function' or 'module:function'")
    try:
        if where.endswith(".py"):
            path = Path(base, where)
            module_spec = importlib.util.spec_from_file_location(path.stem, path)
            if module_spec is None or module_spec.loader is None:
                raise ImportError(f"{path} is not a Python file")
            module = importlib.util.module_from_spec(module_spec)
            module_spec.loader.exec_module(module)
        else:
            module = importlib.import_module(where)
    except (ImportError, OSError, SyntaxError) as error:
        raise HarnessError(f"decoder {spec!r}: could not load {where}: {error}") from error
    function = getattr(module, name, None)
    if not callable(function):
        raise HarnessError(f"decoder {spec!r}: {where} has no function {name}")
    return function


def load_dut(journal: Journal, config: Mapping[str, Any]) -> Dut:
    """Build the DUT that a `[dut]` table describes. Nothing starts yet.

        [dut]
        kind = "board"                    # or "process"
        name = "nucleo"                   # optional: its channel's name
        id = "SN-0001"                    # optional: names it in records (default: name)
        capabilities = ["ethernet"]       # what the adapter can't know

        [dut.commands]                    # board: one command per action
        flash = ["probe-rs", "download", "--chip", "STM32C5A3ZGT6", "{firmware}"]
        reset = ["probe-rs", "reset", "--chip", "STM32C5A3ZGT6"]
        start = ["probe-rs", "reset", "--chip", "STM32C5A3ZGT6"]

        [dut.serial]                      # optional: where its log comes
        port = "/dev/ttyACM0"
        baudrate = 115200

    A process has `command` instead of `commands`, and optional `env` and
    `load` (process.py: flashing a process). With
    `[dut.serial]`, its stderr is not read as a log. These apply to
    whichever channel carries the log (logs.py):

        decoder = "tools/log.py:decode"   # load_decoder
        plain_lines = true                # lines that aren't events don't fail
        contract = "log-events.toml"      # read from the table's folder
        violations = "record"             # default: "fail"
    """
    dut_capabilities(config)  # checks the kind
    base = Path(config.get("base", "."))
    name = config.get("name", "dut")
    declared = config.get("capabilities", ())
    plain_lines = bool(config.get("plain_lines", False))
    if not config.get("log_contract", True):
        warnings.warn(_PLAIN_LINES_RENAMED, DeprecationWarning, stacklevel=2)
        plain_lines = True
    contract = LogContract.load(base / config["contract"]) if "contract" in config else None
    violations = str(config.get("violations", "fail"))
    decoder = load_decoder(config["decoder"], base) if "decoder" in config else None
    serial_config = config.get("serial")
    env = {str(k): str(v) for k, v in config.get("env", {}).items()}
    adapter: Adapter
    if config["kind"] == "board":
        adapter = Board(
            journal, config.get("commands", {}), name=name, capabilities=declared,
            timeout=float(config.get("timeout", ACTION_TIMEOUT)), env=env, cwd=base,
        )  # fmt: skip
    else:
        if "command" not in config:
            raise HarnessError("a process DUT needs a command")
        adapter = DutProcess(
            journal, config["command"], name=name, env=env, cwd=base,
            plain_lines=plain_lines or serial_config is not None, capabilities=declared, load=config.get("load", ()),
            decoder=decoder if serial_config is None else None,
            contract=contract if serial_config is None else None, violations=violations,
        )  # fmt: skip
    serial = None
    if serial_config is not None:
        serial = SerialLog(
            journal,
            str(serial_config["port"]),
            name=serial_config.get("name", "serial"),
            baudrate=int(serial_config.get("baudrate", 115200)),
            plain_lines=plain_lines,
            contract=contract,
            violations=violations,
            decoder=decoder,
        )
    dut_id = str(config["id"]) if "id" in config else None
    return Dut(adapter, serial, open_timeout=float(config.get("open_timeout", OPEN_TIMEOUT)), id=dut_id)
