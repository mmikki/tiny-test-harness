"""Tests of the DUT adapters (DEV-4 to DEV-6): a board controlled by commands,
whose tools are small Python scripts here, and a process; their configuration;
and the pytest plugin's `needs` marker and `dut` fixture."""

from __future__ import annotations

import hashlib
import json
import sqlite3
import sys
import textwrap
import time
from contextlib import closing
from pathlib import Path

import pytest

from tiny_test_harness import (
    Adapter,
    Board,
    Dut,
    DutProcess,
    ExpectationFailed,
    HarnessError,
    load_dut,
    read_dut_config,
)
from tiny_test_harness.device import MAX_OUTPUT, dut_capabilities, dut_config_metadata, load_decoder
from tiny_test_harness.tcp_proxy import reserve

PY = sys.executable


def tool(code: str) -> list[str]:
    """A command that runs `code`, as a bench tool would run."""
    return [PY, "-c", textwrap.dedent(code)]


@pytest.fixture
def start(journal) -> int:
    """The run's journal is shared by every test: where this test's records begin."""
    return journal.last_seq


def types(journal, channel: str, after: int) -> list[str]:
    return [r.type for r in journal.records(after) if r.channel == channel and r.kind != "result"]


def test_a_board_runs_each_action_and_records_it(journal, start, tmp_path):
    actions = tmp_path / "actions"
    record = f"open({str(actions)!r}, 'a').write(' '.join(__import__('sys').argv[1:]) + '\\n'); print('ok')"
    commands = {
        "flash": tool(record) + ["flash", "{firmware}"],
        "reset": tool(record) + ["reset"],
        "power_on": tool(record) + ["on"],
        "power_off": tool(record) + ["off"],
    }
    with Board(journal, commands, name="nucleo", capabilities=["ethernet"]) as board:
        assert isinstance(board, Adapter)
        assert board.capabilities == {"ethernet", "flash", "reset", "power"}
        done = board.flash(tmp_path / "fw.elf")
        board.reset()
        board.stop()
        board.start()

    assert actions.read_text().split("\n")[:-1] == [f"flash {tmp_path / 'fw.elf'}", "reset", "off", "on"]
    assert types(journal, "nucleo", start) == [
        "device.flash", "device.flash_done", "device.reset", "device.reset_done",
        "device.power_off", "device.power_off_done", "device.power_on", "device.power_on_done",
    ]  # fmt: skip
    requested = journal.records()[done.related_to - 1]
    assert requested.type == "device.flash"
    assert requested.direction == "outbound"
    assert requested.attributes["firmware"] == str(tmp_path / "fw.elf")
    assert requested.attributes["command"][-1] == str(tmp_path / "fw.elf")
    assert done.attributes["exit_code"] == 0
    assert done.attributes["duration"] >= 0
    assert done.body.strip() == b"ok"


def test_start_and_stop_use_the_commands_there_are(journal):
    ok = tool("pass")
    board = Board(journal, {"reset": ok})
    assert board.capabilities == {"reset"}
    assert board.start().type == "device.reset_done"
    with pytest.raises(HarnessError, match="board has no stop command"):
        board.stop()
    with pytest.raises(HarnessError, match="board has no flash command"):
        board.flash("fw.elf")

    board = Board(journal, {"start": ok, "stop": ok, "power_on": ok, "power_off": ok}, name="both")
    assert board.start().type == "device.start_done"
    assert board.stop().type == "device.stop_done"


def test_a_board_gets_its_power_back_when_it_is_closed(journal, tmp_path):
    """A test that fails with the power off must not leave the board off for the
    tests after it."""
    power = tmp_path / "power"
    commands = {
        "reset": ["true"],
        "power_on": tool(f"open({str(power)!r}, 'w').write('on')"),
        "power_off": tool(f"open({str(power)!r}, 'w').write('off')"),
    }
    with pytest.raises(ZeroDivisionError), Dut(Board(journal, commands)) as dut:
        dut.power_off()
        assert power.read_text() == "off"
        raise ZeroDivisionError
    assert power.read_text() == "on"
    with Board(journal, commands) as board:
        board.stop()  # without a stop command, this cuts the power too
    assert power.read_text() == "on"

    after = journal.last_seq
    with Board(journal, commands) as board:
        board.power_off()
        board.power_on()
        board.reset()
    with Board(journal, {"power_off": ["true"]}) as board:
        board.power_off()  # and there is no command to give it back
    done = [t for t in types(journal, "board", after) if t.endswith("_done")]
    assert done == ["device.power_off_done", "device.power_on_done", "device.reset_done", "device.power_off_done"]


