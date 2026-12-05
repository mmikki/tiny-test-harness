"""Run the sensor gateway tests once per known bug, and show which tests catch it.

Run it in the test container:

    podman run --rm --init -v "$PWD:/work:Z" localhost/tiny-test-harness-test \
        python scripts/bug_matrix.py [--runs N] [--bugs a,b] [tests...]

With --runs N, the suite runs N times for each bug, which also shows flaky
results. Each run's journal is kept in --out, so failures can be inspected with
`python -m tiny_test_harness <journal>`.
"""

from __future__ import annotations

import argparse
import os
import sqlite3
import subprocess
import sys
from collections import Counter
from pathlib import Path

STAGE_1_BUGS = [
    "no-hostname-check",
    "delete-before-ack",
    "random-batch-id",
    "no-jitter",
    "unbounded-spool",
    "status-not-retained",
]
STAGE_2_BUGS = [
    "repeat-commands",
    "skip-hash-check",
    "non-atomic-install",
    "ignore-retry-after",
    "restart-download",
]
STAGE_3_BUGS = [
    "world-readable-key",
    "late-renewal",
    "no-rollback",
    "legacy-tls",
    "ignore-suback",
    "lose-connack-reason",
    "key-generated-outside",
]


def run(bug: str, number: int, out: Path, tests: list[str]) -> dict[str, str]:
    journal = out / f"{bug or 'none'}-{number}.db"
    journal.unlink(missing_ok=True)
    env = {**os.environ, "GATEWAY_BUGS": bug, "TTH_JOURNAL": str(journal), "TTH_LABEL": bug or "no bug"}
    subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", *tests],
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        check=False,
    )
    with sqlite3.connect(journal) as db:
        return dict(db.execute("SELECT test_id, outcome FROM tests"))


def short(test_id: str) -> str:
    return test_id.split("::")[-1].removeprefix("test_")


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--runs", type=int, default=1)
    parser.add_argument("--bugs", default=",".join(["", *STAGE_1_BUGS, *STAGE_2_BUGS, *STAGE_3_BUGS]))
    parser.add_argument("--out", type=Path, default=Path("/tmp/bug-matrix"))
    parser.add_argument("tests", nargs="*", default=["tests/sensor_gateway"])
    args = parser.parse_args()
    args.out.mkdir(parents=True, exist_ok=True)

    for bug in args.bugs.split(","):
        failures: Counter[str] = Counter()
        for number in range(args.runs):
            outcomes = run(bug, number, args.out, args.tests)
            failures.update(t for t, outcome in outcomes.items() if outcome != "passed")
        caught = ", ".join(
            f"{short(t)}" + (f" ({n}/{args.runs})" if args.runs > 1 else "")
            for t, n in sorted(failures.items())
        )
        print(f"{bug or '(no bug)':<22} {caught or '-'}", flush=True)


if __name__ == "__main__":
    main()
