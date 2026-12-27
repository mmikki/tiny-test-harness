"""The documents agree with the repository: their links lead somewhere, the
files and tests they name exist, and the guide's suites run as written."""

from __future__ import annotations

import re
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).parents[1]
# Not docs/history/ and the changelog: they tell what was, and stay as they are.
DOCUMENTS = [*sorted(ROOT.glob("*.md")), *sorted((ROOT / "docs").glob("*.md"))]
CURRENT = [path for path in DOCUMENTS if path.name != "CHANGELOG.md"]
MODULES = ROOT / "src" / "tiny_test_harness"


def anchor(heading: str) -> str:
    """A heading's anchor, as GitHub makes it."""
    return re.sub(r"[^\w\- ]", "", heading.strip().lower()).replace(" ", "-")


@pytest.mark.parametrize("document", DOCUMENTS, ids=lambda path: path.name)
def test_links_lead_somewhere(document):
    text = re.sub(r"```.*?```", "", document.read_text(), flags=re.S)
    dead = []
    for link in re.findall(r"\]\(([^)\s]+)\)", text):
        if link.startswith(("https://", "http://")):
            continue
        name, _, section = link.partition("#")
        target = document.parent / name if name else document
        if not target.exists():
            dead.append(link)
        elif section and section not in map(anchor, re.findall(r"^#+ (.*)$", target.read_text(), re.M)):
            dead.append(link)
    assert dead == []


@pytest.mark.parametrize("document", CURRENT, ids=lambda path: path.name)
def test_named_files_exist(document):
    named = set(re.findall(r"`((?:docs|scripts|src|tests|examples|\.github)/[\w./-]+)[` ]", document.read_text()))
    # dev-process has a docs/ of its own, which CLAUDE.md and maintaining.md name.
    missing = sorted(name for name in named if not (ROOT / name).exists() and name != "docs/agent-rules.md")
    assert missing == []


def test_the_requirements_name_tests_that_exist():
    rows = [
        line for line in (ROOT / "docs/requirements.md").read_text().splitlines() if re.match(r"\| [A-Z]+-\d", line)
    ]
    assert len(rows) > 90
    sources = {path.name: path.read_text() for path in (ROOT / "tests").rglob("test_*.py")}
    everything = "\n".join(sources.values())
    missing = [
        f"{name}.py" for row in rows for name in re.findall(r"\b(test_\w+)\.py", row) if f"{name}.py" not in sources
    ]
    for row in rows:
        missing += [f for f in re.findall(r"`(test_\w+)`", row) if f"def {f}(" not in everything]
        scenarios = re.findall(r"\bT(\d+)\b", row)
        missing += [f"T{number}" for number in scenarios if f"def test_t{number}_" not in everything]
    assert missing == []


def test_the_map_and_the_api_list_have_every_module():
    names = {path.name for path in MODULES.glob("*.py")} | {
        path.name for path in (MODULES / "reports").glob("[!_]*.py")
    }
    project_map = (ROOT / "docs/project-map.md").read_text()
    assert sorted(name for name in names if name not in project_map) == []
    api = (ROOT / "docs/maintaining.md").read_text().split("**Not covered:**")[0]
    # The names that these define are exported from the package itself.
    exported = {"channel", "files", "http_server", "journal", "process", "tcp_proxy"}
    modules = {path.stem for path in MODULES.glob("[!_]*.py")} - exported - {"pytest_plugin", "check_log"}
    assert sorted(name for name in modules if f"`{name}`" not in api) == []
    variables = set(re.findall(r"\bTTH_[A-Z]+\b", (MODULES / "pytest_plugin.py").read_text()))
    assert sorted(name for name in variables if f"`{name}`" not in api) == []


def guides_project(folder: Path, **more: str) -> None:
    """The files of docs/using-in-your-project.md, sections 4 and 5, as they are
    there, and no others: a reader has only those. `more` adds a file by the
    block's first words."""
    guide = (ROOT / "docs/using-in-your-project.md").read_text()
    blocks = re.findall(r"```(?:python|toml)\n(.*?)```", guide, re.S)
    files = {
        "tests/conftest.py": "# tests/conftest.py\n",
        "tests/test_device.py": "# tests/test_device.py\n",
        "tests/test_updates.py": "# tests/test_updates.py\n",
        "device.py": '"""A small device: connects',
        "updater.py": '"""A small device: downloads',
        "log-events.toml": "# log-events.toml\n",
        **more,
    }
    (folder / "tests").mkdir()
    for name, start in files.items():
        (source,) = [block for block in blocks if block.startswith(start)]
        (folder / name).write_text(source)


def test_the_guides_suites_run(pytester):
    guides_project(pytester.path)
    pytester.runpytest_subprocess("-p", "no:cacheprovider").assert_outcomes(passed=4)


def test_the_guides_contract_fits_its_device(pytester):
    guides_project(pytester.path)
    guide = (ROOT / "docs/using-in-your-project.md").read_text()
    (line,) = re.findall(r"^    with DutProcess\(.*contract=.*\) as process:$", guide, re.M)
    conftest = pytester.path / "tests/conftest.py"
    before = '    with DutProcess(journal, command, name="device") as process:'
    assert conftest.read_text().count(before) == 1
    conftest.write_text(conftest.read_text().replace(before, line))
    pytester.runpytest_subprocess("-p", "no:cacheprovider", "tests/test_device.py").assert_outcomes(passed=2)


SIMULATED_BOARD = """
import json, os, sys
images = dict(argument.split("=", 1) for argument in sys.argv[1:])
assert open(images["0x8000000"], "rb").read() == b"firmware"
settings = json.load(open(images["0x80f0000"]))
options = ["--id", settings["id"], "--host", settings["host"], "--port", str(settings["port"])]
for name in ("ca", "cert", "key"):
    with open(f"flashed-{name}.pem", "w") as file:
        file.write(settings[name])
    options += [f"--{name}", file.name]
os.execv(sys.executable, [sys.executable, "device.py", *options])
"""


def test_the_guides_board_test_runs_on_a_simulated_board(pytester):
    """Section 6, on an address of this computer that isn't the default one, and
    on a free port: several runs of the suite can share a computer."""
    guides_project(pytester.path, **{"tests/test_board.py": "# tests/test_board.py\n"})
    test = pytester.path / "tests/test_board.py"
    source = test.read_text()
    for bench, here in (('"192.168.50.1"', '"127.0.0.2"'), ("port=8883", "port=0")):
        assert source.count(bench) == 1
        source = source.replace(bench, here)
    test.write_text(source)
    (pytester.path / "board.py").write_text(SIMULATED_BOARD)
    (pytester.path / "build").mkdir()
    (pytester.path / "build/firmware.bin").write_bytes(b"firmware")
    (pytester.path / "bench.toml").write_text(
        f'[dut]\nkind = "process"\ncommand = ["{sys.executable}", "board.py"]\nload = ["{{address}}={{firmware}}"]\n'
    )
    run = pytester.runpytest_subprocess("-p", "no:cacheprovider", "--tth-dut", "bench.toml", "tests/test_board.py")
    run.assert_outcomes(passed=1)