def test_starting_a_board_without_power_turns_it_on(journal, start):
    """A debug probe can't reset a board that has no power. Without a `stop`
    command, stopping a board cuts its power."""
    with Board(journal, {"start": ["true"], "power_on": ["true"], "power_off": ["true"]}) as board:
        board.start()
        board.stop()
        board.start()
        board.start()  # it has its power again
    done = [t.removesuffix("_done") for t in types(journal, "board", start) if t.endswith("_done")]
    assert done == ["device.start", "device.power_off", "device.power_on", "device.start"]
    with Board(journal, {"start": ["true"], "power_off": ["true"]}) as board:
        board.stop()
        assert board.start().type == "device.start_done"  # no power_on: its start may do that


def test_a_board_whose_power_does_not_come_back_is_a_harness_error(journal):
    # Also when cutting the power failed: the board may be off all the same.
    board = Board(journal, {"power_off": tool("raise SystemExit(1)"), "power_on": tool("raise SystemExit(2)")})
    with pytest.raises(HarnessError, match="power_off exited with code 1"):
        board.power_off()
    with pytest.raises(HarnessError, match="power_on exited with code 2"):
        board.close()
    board.close()  # tried once


def test_a_tool_that_fails_is_a_harness_error_with_its_output(journal):
    board = Board(journal, {"reset": tool("print('no probe found'); raise SystemExit(3)")})
    with pytest.raises(HarnessError, match="board: reset exited with code 3\nno probe found"):
        board.reset()
    failed = journal.records()[-1]
    assert failed.type == "device.reset_failed"
    assert failed.attributes["exit_code"] == 3
    assert failed.attributes["reason"] == "exited with code 3"
    assert failed.body.strip() == b"no probe found"
    assert journal.records()[failed.related_to - 1].type == "device.reset"


def test_a_tool_that_hangs_or_is_missing_is_a_harness_error(journal, tmp_path):
    board = Board(
        journal,
        {"reset": tool("import time; print('waiting', flush=True); time.sleep(30)"), "flash": [str(tmp_path / "none")]},
        timeout=0.5,
    )
    with pytest.raises(HarnessError, match="reset did not finish within 0.5 s"):
        board.reset()
    assert journal.records()[-1].type == "device.reset_failed"
    with pytest.raises(HarnessError, match="could not run"):
        board.flash("fw.elf")
    assert journal.records()[-1].type == "device.flash_failed"


def test_unknown_actions_are_refused_and_long_output_is_shortened(journal):
    with pytest.raises(HarnessError, match=r"unknown actions \['erase'\]"):
        Board(journal, {"erase": ["true"]})
    board = Board(journal, {"reset": tool(f"print('x' * {MAX_OUTPUT * 2})")})
    done = board.reset()
    assert len(done.body) < MAX_OUTPUT + 10
    assert b"\n...\n" in done.body


def test_a_process_is_an_adapter_whose_power_is_kill_and_start(journal, start, tmp_path):
    script = tmp_path / "dut.py"
    script.write_text(
        "import json, sys, time\nprint(json.dumps({'event': 'boot'}), file=sys.stderr, flush=True)\ntime.sleep(30)\n"
    )
    with DutProcess(journal, [PY, script], capabilities=["tpm"]) as dut:
        assert isinstance(dut, Adapter)
        assert dut.capabilities == {"reset", "power", "tpm"}
        dut.reset()  # not running: just starts
        dut.wait_for_log("boot")
        dut.reset()
        dut.wait_for_log("boot")
        dut.power_off()
        dut.power_on()
        dut.wait_for_log("boot")
        with pytest.raises(HarnessError, match=r"its command has no \{firmware\}"):
            dut.flash("fw.elf")
    lifecycle = [t for t in types(journal, "dut", start) if t.startswith(("dut.", "fault."))]
    assert lifecycle == [
        "dut.started", "dut.stop_requested", "dut.exited", "dut.started",
        "fault.dut_killed", "dut.exited", "dut.started", "dut.stop_requested", "dut.exited",
    ]  # fmt: skip


ARGV_DUT = """\
import json, sys, time
print(json.dumps({"event": "boot", "argv": sys.argv[1:]}), file=sys.stderr, flush=True)
time.sleep(30)
"""


