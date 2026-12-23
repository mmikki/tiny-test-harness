"""Log contracts (LOG-4), and checking a device's log against one, in a test
and on the command line (LOG-5)."""

from __future__ import annotations

import io
import json
import sys
import textwrap
from pathlib import Path

import pytest

from tiny_test_harness import DutProcess, ExpectationFailed, HarnessError, LogContract, SerialLog, check_log, load_dut

CONTRACT = """\
[contract]
name = "device"
version = 3
envelope = ["time"]
others = ["app.*"]

[fields]
time = "string"
attempt = "integer"
delay = "number"
ok = "boolean"
files = "list"
extra = "object"
state = "conn_state"

[values]
conn_state = ["idle", "connected"]

[events."conn.failed"]
id = 0x0103
doc = "A connection attempt failed."
level = ["warning", "error"]
fields = ["attempt", "delay"]
optional = ["state", "ok", "files", "extra"]

[events."conn.state"]
level = "info"
fields = ["state"]

[events.reset]
fields = ["state"]
types = { state = "integer" }
"""
FAILED = {"event": "conn.failed", "level": "warning", "time": "t", "attempt": 1, "delay": 0.5}


@pytest.fixture
def contract_file(tmp_path) -> Path:
    path = tmp_path / "log-events.toml"
    path.write_text(CONTRACT)
    return path


@pytest.fixture
def contract(contract_file) -> LogContract:
    return LogContract.load(contract_file)


def without(event: dict, field: str) -> dict:
    return {k: v for k, v in event.items() if k != field}


def test_a_contract_describes_each_event(contract):
    assert (contract.name, contract.version, str(contract)) == ("device", 3, "device 3")
    failed = contract.events["conn.failed"]
    assert failed.id == 0x103
    assert failed.levels == ("warning", "error")
    assert failed.required == ("time", "attempt", "delay")
    assert failed.optional == ("state", "ok", "files", "extra")
    assert contract.events["reset"].types["state"] == "integer"


@pytest.mark.parametrize(
    "event",
    [
        FAILED,
        {**FAILED, "level": "error", "delay": 2, "state": "idle", "ok": True, "files": [], "extra": {}},
        {"event": "reset", "level": "whatever", "time": "t", "state": 4},
        {"event": "app.started", "anything": 1},
        {**without(FAILED, "delay"), "truncated": True},
    ],
)
def test_events_that_keep_the_contract(contract, event):
    assert contract.problems(event) == []


@pytest.mark.parametrize(
    ("event", "problems"),
    [
        ({**FAILED, "event": "conn.faild"}, ["the event is not in the contract"]),
        ({**FAILED, "level": "info"}, ["level is 'info', not warning or error"]),
        (without(FAILED, "level"), ["level is None, not warning or error"]),
        (without(FAILED, "delay"), ["delay is missing"]),
        (without(FAILED, "time"), ["time is missing"]),
        ({**FAILED, "truncated": False, "attempt": "1"}, ["attempt is '1', not integer"]),
        ({**FAILED, "attempt": True}, ["attempt is True, not integer"]),
        ({**FAILED, "attempt": 1.5}, ["attempt is 1.5, not integer"]),
        ({**FAILED, "delay": None, "ok": 1}, ["delay is None, not number", "ok is 1, not boolean"]),
        ({**FAILED, "state": "conected"}, ["state is 'conected', which is not a conn_state"]),
        ({**FAILED, "state": ["idle"]}, ["state is ['idle'], which is not a conn_state"]),
        ({**FAILED, "reason": "x"}, ["reason is not in the contract"]),
        ({**FAILED, "files": {}, "extra": []}, ["files is {}, not list", "extra is [], not object"]),
    ],
)
def test_events_that_break_the_contract(contract, event, problems):
    assert contract.problems(event) == problems


