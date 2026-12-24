"""The harness closes the pipes and databases that it opens. Python would do
so later, whenever it cleans up, with a ResourceWarning in whichever test runs
then: a project that treats warnings as errors would see that test fail."""

from __future__ import annotations

import gc
import sys
import warnings
from collections.abc import Iterator
from contextlib import contextmanager

import pytest

from tiny_test_harness import Journal
from tiny_test_harness import __main__ as cli
from tiny_test_harness.mqtt import Mosquitto
from tiny_test_harness.process import DutProcess
from tiny_test_harness.reports import sequence

from .test_mqtt import broker_files


@contextmanager
def nothing_left_open() -> Iterator[None]:
    gc.collect()  # what earlier tests left isn't meant
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        yield
        gc.collect()
    assert [str(w.message) for w in caught if w.category is ResourceWarning] == []


def run_a_program(journal: Journal) -> None:
    with DutProcess(journal, [sys.executable, "-c", "print('out')"], name="short") as dut:
        dut.start()
        dut.wait_for_exit(code=0)


def run_a_broker(journal: Journal, ca, directory) -> None:
    with Mosquitto(journal, directory, **broker_files(ca, directory)) as broker:
        broker.start()


def test_a_programs_and_the_brokers_output(journal, ca, tmp_path):
    with nothing_left_open():
        run_a_program(journal)
    with nothing_left_open():
        run_a_broker(journal, ca, tmp_path / "broker")


def test_the_journal_that_a_command_reads(monkeypatch, capsys, tmp_path):
    path = tmp_path / "run.db"
    journal = Journal(path)
    journal.start_test("t::one")
    journal.finish_test("passed")
    journal.close()
    monkeypatch.setattr(sys, "argv", ["tiny_test_harness", str(path)])
    with nothing_left_open():
        cli.main()
    assert "1 passed" in capsys.readouterr().out
    with nothing_left_open():
        sequence.build(path, "one", None, tmp_path)
    with nothing_left_open(), pytest.raises(SystemExit, match="no test matches"):
        sequence.build(path, "two", None, tmp_path)