def test_flashing_a_process_chooses_the_images_it_starts_with(journal, tmp_path, start):
    """As QEMU takes its kernel, and data images at an address."""
    script = tmp_path / "argv_dut.py"
    script.write_text(ARGV_DUT)
    load = ["-device", "loader,file={firmware},addr={address}"]
    with DutProcess(journal, [PY, script, "-kernel", "{firmware}"], name="qemu", load=load) as dut:
        assert "flash" in dut.capabilities
        with pytest.raises(HarnessError, match="flash\\(\\) an image before starting it"):
            dut.start()
        dut.flash("fw.elf")
        dut.flash("settings.bin", address=0x20300000)
        dut.flash("token.bin", address=0x20380000)
        dut.flash("settings2.bin", address=0x20300000)  # replaces the first
        dut.start()
        assert dut.wait_for_log("boot")["argv"] == [
            "-kernel", "fw.elf",
            "-device", "loader,file=settings2.bin,addr=0x20300000",
            "-device", "loader,file=token.bin,addr=0x20380000",
        ]  # fmt: skip
        dut.reset()  # the images stay
        assert dut.wait_for_log("boot")["argv"][1] == "fw.elf"
    flashed = [r for r in journal.records(start) if r.type == "dut.flashed"]
    assert [r.attributes for r in flashed][:2] == [
        {"firmware": "fw.elf", "sha256": None, "size": None},  # there is no such file
        {"firmware": "settings.bin", "address": "0x20300000", "sha256": None, "size": None},
    ]

    plain = DutProcess(journal, [PY, script, "{firmware}"])
    with pytest.raises(HarnessError, match="no load arguments"):
        plain.flash("data.bin", address=0x1000)


def test_a_board_flashes_at_an_address_only_if_its_command_takes_one(journal, tmp_path):
    board = Board(journal, {"flash": tool("print(__import__('sys').argv[1:])") + ["{firmware}", "{address}"]})
    done = board.flash("settings.bin", address=0x08100000)
    assert done.body.strip() == b"['settings.bin', '0x8100000']"
    assert journal.records()[done.related_to - 1].attributes["address"] == "0x8100000"

    board = Board(journal, {"flash": tool("pass") + ["{firmware}"]})
    with pytest.raises(HarnessError, match=r"has no \{address\}"):
        board.flash("settings.bin", address=0x08100000)


def test_a_board_whose_flash_command_takes_an_address_needs_one(journal):
    """Without this, the flashing tool gets the text `{address}`."""
    board = Board(journal, {"flash": tool("pass") + ["{firmware}", "{address}"]})
    start = journal.last_seq
    with pytest.raises(HarnessError, match=r"has \{address\}, so flash\(\) needs an address"):
        board.flash("fw.bin")
    assert not [r for r in journal.records(start) if r.type.startswith("device.flash")]  # the tool wasn't run
    board.flash("fw.bin", address=0)  # an address too


WRAPPER_DUT = """\
import json, subprocess, sys, time
child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])  # inherits stderr
print(json.dumps({"event": "boot", "child": child.pid}), file=sys.stderr, flush=True)
time.sleep(60)
"""


def test_flashing_records_which_build_it_was(journal, tmp_path, monkeypatch):
    """Two builds at one path differ in their hash (REC-4). A relative path is
    read from the DUT's folder, as its command reads it."""
    folder = tmp_path / "bench"
    folder.mkdir()
    monkeypatch.chdir(tmp_path)
    (tmp_path / "fw.elf").write_bytes(b"not this one")
    board = Board(journal, {"flash": tool("pass") + ["{firmware}"]}, cwd=folder)
    process = DutProcess(journal, [PY, "{firmware}"], cwd=folder)
    for build in (b"first build", b"second"):
        (folder / "fw.elf").write_bytes(build)
        expected = {"sha256": hashlib.sha256(build).hexdigest(), "size": len(build)}
        done = board.flash("fw.elf")
        requested = journal.records()[done.related_to - 1]
        for record in (requested, process.flash("fw.elf")):
            assert {k: record.attributes[k] for k in expected} == expected

    # Not a file, or one that can't be read: the tool says so, if it matters.
    (folder / "loop").symlink_to("loop")
    for image in (folder, "loop"):
        assert process.flash(image).attributes["sha256"] is None

    def refuse(*_args, **_kwargs):
        raise PermissionError("no")

    with monkeypatch.context() as patch:
        patch.setattr(Path, "open", refuse)
        assert process.flash("fw.elf").attributes["size"] is None


