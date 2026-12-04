"""pytest support: one journal per pytest run, and test outcomes stored in it.

Enable it with `-p tiny_test_harness.pytest_plugin`, or in the root conftest.py
with `pytest_plugins = ["tiny_test_harness.pytest_plugin"]`. The journal is
harness.db in the pytest root directory, or the file named in TTH_JOURNAL.
"""

from __future__ import annotations

import os

import pytest

from .journal import ExpectationFailed, HarnessError, Journal

_JOURNAL = pytest.StashKey[Journal]()
_PHASES = pytest.StashKey[list]()
_PRIORITY = ("error", "failed", "skipped")
_MAX_MESSAGE = 10_000


def pytest_sessionstart(session: pytest.Session) -> None:
    path = os.environ.get("TTH_JOURNAL") or session.config.rootpath / "harness.db"
    session.config.stash[_JOURNAL] = Journal(path)


def pytest_sessionfinish(session: pytest.Session) -> None:
    journal = session.config.stash.get(_JOURNAL, None)
    if journal is None:
        return
    try:
        journal.check()
    except HarnessError as error:
        # Never let a run whose records are incomplete look successful.
        session.exitstatus = pytest.ExitCode.INTERNAL_ERROR
        reporter = session.config.pluginmanager.get_plugin("terminalreporter")
        if reporter:
            reporter.write_line(f"tiny-test-harness: {error}", red=True)
    finally:
        journal.close()


@pytest.hookimpl(wrapper=True)
def pytest_runtest_protocol(item: pytest.Item, nextitem: pytest.Item | None):
    journal = item.config.stash[_JOURNAL]
    item.stash[_PHASES] = []
    journal.start_test(item.nodeid)
    try:
        return (yield)
    finally:
        outcome, message = _summarise(item.stash[_PHASES])
        journal.finish_test(outcome, message)


@pytest.hookimpl(wrapper=True)
def pytest_runtest_makereport(item: pytest.Item, call: pytest.CallInfo):
    report = yield
    if not report.passed:
        item.stash.setdefault(_PHASES, []).append(_phase_outcome(report, call))
    return report


def _phase_outcome(report: pytest.TestReport, call: pytest.CallInfo) -> tuple[str, str]:
    if report.skipped:
        reason = report.longrepr[2] if isinstance(report.longrepr, tuple) else ""
        return "skipped", str(reason).removeprefix("Skipped: ")
    excinfo = call.excinfo
    message = excinfo.exconly() if excinfo else report.longreprtext
    # Classify by cause, not by phase. A DUT that misbehaves is a failure even if
    # a fixture notices it during teardown. A harness failure, or any other
    # problem outside the test function, means the test proved nothing.
    if excinfo and excinfo.errisinstance(HarnessError):
        return "error", message
    if excinfo and excinfo.errisinstance(ExpectationFailed):
        return "failed", message
    return ("failed" if report.when == "call" else "error"), message


def _summarise(phases: list[tuple[str, str]]) -> tuple[str, str | None]:
    for outcome in _PRIORITY:
        for phase_outcome, message in phases:
            if phase_outcome == outcome:
                return outcome, message[:_MAX_MESSAGE]
    return "passed", None


@pytest.fixture(scope="session")
def run_journal(request: pytest.FixtureRequest) -> Journal:
    return request.config.stash[_JOURNAL]


@pytest.fixture
def journal(run_journal: Journal):
    """The run's journal. Fails the test with an error if the harness fails."""
    run_journal.check()
    yield run_journal
    run_journal.check()
