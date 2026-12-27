"""pytest support: one journal per pytest run, and test outcomes stored in it.

Enable it with `-p tiny_test_harness.pytest_plugin`, or in the root conftest.py
with `pytest_plugins = ["tiny_test_harness.pytest_plugin"]`. The journal is
harness.db in the pytest root directory, or the file named in TTH_JOURNAL.

The DUT is described by the `[dut]` table of the TOML file named by
`--tth-dut` or TTH_DUT (device.py). The `dut` fixture builds it, and a test
marked `@pytest.mark.needs("power", ...)` is skipped, with the reason, when
the DUT lacks one of those capabilities, or when no DUT is configured.

The run's metadata says what the run used (REC-4): run_metadata(), and the
`[dut]` table as `dut_config`, without the values in its `env`. What isn't
known is None.

A test that raises Inconclusive does not pass, and pytest shows and counts it
apart from failures (RUN-4). JUnit XML has no such outcome, so there it is a
failure, or an error if found in setup or cleanup, with the property
`tth_outcome` = `inconclusive`.
"""

from __future__ import annotations

import importlib.metadata
import os
import platform
import socket
import ssl
import sys
from pathlib import Path
from typing import Any

import pytest

from .device import Dut, dut_capabilities, dut_config_metadata, load_dut, read_dut_config
from .journal import ExpectationFailed, HarnessError, Inconclusive, Journal

_JOURNAL = pytest.StashKey[Journal]()
_PHASES = pytest.StashKey[list]()
_DUT_CONFIG = pytest.StashKey[dict | None]()
_PRIORITY = ("error", "failed", "inconclusive", "skipped")
_MAX_MESSAGE = 10_000
# What the harness uses, if installed: its dependencies and optional ones.
_PACKAGES = ("cryptography", "h11", "paho-mqtt", "pyserial", "pytest", "python-pkcs11")


def pytest_addoption(parser: pytest.Parser) -> None:
    parser.addoption(
        "--tth-dut",
        metavar="PATH",
        default=os.environ.get("TTH_DUT"),
        help="TOML file whose [dut] table describes the DUT (default: TTH_DUT)",
    )


def pytest_configure(config: pytest.Config) -> None:
    config.addinivalue_line("markers", "needs(*capabilities): skip unless the configured DUT has these capabilities")
    path = config.getoption("--tth-dut", None)
    try:
        dut = read_dut_config(path) if path else None
        if dut is not None:
            dut_capabilities(dut)  # a wrong kind stops the run before any test
    except HarnessError as error:
        raise pytest.UsageError(str(error)) from error
    config.stash[_DUT_CONFIG] = dut


def pytest_sessionstart(session: pytest.Session) -> None:
    path = os.environ.get("TTH_JOURNAL") or session.config.rootpath / "harness.db"
    journal = Journal(path)
    session.config.stash[_JOURNAL] = journal
    journal.set_metadata(**run_metadata(session.config.rootpath))
    dut = session.config.stash.get(_DUT_CONFIG, None)
    if dut is not None:
        file = Path(session.config.getoption("--tth-dut")).resolve()
        root = session.config.rootpath.resolve()
        journal.set_metadata(
            dut_kind=dut["kind"],
            dut_capabilities=sorted(dut_capabilities(dut)),
            dut_config=dut_config_metadata(dut),
            # Outside the project, the folders say more about the computer than the run.
            dut_file=str(file.relative_to(root)) if file.is_relative_to(root) else file.name,
        )


def pytest_runtest_setup(item: pytest.Item) -> None:
    needed = {name for mark in item.iter_markers("needs") for name in mark.args}
    if not needed:
        return
    dut = item.config.stash.get(_DUT_CONFIG, None)
    if dut is None:
        pytest.skip(f"needs a DUT with {', '.join(sorted(needed))}: none is configured (--tth-dut)")
    missing = needed - dut_capabilities(dut)
    if missing:
        pytest.skip(f"the DUT lacks {', '.join(sorted(missing))}")


def run_metadata(root: Path) -> dict[str, Any]:
    """What can be known about any run, with None for what isn't. Conftests
    add the DUT's details with run_journal.set_metadata(), and TTH_LABEL names
    the run, for example the bug injected into the DUT: a run without a label
    has none."""
    fields: dict[str, Any] = {
        "host": socket.gethostname(),
        "python": platform.python_version(),
        "pytest_args": sys.argv[1:],
        "harness_version": _version("tiny-test-harness"),
        "packages": {name: _version(name) for name in _PACKAGES},
        "openssl": ssl.OPENSSL_VERSION,
        "branch": None,
        "commit": None,
        "dut": None,
        "dut_version": None,
        "dut_config": None,
    }
    if label := os.environ.get("TTH_LABEL"):
        fields["label"] = label
    fields.update(git_revision(root))
    return fields


def _version(package: str) -> str | None:
    try:
        return importlib.metadata.version(package)
    except importlib.metadata.PackageNotFoundError:
        return None