def test_power_off_kills_what_a_wrapper_started_too(journal, tmp_path):
    """As QEMU under a wrapper script: a child that holds the log open must
    not outlive power off, or its exit never comes."""
    script = tmp_path / "wrapper.py"
    script.write_text(WRAPPER_DUT)
    with DutProcess(journal, [PY, script]) as dut:
        dut.start()
        child = dut.wait_for_log("boot")["child"]
        assert dut.power_off().code == -9
        deadline = time.monotonic() + 5
        while Path(f"/proc/{child}").exists() and time.monotonic() < deadline:
            time.sleep(0.05)
        assert not Path(f"/proc/{child}").exists()


def write_config(tmp_path: Path, text: str) -> Path:
    path = tmp_path / "dut.toml"
    path.write_text(textwrap.dedent(text))
    return path


def test_a_board_configuration(journal, tmp_path):
    (tmp_path / "tools").mkdir()
    (tmp_path / "tools" / "reset.py").write_text("import os; print(os.environ['PROBE'])")
    path = write_config(
        tmp_path,
        f"""
        [dut]
        kind = "board"
        name = "nucleo"
        capabilities = ["ethernet"]
        timeout = 10
        env = {{ PROBE = "stlink" }}

        [dut.commands]
        reset = ["{PY}", "tools/reset.py"]
        power_on = ["true"]
        power_off = ["true"]
        """,
    )
    config = read_dut_config(path)
    assert config["base"] == str(tmp_path.resolve())
    assert dut_capabilities(config) == {"ethernet", "reset", "power"}
    with load_dut(journal, config) as dut:
        assert isinstance(dut.adapter, Board)
        assert dut.name == dut.id == "nucleo"
        assert journal.dut_id == "nucleo"
        assert dut.capabilities == {"ethernet", "reset", "power"}
        assert dut.reset().body.strip() == b"stlink"  # relative to the file's folder, with its env
        dut.power_off()
        dut.power_on()
        with pytest.raises(HarnessError, match="nucleo has no log"):
            _ = dut.log
        with pytest.raises(HarnessError, match="no flash command"):
            dut.flash("fw.elf")
    dut.close()  # a second close does nothing
    assert journal.dut_id is None


UART_DUT = """\
import json, socket, sys, time
time.sleep(0.3)  # the port appears only after a while, as QEMU's does
server = socket.create_server(("127.0.0.1", int(sys.argv[1])))
connection, _ = server.accept()
print("qemu: a line on stderr that is not the log", file=sys.stderr, flush=True)
connection.sendall(json.dumps({"event": "boot", "board": sys.argv[2]}).encode() + b"\\r\\n")
connection.recv(1)
"""


def test_records_name_the_configured_dut_until_it_is_closed(journal):
    config = {"kind": "board", "id": "SN-0001", "commands": {"reset": ["true"]}}
    with load_dut(journal, config) as dut:
        done = dut.reset()
        with pytest.raises(HarnessError, match="one DUT at a time"):
            load_dut(journal, {"kind": "board", "id": "SN-0002"})
    after = journal.append("lifecycle", "test.note")
    assert done.dut_id == "SN-0001" and journal.records()[done.related_to - 1].dut_id == "SN-0001"
    assert after.dut_id is None and journal.dut_id is None


def test_an_adapter_without_a_journal_is_refused():
    class Bare:
        name = "bare"

    with pytest.raises(HarnessError, match="an adapter needs a journal"):
        Dut(Bare())  # type: ignore[arg-type]


@pytest.fixture
def port():
    """A port for a simulated board's UART, kept for it until the test ends."""
    with reserve() as reserved:
        yield reserved.getsockname()[1]


def test_a_simulated_board_logs_on_its_serial_port(journal, start, tmp_path, port):
    """The same test steps as on a board, with a process that serves its UART
    on a TCP port, as QEMU does."""
    (tmp_path / "uart_dut.py").write_text(UART_DUT)
    path = write_config(
        tmp_path,
        f"""
        [dut]
        kind = "process"
        command = ["{PY}", "uart_dut.py", "{port}", "mps2-an386"]
        capabilities = ["ethernet"]

        [dut.serial]
        port = "socket://127.0.0.1:{port}"
        name = "uart"
        """,
    )
    config = read_dut_config(path)
    assert dut_capabilities(config) == {"ethernet", "reset", "power", "serial"}
    assert "flash" in dut_capabilities({**config, "load": ["-device", "loader,file={firmware}"]})
    with load_dut(journal, config) as dut:
        assert dut.capabilities == {"ethernet", "reset", "power", "serial"}
        dut.start()
        assert dut.log.wait_for_log("boot")["board"] == "mps2-an386"
        dut.stop()
    assert "serial.opened" in types(journal, "uart", start)