@pytest.mark.parametrize(
    ("text", "message"),
    [
        ("[contract", "could not read the log contract"),
        ("", "needs a name"),
        ("[contract]\nname = 'x'", "needs a version"),
        ("[contract]\nname = 'x'\nversion = true", "needs a version"),
        ("contract = 1", "contract must be a table"),
        ("[contract]\nname = 'x'\nversion = 1\nothers = 'app.*'", "others must be a list of strings"),
        ("{ok}[event.a]", "unknown keys \\['event'\\]"),
        ("{ok}[events.a]\nfeilds = []", "unknown keys \\['feilds'\\]"),
        ("{ok}[events.a]\nfields = ['n']", "n has no type"),
        ("{ok}[fields]\nn = 'int'", "'int' is neither a type"),
        ("{ok}[fields]\nlevel = 'string'", "can't declare level"),
        ("{ok}[values]\nstring = ['a']", "string is the name of a type"),
        ("{ok}[fields]\nn = 'string'\n[events.a]\nfields = ['n']\noptional = ['n']", "names n twice"),
        ("{ok}[events.a]\ntypes = {{ n = 'string' }}", "gives a type to n"),
        ("{ok}[events.a]\nid = '1'", "id must be an integer"),
        ("{ok}[events.a]\nid = 1\n[events.b]\nid = 1", "a and b have the same id, 0x1"),
    ],
)
def test_a_mistake_in_a_contract_is_a_harness_error(tmp_path, text, message):
    path = tmp_path / "log-events.toml"
    path.write_text(text.format(ok="[contract]\nname = 'x'\nversion = 1\n") if "{ok}" in text else text)
    with pytest.raises(HarnessError, match=message):
        LogContract.load(path)
    with pytest.raises(HarnessError, match="could not read"):
        LogContract.load(tmp_path / "missing.toml")


# --- While a test runs -------------------------------------------------------------


def device(*lines: dict | str) -> list[str]:
    """A process that logs these lines, and exits when stopped."""
    text = "".join((line if isinstance(line, str) else json.dumps(line)) + "\n" for line in lines)
    code = f"import sys, time; sys.stderr.write({text!r}); sys.stderr.flush(); time.sleep(60)"
    return [sys.executable, "-c", code]


CONNECTED = {"event": "conn.state", "level": "info", "time": "t", "state": "connected"}


def test_a_log_that_keeps_its_contract_passes(journal, contract_file):
    with DutProcess(journal, device(FAILED, CONNECTED), contract=contract_file) as dut:
        dut.start()
        dut.wait_for_log("conn.state", state="connected")
        dut.expect_no_log("reset", duration=0.05)
        assert len(dut.log_events("conn.failed")) == 1
    assert journal.metadata["log_contracts"]["device"] == 3


def test_violations_fail_the_test_apart_from_lines_that_are_not_events(journal, contract):
    start = journal.last_seq
    dut = DutProcess(journal, device("Traceback", {**FAILED, "attempt": "1"}, CONNECTED), contract=contract)
    dut.start()
    # The event is recorded all the same, so the test can still wait for it.
    broken = dut.wait_for_log("conn.failed", attempt="1")
    dut.wait_for_log("conn.state")
    with pytest.raises(ExpectationFailed) as failure:
        dut.close()
    message = str(failure.value)
    assert "wrote 1 log lines that are not events:\n    Traceback" in message
    assert "logged 1 events that break the contract device 3:" in message
    assert f"#{broken.record.seq} conn.failed: attempt is '1', not integer" in message

    [violation] = [r for r in journal.records(start) if r.type == "log.violation"]
    assert violation.related_to == broken.record.seq
    assert violation.attributes["problem"] == "attempt is '1', not integer"


def test_a_failure_lists_only_the_first_violations(journal, contract):
    dut = DutProcess(journal, device(*[{"event": "unknown"}] * 23, CONNECTED), contract=contract)
    dut.start()
    dut.wait_for_log("conn.state")
    with pytest.raises(ExpectationFailed, match="logged 23 events") as failure:
        dut.close()
    assert str(failure.value).count("the event is not in the contract") == 20
    assert str(failure.value).endswith("... and 3 more")


def test_violations_can_be_recorded_without_failing(journal, contract):
    # Such as newer firmware, tested against an older contract.
    start = journal.last_seq
    with DutProcess(journal, device({**FAILED, "new": 1}), contract=contract, violations="record") as dut:
        dut.start()
        dut.wait_for_log("conn.failed")
        dut.stop()
    assert [r.attributes["problem"] for r in journal.records(start) if r.type == "log.violation"] == [
        "new is not in the contract"
    ]
    with pytest.raises(HarnessError, match="violations must be 'fail' or 'record'"):
        DutProcess(journal, ["true"], violations="ignore")


