"""Check line and branch coverage per module against the target.

    python scripts/check_coverage.py coverage.json

Every module must reach TARGET, and so must the total. A module that can't,
for a reason in its design, is listed in EXCEPTIONS with that reason and its
own floor. docs/maintaining.md, section 2, explains the target.
"""

from __future__ import annotations

import json
import sys

TARGET = 90.0

# Module: (floor, reason). Keep this list short, and every reason specific.
EXCEPTIONS: dict[str, tuple[float, str]] = {}


def percent(summary: dict) -> float:
    covered = summary["covered_lines"] + summary.get("covered_branches", 0)
    total = summary["num_statements"] + summary.get("num_branches", 0)
    return 100.0 * covered / total if total else 100.0


def main() -> int:
    data = json.load(open(sys.argv[1]))
    problems = []
    for path, entry in sorted(data["files"].items()):
        module = path.split("src/", 1)[-1]
        value = percent(entry["summary"])
        floor, reason = EXCEPTIONS.get(module, (TARGET, ""))
        if value < floor:
            problems.append(f"{module}: {value:.1f}% is below {floor:g}%")
        elif reason and value >= TARGET:
            problems.append(f"{module}: {value:.1f}% now meets the target; remove its exception")
    total = percent(data["totals"])
    if total < TARGET:
        problems.append(f"total: {total:.1f}% is below {TARGET:g}%")
    print(f"Total: {total:.1f}% (target {TARGET:g}%)")
    for problem in problems:
        print("  " + problem)
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
