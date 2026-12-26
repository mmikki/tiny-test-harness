"""Compare the performance runs of two versions of the harness, made by
scripts/performance-compare.sh:

    python3 scripts/performance_compare.py DIR

DIR holds without-1.json, with-1.json and so on, from scripts/performance.py
--json: the harness without a change, and with it. Single runs differ by
chance, so the medians are compared. The rules were set before the runs:

- QUA-1: no run lost, repeated or changed a message, or fell behind the rate.
- QUA-2: the median of the runs' 99% figures is at most 10 ms, for each version.
- The change helps if the median of the slowest exchanges is shorter with it,
  and it costs nothing if the median 99% figure isn't more than 1 ms longer.

Exit status: 0 if all of them hold, 1 if one doesn't, and 2 if the runs can't
be compared: too few, disturbed by other programs, or not made alike.
"""

from __future__ import annotations

import json
import statistics
import sys
from pathlib import Path

LIMIT = 0.010  # QUA-2, seconds
COST = 0.001  # seconds that a change may add to the median 99% figure
OTHERS = 0.10  # as in performance.py
FEWEST = 3  # runs of each version
FIGURES = (("p50", "median"), ("p99", "99%"), ("p999", "99.9%"), ("slowest", "slowest"))


def unfit(without: list[dict], with_: list[dict]) -> list[str]:
    """Why these runs can't be compared."""
    runs = without + with_
    reasons = []
    if min(len(without), len(with_)) < FEWEST or len(without) != len(with_):
        reasons.append(f"{len(without)} runs without the change and {len(with_)} with it, not {FEWEST} or more of each")
    same = ("environment", "protocol", "seconds", "rate", "size")
    alike = {json.dumps([r[key] for key in same], sort_keys=True) for r in runs}
    if len(alike) > 1:
        reasons.append("the runs weren't made alike: their computer, versions or load differ")
    disturbed = sum(r["others"] > OTHERS for r in runs)
    if disturbed:
        reasons.append(f"other programs used over {OTHERS:.0%} of the processors in {disturbed} runs")
    return reasons


def judge(without: list[dict], with_: list[dict]) -> list[tuple[bool, str]]:
    """Each rule: whether it holds, and in words."""
    p99 = [statistics.median(r["p99"] for r in runs) for runs in (without, with_)]
    slowest = [statistics.median(r["slowest"] for r in runs) for runs in (without, with_)]
    wrong = sum(bool(r["wrong"] or r["late"]) for r in without + with_)
    return [
        (not wrong, f"QUA-1: messages lost, wrong or late in {wrong} of {len(without + with_)} runs"),
        (p99[0] <= LIMIT, f"QUA-2 without the change: median 99% figure {p99[0] * 1000:.2f} ms"),
        (p99[1] <= LIMIT, f"QUA-2 with the change: median 99% figure {p99[1] * 1000:.2f} ms"),
        (slowest[1] < slowest[0],
         f"it helps: the median slowest exchange goes from {slowest[0] * 1000:.1f} to {slowest[1] * 1000:.1f} ms"),
        (p99[1] - p99[0] <= COST,
         f"it costs at most {COST * 1000:g} ms: the median 99% figure changes by {(p99[1] - p99[0]) * 1000:+.2f} ms"),
    ]  # fmt: skip


def table(without: list[dict], with_: list[dict]) -> str:
    lines = ["| An exchange, ms: median of the runs (lowest to highest) | Without | With |", "|---|---:|---:|"]
    for key, label in FIGURES:
        cells = []
        for runs in (without, with_):
            values = [r[key] * 1000 for r in runs]
            cells.append(f"{statistics.median(values):.2f} ({min(values):.2f} to {max(values):.2f})")
        lines.append(f"| {label} | {' | '.join(cells)} |")
    return "\n".join(lines)


def main(directory: Path) -> int:
    without, with_ = (
        [json.loads(path.read_text()) for path in sorted(directory.glob(f"{name}-*.json"))]
        for name in ("without", "with")
    )
    if without and with_:
        environment = {"protocol": without[0]["protocol"], **without[0]["environment"]}
        print("\n".join(f"{key}: {value}" for key, value in environment.items()))
        print(f"\n{table(without, with_)}\n")
    reasons = unfit(without, with_)
    if reasons:
        print("NOT SETTLED: " + "; ".join(reasons))
        return 2
    rules = judge(without, with_)
    for holds, words in rules:
        print(f"{'holds ' if holds else 'FAILED'}  {words}")
    return 0 if all(holds for holds, _ in rules) else 1


if __name__ == "__main__":
    if len(sys.argv) != 2:
        sys.exit(__doc__)
    sys.exit(main(Path(sys.argv[1])))