def test_a_simulated_board_whose_port_never_appears(journal, tmp_path, port):
    path = write_config(
        tmp_path,
        f"""
        [dut]
        kind = "process"
        command = ["{PY}", "-c", "import time; time.sleep(30)"]
        open_timeout = 0.3

        [dut.serial]
        port = "socket://127.0.0.1:{port}"
        """,
    )
    with load_dut(journal, read_dut_config(path)) as dut, pytest.raises(HarnessError, match="could not open"):
        dut.start()


def test_closing_reports_the_first_problem_after_closing_both(journal, tmp_path):
    dut = Dut(DutProcess(journal, [PY, "-c", "print('not json', file=__import__('sys').stderr)"]))
    assert dut.log is dut.adapter
    dut.start()
    dut.adapter.wait_for_exit()
    with pytest.raises(ExpectationFailed, match="exited without being asked to"):
        dut.close()


@pytest.mark.parametrize(
    ("text", "message"),
    [
        ("[other]\n", "has no \\[dut\\] table"),
        ("[dut\n", "could not read"),
        ('[dut]\nkind = "phone"\n', "must be 'board' or 'process'"),
    ],
)
def test_bad_configurations(tmp_path, text, message):
    path = write_config(tmp_path, text)
    with pytest.raises(HarnessError, match=message):
        dut_capabilities(read_dut_config(path))


def test_a_process_needs_a_command_and_a_missing_file_is_reported(journal, tmp_path):
    with pytest.raises(HarnessError, match="needs a command"):
        load_dut(journal, {"kind": "process"})
    with pytest.raises(HarnessError, match="could not read"):
        read_dut_config(tmp_path / "missing.toml")


# --- A decoder named in the table (LOG-8) ----------------------------------------

COMPACT = """\
def decode(line):
    # "~I conn.state 3": a firmware's compact log
    if not line.startswith(b"~I "):
        return None
    name, *values = line[3:].decode().split()
    return {"event": name, "values": [int(v) for v in values]}
"""

COMPACT_UART = """\
import socket, sys
server = socket.create_server(("127.0.0.1", int(sys.argv[1])))
connection, _ = server.accept()
connection.sendall(b"boot banner\\r\\n~I conn.state 3\\r\\n")
connection.recv(1)
"""


def test_a_decoder_named_in_the_table_reads_a_boards_serial_log(journal, tmp_path, port):
    """A board's compact log, decoded on its serial port: the decoder's file
    is read from the table's folder."""
    (tmp_path / "tools").mkdir()
    (tmp_path / "tools" / "log.py").write_text(COMPACT)
    (tmp_path / "uart_dut.py").write_text(COMPACT_UART)
    path = write_config(
        tmp_path,
        f"""
        [dut]
        kind = "process"
        command = ["{PY}", "uart_dut.py", "{port}"]
        decoder = "tools/log.py:decode"
        plain_lines = true

        [dut.serial]
        port = "socket://127.0.0.1:{port}"
        """,
    )
    with load_dut(journal, read_dut_config(path)) as dut:
        dut.start()
        assert dut.log.wait_for_log("conn.state")["values"] == [3]
        assert dut.log.wait_for_line("banner").attributes["line"] == "boot banner"
        dut.stop()


def test_a_decoder_reads_a_process_log_and_can_be_a_module(journal, tmp_path):
    # The process waits to be stopped: its stdin is /dev/null, so it can't wait on that.
    code = "import sys, time; print('~I boot 1', file=sys.stderr, flush=True); time.sleep(60)"
    (tmp_path / "log.py").write_text(COMPACT)
    config = {"kind": "process", "command": [PY, "-c", code], "decoder": "log.py:decode", "base": str(tmp_path)}
    with load_dut(journal, config) as dut:
        dut.start()
        assert dut.log.wait_for_log("boot")["values"] == [1]
        dut.stop()
    assert load_decoder("tiny_test_harness.logs:json_event")(b'{"event": "boot"}') == {"event": "boot"}


