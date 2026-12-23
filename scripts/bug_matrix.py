"""Run the sensor gateway tests once per injected bug, and check that each
bug is caught as declared.

The bugs, and the tests that catch each one, are declared in
tests/sensor_gateway/bugs.toml. Run it in the test container, or through
scripts/check.sh bugs:

    podman run --rm --init -v "$PWD:/work:Z" localhost/tiny-test-harness-test:py3.13 \\
        python scripts/bug_matrix.py [--check] [--runs N] [--jobs N] [--bugs a,b] [--out DIR] [tests...]

Without --check, it shows which tests failed for each bug. With --check, it
also compares the results with the catalogue, and exits with 1 if:

- a run without bugs has a failure;
- a test in a bug's `caught_by` did not fail in every run;
- a test was inconclusive, which catches nothing;
- a test failed that is in neither `caught_by` nor `may_also_fail`.

Each run's journal is kept in --out, with report.json, so failures can be
inspected later, for example with `python -m tiny_test_harness <journal>`.
"""

from __future__ import annotations

import argparse
import json
import os
import sqlite3
import subprocess
import sys
import tomllib
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

CATALOGUE = Path(__file__).resolve().parents[1] / "tests" / "sensor_gateway" / "bugs.toml"


def load_bugs(path: Path = CATALOGUE) -> list[dict]:
    """The declared bugs, in catalogue order."""
    return tomllib.loads(path.read_text())["bug"]


def matches(entry: str, test_id: str) -> bool:
    """Whether a catalogue entry names this test: a function name matches
    every parameter set of it, and name[params] matches only that one."""
    name = test_id.split("::")[-1]
    return name == entry or name.split("[")[0] == entry


def failures(runs: list[dict[str, str]]) -> Counter[str]:
    """In how many runs each test did not pass. An inconclusive test is left
    out: it doesn't pass, but it catches nothing either."""
    return Counter(t for outcomes in runs for t, o in outcomes.items() if o not in ("passed", "inconclusive"))


def verdict(bug: dict | None, runs: list[dict[str, str]]) -> list[str]:
    """Problems with a bug's results, or with a clean run's for None."""
    failed = failures(runs)
    unclear = Counter(t for outcomes in runs for t, outcome in outcomes.items() if outcome == "inconclusive")
    inconclusive = [f"{short(t)} was inconclusive ({n}/{len(runs)})" for t, n in sorted(unclear.items())]
    every = {t for outcomes in runs for t in outcomes}
    if bug is None:
        return [f"{short(t)} failed without a bug ({n}/{len(runs)})" for t, n in sorted(failed.items())] + inconclusive
    problems = []
    for entry in bug["caught_by"]:
        tests = sorted(t for t in every if matches(entry, t))
        if not tests:
            problems.append(f"{entry} did not run")
        for t in tests:
            if failed[t] < len(runs):
                problems.append(f"{short(t)} caught it in only {failed[t]} of {len(runs)} runs")
    allowed = [*bug["caught_by"], *bug.get("may_also_fail", [])]
    for t, n in sorted(failed.items()):
        if not any(matches(entry, t) for entry in allowed):
            problems.append(f"{short(t)} failed, but is not declared ({n}/{len(runs)})")
    return problems + inconclusive


def run(bug: str, number: int, out: Path, tests: list[str]) -> dict[str, str]:
    label = f"{bug or 'none'}-{number}"
    journal = out / f"{label}.db"
    journal.unlink(missing_ok=True)
    env = {**os.environ, "GATEWAY_BUGS": bug, "TTH_JOURNAL": str(journal), "TTH_LABEL": bug or "no bug"}
    # Each run has its own temporary directory, so parallel runs do not
    # clean up each other's.
    basetemp = Path("/tmp/bug-matrix-tmp") / label
    basetemp.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", f"--basetemp={basetemp}", *tests],
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        check=False,
    )
    with sqlite3.connect(journal) as db:
        return dict(db.execute("SELECT test_id, outcome FROM tests"))


def short(test_id: str) -> str:
    return test_id.split("::")[-1]


def main() -> int:
    bugs = load_bugs()
    by_name = {b["name"]: b for b in bugs}
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--check", action="store_true", help="compare with the catalogue, and fail on differences")
    parser.add_argument("--runs", type=int, default=1)
    parser.add_argument("--jobs", type=int, default=1, help="how many runs at the same time")
    parser.add_argument("--bugs", default=",".join(["", *by_name]), help="comma-separated; empty means no bug")
    parser.add_argument("--out", type=Path, default=Path("/tmp/bug-matrix"))
    parser.add_argument("tests", nargs="*", default=["tests/sensor_gateway"])
    args = parser.parse_args()
    args.out.mkdir(parents=True, exist_ok=True)

    names = args.bugs.split(",")
    for name in names:
        if name and name not in by_name:
            print(f"unknown bug {name!r}; the catalogue is {CATALOGUE}", file=sys.stderr)
            return 2
    # The runs are independent, and mostly wait, so they can overlap. Results
    # are shown in catalogue order as they become available.
    pool = ThreadPoolExecutor(max_workers=args.jobs)
    pending = {
        name: [pool.submit(run, name, number, args.out, args.tests) for number in range(args.runs)] for name in names
    }
    report, problems_total = [], 0
    for name in names:
        runs = [future.result() for future in pending[name]]
        failed = failures(runs)
        bug = by_name.get(name) if name else None
        problems = verdict(bug, runs) if args.check else []
        problems_total += len(problems)
        label = f"{bug['id']} {name}" if bug else "(no bug)"
        caught = ", ".join(
            short(t) + (f" ({n}/{args.runs})" if args.runs > 1 else "") for t, n in sorted(failed.items())
        )
        status = "" if not args.check else ("  ok" if not problems else "  PROBLEM")
        print(f"{label:<28} {caught or '-'}{status}", flush=True)
        for problem in problems:
            print(f"    - {problem}", flush=True)
        report.append(
            {
                "bug": name or None,
                "id": bug["id"] if bug else None,
                "runs": args.runs,
                "failed": {short(t): n for t, n in sorted(failed.items())},
                "problems": problems,
            }
        )
    pool.shutdown()
    (args.out / "report.json").write_text(json.dumps(report, indent=2) + "\n")
    if args.check:
        ok = "All bugs are caught as declared." if any(names) else f"No failures in {args.runs} runs."
        print(f"\n{ok}" if not problems_total else f"\n{problems_total} problems.")
    return 1 if problems_total else 0


if __name__ == "__main__":
    sys.exit(main())