def git_revision(root: Path) -> dict[str, str]:
    """The checked-out branch and commit, read from .git without running git:
    `root`'s own, or that of the nearest folder above it. TTH_COMMIT and
    TTH_BRANCH replace what .git says, for a container that doesn't have it.
    With TTH_COMMIT, .git isn't read, so its branch is never put beside
    another commit."""
    commit, branch = os.environ.get("TTH_COMMIT"), os.environ.get("TTH_BRANCH")
    fields = {"commit": commit} if commit else _checked_out(root)
    if branch:
        fields["branch"] = branch
    return fields


def _checked_out(root: Path) -> dict[str, str]:
    folder = root.resolve()
    git = next((f / ".git" for f in (folder, *folder.parents) if (f / ".git").exists()), None)
    if git is None:
        return {}
    try:
        if git.is_file():  # a worktree or a submodule: the file names the folder
            git = git.parent / git.read_text().strip().removeprefix("gitdir: ")
        head = (git / "HEAD").read_text().strip()
        if not head.startswith("ref: "):
            return {"commit": head}
        ref = head.removeprefix("ref: ")
        branch = ref.removeprefix("refs/heads/")
        # A worktree has its own HEAD, but its branches are in the main repository.
        shared = git / "commondir"
        if shared.is_file():
            git = git / shared.read_text().strip()
        if (git / ref).is_file():
            return {"branch": branch, "commit": (git / ref).read_text().strip()}
        for line in (git / "packed-refs").read_text().splitlines():
            if line.endswith(" " + ref):
                return {"branch": branch, "commit": line.split()[0]}
        return {"branch": branch}
    except OSError:
        return {}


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
def pytest_runtest_call(item: pytest.Item):
    """Mark the test function's start and end, so reports can tell it from fixtures."""
    journal = item.config.stash[_JOURNAL]
    journal.append("lifecycle", "test.call_started")
    try:
        return (yield)
    finally:
        journal.append("lifecycle", "test.call_finished")


@pytest.hookimpl(wrapper=True)
def pytest_runtest_makereport(item: pytest.Item, call: pytest.CallInfo):
    report = yield
    if not report.passed:
        phase = _phase_outcome(report, call)
        item.stash.setdefault(_PHASES, []).append(phase)
        if phase[0] == "inconclusive":
            report.tth_inconclusive = True
    # The last phase, whose report gives JUnit XML the test's properties.
    if report.when == "teardown" and _summarise(item.stash.get(_PHASES, []))[0] == "inconclusive":
        report.user_properties.append(("tth_outcome", "inconclusive"))
    return report


def pytest_report_teststatus(report: pytest.TestReport):
    # The report's own outcome stays "failed", so the exit status, -x and
    # --last-failed treat it as a test that didn't pass.
    if getattr(report, "tth_inconclusive", False):
        return "inconclusive", "I", ("INCONCLUSIVE", {"yellow": True})
    return None


def pytest_terminal_summary(terminalreporter: Any, config: pytest.Config) -> None:
    """Show why tests were inconclusive: pytest's own sections leave out an
    outcome that it doesn't know."""
    reports = terminalreporter.stats.get("inconclusive", [])
    if not reports:
        return
    captured = config.getoption("showcapture")
    terminalreporter.section("INCONCLUSIVE")
    for report in reports:
        where = "" if report.when == "call" else f" ({report.when})"
        terminalreporter.write_sep("_", report.nodeid + where, yellow=True)
        if config.getoption("tbstyle") == "no":
            continue
        terminalreporter.write_line(report.longreprtext)
        for title, text in report.sections:
            if captured == "all" or captured in title:
                terminalreporter.write_sep("-", title)
                terminalreporter.write_line(text.rstrip())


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
    if excinfo and excinfo.errisinstance(Inconclusive):
        return "inconclusive", message
    return ("failed" if report.when == "call" else "error"), message


def _summarise(phases: list[tuple[str, str]]) -> tuple[str, str | None]:
    for outcome in _PRIORITY:
        for phase_outcome, message in phases:
            if phase_outcome == outcome:
                return outcome, message[:_MAX_MESSAGE]
    return "passed", None


@pytest.fixture(scope="session")
def run_journal(request: pytest.FixtureRequest) -> Journal:
    """The run's journal, for fixtures of a wider scope than one test. A test
    takes `journal`, which also checks the harness."""
    return request.config.stash[_JOURNAL]


@pytest.fixture
def journal(run_journal: Journal):
    """The run's journal. Fails the test with an error if the harness fails."""
    run_journal.check()
    yield run_journal
    run_journal.check()


@pytest.fixture
def dut(request: pytest.FixtureRequest, journal: Journal):
    """The DUT configured with --tth-dut or TTH_DUT, not yet started. It is
    closed after the test, which fails the test if it broke its contract."""
    config = request.config.stash.get(_DUT_CONFIG, None)
    if config is None:
        pytest.skip("no DUT is configured (--tth-dut)")
    device: Dut = load_dut(journal, config)
    with device:
        yield device