@pytest.mark.parametrize(
    ("spec", "message"),
    [
        ("log.py", "expected 'file.py:function'"),
        ("log.py:", "expected 'file.py:function'"),
        ("missing.py:decode", "could not load missing.py"),
        ("broken.py:decode", "could not load broken.py"),
        ("no_such_module_here:decode", "could not load no_such_module_here"),
        ("log.py:encode", "log.py has no function encode"),
        ("log.py:VALUE", "log.py has no function VALUE"),
    ],
)
def test_a_decoder_that_cant_be_loaded_is_a_harness_error(journal, tmp_path, spec, message):
    (tmp_path / "log.py").write_text(COMPACT + "VALUE = 3\n")
    (tmp_path / "broken.py").write_text("def decode(:\n")
    config = {"kind": "board", "decoder": spec, "base": str(tmp_path)}
    with pytest.raises(HarnessError, match=message):
        load_dut(journal, config)
    assert journal.dut_id is None


PLUGIN_TESTS = """
import pytest

@pytest.mark.needs("power")
def test_power(dut):
    dut.power_off()
    dut.power_on()

@pytest.mark.needs("flash", "tpm")
def test_flash(dut):
    pass

def test_any(dut):
    assert "reset" in dut.capabilities
"""


def test_the_plugin_skips_what_the_dut_cannot_do(pytester, monkeypatch, tmp_path):
    monkeypatch.setenv("TTH_JOURNAL", str(tmp_path / "run.db"))
    monkeypatch.delenv("TTH_DUT", raising=False)
    pytester.makeconftest('pytest_plugins = ["tiny_test_harness.pytest_plugin"]')
    pytester.makepyfile(PLUGIN_TESTS)
    config = write_config(
        tmp_path,
        """
        [dut]
        kind = "board"
        capabilities = ["tpm"]
        [dut.commands]
        reset = ["true"]
        power_on = ["true"]
        power_off = ["true"]
        """,
    )

    result = pytester.runpytest_subprocess("-rs", f"--tth-dut={config}")
    result.assert_outcomes(passed=2, skipped=1)
    result.stdout.fnmatch_lines(["*the DUT lacks flash*"])

    result = pytester.runpytest_subprocess("-rs")
    result.assert_outcomes(skipped=3)
    result.stdout.fnmatch_lines(["*needs a DUT with flash, tpm: none is configured*", "*no DUT is configured*"])

    monkeypatch.setenv("TTH_DUT", str(write_config(tmp_path, '[dut]\nkind = "phone"\n')))
    result = pytester.runpytest_subprocess()
    assert result.ret == pytest.ExitCode.USAGE_ERROR
    result.stderr.fnmatch_lines(["*must be 'board' or 'process'*"])


STORED = """
[dut]
kind = "board"
built = 2026-12-25
[dut.commands]
reset = ["reset-tool", "--token", "hunter2-hunter2"]
[dut.env]
WIFI_PASSWORD = "correct horse"
PROBE = "0483:374b"
[dut.serial]
port = "/dev/ttyACM0"
baudrate = 9600
"""


def test_a_run_stores_its_dut_configuration_without_secrets(pytester, monkeypatch, tmp_path):
    """REC-4 and REC-9: a secret that a test names only later goes too."""
    monkeypatch.setenv("TTH_JOURNAL", str(tmp_path / "run.db"))
    monkeypatch.delenv("TTH_DUT", raising=False)
    pytester.makeconftest('pytest_plugins = ["tiny_test_harness.pytest_plugin"]')
    pytester.makepyfile("def test_it(run_journal): run_journal.add_secret('hunter2-hunter2', 'token')")
    inside = pytester.mkdir("boards") / "bench.toml"
    outside = tmp_path / "outside.toml"
    for file in (inside, outside):
        file.write_text(STORED)
        pytester.runpytest_subprocess(f"--tth-dut={file}").assert_outcomes(passed=1)

    with closing(sqlite3.connect(tmp_path / "run.db")) as db:
        runs = [text for (text,) in db.execute("SELECT metadata FROM runs ORDER BY started_at")]
    assert not any(secret in text for text in runs for secret in ("hunter2", "correct horse"))
    first, second = map(json.loads, runs)
    assert first["dut_config"] == {
        "kind": "board",
        "built": "2026-12-25",
        "commands": {"reset": ["reset-tool", "--token", "[removed: token]"]},
        "env": ["PROBE", "WIFI_PASSWORD"],
        "serial": {"port": "/dev/ttyACM0", "baudrate": 9600},
    }
    assert first["dut_file"] == "boards/bench.toml"
    assert second["dut_file"] == "outside.toml"  # not whose folder it is in
    assert first["dut_version"] is None  # nobody said


def test_an_env_that_is_not_a_table_is_not_stored():
    assert dut_config_metadata({"kind": "board", "env": "PASSWORD=x", "base": "/home/someone"}) == {
        "kind": "board",
        "env": None,
    }