def test_asking_for_what_the_contract_rules_out_is_an_error_at_once(journal, contract):
    dut = DutProcess(journal, ["true"], contract=contract)
    for ask in (
        lambda: dut.wait_for_log("conn.faild"),
        lambda: dut.expect_no_log("conn.faild", duration=60),
        lambda: dut.log_events("conn.faild"),
    ):
        with pytest.raises(HarnessError, match="device 3 has no event 'conn.faild'"):
            ask()
    with pytest.raises(HarnessError, match="event conn.failed has no field 'atempt'"):
        dut.wait_for_log("conn.failed", atempt=1)
    with pytest.raises(HarnessError, match="state is never 'conected', which is not a conn_state"):
        dut.wait_for_log("conn.state", state="conected")
    with pytest.raises(ExpectationFailed, match="no sign of log event app.ready"):
        dut.wait_for_log("app.ready", level="info", port=1, timeout=0.01)
    with pytest.raises(ExpectationFailed, match="no sign of log event conn.state"):
        dut.wait_for_log("conn.state", level="info", timeout=0.01)
    with pytest.raises(ExpectationFailed, match="no sign of log event \\(any\\)"):
        dut.wait_for_log(anything=1, timeout=0.01)


def test_the_dut_table_names_the_contract(journal, contract_file):
    config = {
        "kind": "process",
        "command": device("boot banner", {"event": "unknown"}),
        "base": str(contract_file.parent),
        "plain_lines": True,
        "contract": contract_file.name,
    }
    dut = load_dut(journal, config)
    dut.start()
    dut.log.wait_for_line("banner")
    dut.log.wait_for_log()
    with pytest.raises(ExpectationFailed, match="logged 1 events that break the contract device 3") as failure:
        dut.close()
    assert "not events" not in str(failure.value)

    # With a serial port, the contract is for the log that comes there.
    config = {**config, "violations": "record", "serial": {"port": "/dev/null"}}
    with load_dut(journal, config) as dut:
        assert isinstance(dut.log, SerialLog)
        assert str(dut.log.contract) == "device 3" and dut.log.violations == "record"
        assert dut.adapter.contract is None


def test_the_old_name_of_plain_lines_still_works(journal):
    with pytest.warns(DeprecationWarning, match="now plain_lines=True"):
        assert DutProcess(journal, ["true"], log_contract=False).plain_lines
    with pytest.warns(DeprecationWarning, match="now plain_lines=True"):
        dut = load_dut(journal, {"kind": "process", "command": ["true"], "log_contract": False})
    assert dut.log.plain_lines
    dut.close()


# --- On the command line -------------------------------------------------------------


def run(monkeypatch, capsys, *arguments: object, stdin: bytes = b"") -> tuple[int, str, str]:
    monkeypatch.setattr(sys, "argv", ["check_log", *map(str, arguments)])
    monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(stdin)))
    code = check_log.main()
    out, err = capsys.readouterr()
    return code, out, err


def test_a_saved_log_is_checked_without_a_test(monkeypatch, capsys, contract_file, tmp_path):
    good, bad = json.dumps(FAILED).encode(), json.dumps({**FAILED, "attempt": "1"}).encode()
    log = tmp_path / "device.log"
    log.write_bytes(good + b"\r\n\n" + bad + b"\nboot banner\n")

    code, out, _ = run(monkeypatch, capsys, contract_file, log)
    assert code == 1
    assert out.splitlines() == [
        f"{log}:3: conn.failed: attempt is '1', not integer",
        f"{log}:4: not an event: boot banner",
        "device 3: 2 events, 1 that break the contract, 1 lines that aren't events",
    ]
    code, out, _ = run(monkeypatch, capsys, contract_file, "--plain-lines", stdin=good + b"\nboot banner\n")
    assert (code, out) == (0, "device 3: 1 events, 0 that break the contract, 1 lines that aren't events\n")
    assert run(monkeypatch, capsys, contract_file, stdin=b"boot banner\n")[0] == 1


def test_a_saved_log_can_have_a_decoder(monkeypatch, capsys, contract_file, tmp_path):
    decoder = tmp_path / "compact.py"
    decoder.write_text(
        textwrap.dedent("""
        def decode(line):
            return {"event": "app." + line[1:].decode()} if line.startswith(b"~") else None
        """)
    )
    code, out, _ = run(monkeypatch, capsys, contract_file, "--decoder", f"{decoder}:decode", stdin=b"~ready\n")
    assert code == 0 and "1 events" in out


def test_what_cannot_be_read_is_reported(monkeypatch, capsys, contract_file, tmp_path):
    code, _, err = run(monkeypatch, capsys, tmp_path / "missing.toml")
    assert code == 2 and "could not read the log contract" in err
    code, _, err = run(monkeypatch, capsys, contract_file, tmp_path / "missing.log")
    assert code == 2 and "missing.log" in err
