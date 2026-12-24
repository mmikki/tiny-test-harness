"""Show the latest run's tests, outcomes and records."""

import argparse
import json
import sqlite3
import sys
from collections import Counter, defaultdict
from contextlib import closing
from pathlib import Path

from .journal import OUTCOMES, Record, format_timeline


def main() -> None:
    parser = argparse.ArgumentParser(prog="python -m tiny_test_harness", description=__doc__)
    parser.add_argument("db", nargs="?", default="harness.db", type=Path)
    parser.add_argument(
        "--outcome",
        choices=[*OUTCOMES, "unfinished"],
        help="show only the tests with this outcome",
    )
    args = parser.parse_args()
    if not args.db.is_file():
        sys.exit(f"{args.db}: no such file")
    with closing(sqlite3.connect(args.db)) as db:
        db.row_factory = sqlite3.Row
        run = db.execute("SELECT * FROM runs ORDER BY started_at DESC LIMIT 1").fetchone()
        if run is None:
            sys.exit("no runs found")

        records = defaultdict(list)
        for row in db.execute("SELECT * FROM records WHERE run_id = ? ORDER BY seq", (run["run_id"],)):
            values = dict(row)
            del values["run_id"]
            values["attributes"] = json.loads(values["attributes"])
            records[values["test_id"]].append(Record(**values))
        tests = db.execute("SELECT * FROM tests WHERE run_id = ? ORDER BY started_at", (run["run_id"],)).fetchall()

    status = "finished" if run["finished_at"] else "INCOMPLETE"
    counts = Counter(test["outcome"] or "unfinished" for test in tests)
    summary = ", ".join(f"{count} {outcome}" for outcome, count in sorted(counts.items()))
    print(f"run {run['run_id']} ({status}): {summary or 'no tests'}")
    metadata = json.loads(run["metadata"]) if "metadata" in run.keys() else {}
    shown = ["label", "dut", "dut_version", "bugs", "branch", "commit", "host"]
    described = ", ".join(f"{k}={str(metadata[k])[:40]}" for k in shown if metadata.get(k))
    if described:
        print(f"  {described}")
    for test in tests:
        outcome = test["outcome"] or "unfinished"
        if args.outcome and outcome != args.outcome:
            continue
        print(f"\n{test['test_id']}: {outcome.upper()}")
        if outcome != "passed" and test["message"]:
            print(f"  {test['message'].splitlines()[0][:200]}")
        if records[test["test_id"]]:
            print(format_timeline(records[test["test_id"]]))
    if not args.outcome and records[None]:
        print(f"\n(outside tests)\n{format_timeline(records[None])}")


if __name__ == "__main__":
    main()
