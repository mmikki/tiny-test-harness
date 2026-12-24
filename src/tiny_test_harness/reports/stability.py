"""Outcomes across runs: flaky tests, which tests catch which bug, and why tests fail.

    python -m tiny_test_harness.reports.stability JOURNALS... -o stability.html

Runs are grouped by label, the bug injected into the device (see _dataset.py). Failures are grouped by their
message's first line, with numbers and hex strings replaced, so the same
failure in different runs falls into one group.
"""

from __future__ import annotations

import argparse
import re
import statistics
from collections import Counter, defaultdict
from html import escape
from pathlib import Path

from . import _dataset, _page
from ._dataset import CLEAN, short_name, test_number

_COLORS = {"passed": "--cell", "failed": "--critical", "error": "--serious",
           "inconclusive": "--s1", "skipped": "--neutral", "unfinished": "--ink", "missing": "--bg"}  # fmt: skip
_NOT_PASSED = ("failed", "inconclusive", "error", "unfinished")


def signature(message: str | None) -> str:
    line = (message or "").strip().splitlines()[0] if message else "(no message)"
    line = re.sub(r"/tmp/\S+", "<path>", line)
    line = re.sub(r"\b(0x)?[0-9a-f]{8,}\b", "<hex>", line)
    line = re.sub(r"\d+(\.\d+)?", "<n>", line)
    return line[:220]


def label_source(runs: list[_dataset.Run]) -> str:
    if not any(r.metadata for r in runs):
        return "file name"
    return "metadata" if any(r.metadata.get("label") or r.metadata.get("bugs") for r in runs) else "none given"


def grid(runs: list[_dataset.Run], tests: list[str]) -> str:
    cell_w, cell_h, gap, label_w, group_gap = 12, 16, 2, 330, 10
    labels = [CLEAN] if any(r.label == CLEAN for r in runs) else []
    for run in runs:
        if run.label not in labels:
            labels.append(run.label)
    columns: list[tuple[float, _dataset.Run]] = []
    x = label_w
    groups = []
    for label in labels:
        start = x
        for run in (r for r in runs if r.label == label):
            columns.append((x, run))
            x += cell_w + gap
        groups.append((label, start, x - gap))
        x += group_gap
    top = 130
    width, height = x + 60, top + len(tests) * (cell_h + gap) + 8
    out = [f'<svg viewBox="0 0 {width} {height}" width="{width}" height="{height}" role="img" '
           f'aria-label="Outcome of every test in every run">']  # fmt: skip
    for label, x0, x1 in groups:
        cx = (x0 + x1) / 2
        out.append(f'<line x1="{x0}" y1="{top - 8}" x2="{x1}" y2="{top - 8}" style="stroke:var(--muted)"/>')
        out.append(f'<text transform="translate({cx:.1f},{top - 14}) rotate(-45)" font-size="11.5" '
                   f'font-weight="{600 if label == CLEAN else 400}">{escape(label)}</text>')  # fmt: skip
    for i, test_id in enumerate(tests):
        y = top + i * (cell_h + gap)
        name = short_name(test_id)
        name = name if len(name) <= 50 else name[:49] + "…"
        out.append(f'<text x="{label_w - 10}" y="{y + 12}" text-anchor="end" font-size="12">{escape(name)}</text>')
        failures = 0
        for cx, run in columns:
            test = run.tests.get(test_id)
            outcome = test.outcome if test else "missing"
            if run.label == CLEAN and outcome not in ("passed", "skipped", "missing"):
                failures += 1
            tip = f"{short_name(test_id)}\n{run.label} · {run.path.name}\n{outcome}"
            if test and test.message:
                tip += "\n" + test.message.strip().splitlines()[0][:160]
            stroke = (
                ' style="fill:var(--bg);stroke:var(--line)"'
                if outcome == "missing"
                else f' style="fill:var({_COLORS[outcome]})"'
            )
            out.append(f'<rect data-tip="{escape(tip)}" tabindex="0" x="{cx}" y="{y}" width="{cell_w}" '
                       f'height="{cell_h}" rx="2"{stroke}/>')  # fmt: skip
        if failures:
            out.append(f'<text x="{x - group_gap + 8}" y="{y + 12}" font-size="11.5" style="fill:var(--critical)">'
                       f"{failures} flaky</text>")  # fmt: skip
    out.append("</svg>")
    return "".join(out)


def render(runs: list[_dataset.Run]) -> str:
    tests = sorted({t for run in runs for t in run.tests}, key=test_number)
    clean = [r for r in runs if r.label == CLEAN]
    clean_results = [t for r in clean for t in r.tests.values()]
    clean_failed = [t for t in clean_results if t.outcome in _NOT_PASSED]
    bug_labels = sorted({r.label for r in runs} - {CLEAN})

    caught_rows, caught = [], 0
    for label in bug_labels:
        label_runs = [r for r in runs if r.label == label]
        fails = Counter(t.test_id for r in label_runs for t in r.tests.values() if t.outcome in ("failed", "error"))
        clean_rate = Counter(t.test_id for t in clean_failed if t.outcome != "inconclusive")
        # A catch is a failure that clean runs do not also show. An
        # inconclusive result catches nothing.
        real = {t: n for t, n in fails.items() if clean_rate[t] / max(len(clean), 1) < n / len(label_runs) / 2}
        if real:
            caught += 1
        cells = ", ".join(f"{escape(short_name(t).split(' ')[0])} ({n}/{len(label_runs)})"
                          for t, n in sorted(real.items(), key=lambda kv: test_number(kv[0])))  # fmt: skip
        chip = '<span class="chip ok">caught</span>' if real else '<span class="chip bad">missed</span>'
        caught_rows.append([escape(label), chip, cells or "–"])

    clusters: dict[tuple[str, str], list] = defaultdict(list)
    for run in runs:
        for t in run.tests.values():
            if t.outcome in _NOT_PASSED:
                clusters[(t.test_id, signature(t.message))].append((run, t))
    cluster_rows = []
    for (test_id, sig), items in sorted(clusters.items(), key=lambda kv: (-len(kv[1]), test_number(kv[0][0]))):
        labels = Counter(run.label for run, _ in items)
        run, example = items[0]
        where = ", ".join(f"{escape(lab)} ×{n}" for lab, n in labels.most_common())
        chip = '<span class="chip warn">also in clean runs</span> ' if CLEAN in labels else ""
        drill = (f"python -m tiny_test_harness.reports.sequence {run.path.name} "
                 f"{test_id.split('::')[-1].split('[')[0]}")  # fmt: skip
        cluster_rows.append(
            [
                escape(short_name(test_id).split(" ")[0]),
                str(len(items)),
                chip + where,
                f'<span class="mono">{escape(sig)}</span><br><span class="mono" style="color:var(--muted)">{escape(drill)}</span>',
            ]
        )

    duration_rows = []
    for test_id in tests:
        durations = [t.finished_at - t.started_at for r in clean for t in [r.tests.get(test_id)]
                     if t and t.finished_at and t.outcome == "passed"]  # fmt: skip
        if len(durations) < 2:
            continue
        median = statistics.median(durations)
        spread = (max(durations) - min(durations)) / median if median else 0
        flag = '<span class="chip warn">varies</span>' if spread > 0.5 else ""
        duration_rows.append([escape(short_name(test_id)), _page.seconds(min(durations)), _page.seconds(median),
                              _page.seconds(max(durations)), f"{spread:.0%} {flag}"])  # fmt: skip

    described: dict[str, list[_dataset.Run]] = defaultdict(list)
    for run in runs:
        described[run.label].append(run)
    run_rows = []
    for label, label_runs in described.items():

        def values(key: str, runs: list = label_runs) -> str:  # noqa: E306
            found = sorted({str(r.metadata.get(key))[:12] for r in runs if r.metadata.get(key)})
            return escape(", ".join(found)) if found else "–"

        run_rows.append([escape(label), str(len(label_runs)), values("dut_version"), values("commit"),
                         values("host"), label_source(label_runs)])  # fmt: skip

    flaky_tests = len({t.test_id for t in clean_failed})
    tiles = (
        '<div class="tiles">'
        f'<div class="tile"><span class="label">Clean runs</span><span class="value">{len(clean)}</span>'
        f'<span class="sub">{len(clean_results)} test results without injected bugs</span></div>'
        f'<div class="tile"><span class="label">Not passed in clean runs</span><span class="value">{len(clean_failed)}</span>'
        f'<span class="sub">{flaky_tests} flaky tests</span></div>'
        + (
            f'<div class="tile"><span class="label">Injected bugs caught</span><span class="value">{caught} of {len(bug_labels)}</span>'
            f'<span class="sub">{len(runs) - len(clean)} runs with a bug</span></div>'
            if bug_labels
            else ""
        )
        + "</div>"
    )
    legend = (
        '<div class="legend"><span><i style="background:var(--cell)"></i>passed</span>'
        '<span><i style="background:var(--critical)"></i>failed</span>'
        '<span><i style="background:var(--serious)"></i>error (harness or fixture)</span>'
        '<span><i style="background:var(--s1)"></i>inconclusive</span>'
        '<span><i style="background:var(--neutral)"></i>skipped</span>'
        '<span><i style="background:var(--ink)"></i>did not finish</span></div>'
    )
    body = (
        tiles
        + '<section class="card"><h2>Every test in every run</h2>'
        + (
            '<p class="lede">One column per run, grouped by the bug injected into the device. A coloured cell in the '
            "clean group is a flaky test; a red column under a bug shows which tests catch it.</p>"
            if bug_labels
            else '<p class="lede">One column per run. A coloured cell is a flaky test.</p>'
        )
        + legend
        + f'<div class="scroll">{grid(runs, tests)}</div></section>'
        + (
            '<section class="card"><h2>Which tests catch each bug</h2>'
            '<p class="lede">Failures that clean runs also show at a similar rate are left out.</p>'
            + _page.table(["Bug", "", "Caught by (runs failed)"], caught_rows)
            + "</section>"
            if bug_labels
            else ""
        )
        + '<section class="card"><h2>Why tests did not pass</h2>'
        '<p class="lede">Grouped by test and by the first line of their message, with numbers '
        "and paths replaced. The command below each draws the first such run.</p>"
        + _page.table(["Test", "Runs", "Labels", "Message"], cluster_rows, {1})
        + "</section>"
        + '<section class="card"><h2>What the runs tested</h2>'
        '<p class="lede">From each run\'s metadata. Runs recorded before metadata existed are labelled by their file name.</p>'
        + _page.table(["Label", "Runs", "Device version", "Commit", "Host", "Label from"], run_rows, {1})
        + "</section>"
        + '<section class="card"><h2>How much test durations vary</h2>'
        '<p class="lede">Whole-test durations in clean runs that passed. Spread is (max − min) / median; '
        "a large spread points at timing that depends on jitter or on the machine.</p>"
        + _page.table(["Test", "Min", "Median", "Max", "Spread"], duration_rows, {1, 2, 3})
        + "</section>"
    )
    return _page.page(
        "Test stability across runs",
        f"{len(runs)} runs · {len(tests)} tests",
        "Stability and bug detection" if bug_labels else "Stability",
        "Outcomes of every test in every run"
        + (", from the journals of the clean runs and the runs with injected bugs." if bug_labels else "."),
        body,
    )


def main() -> None:
    parser = argparse.ArgumentParser(prog="python -m tiny_test_harness.reports.stability",
                                     description=__doc__.split("\n")[0])  # fmt: skip
    parser.add_argument("journals", nargs="+", type=Path)
    parser.add_argument("-o", "--out", type=Path, default=Path("stability.html"))
    args = parser.parse_args()
    runs = _dataset.load(_dataset.journals(args.journals))
    args.out.write_text(render(runs))
    print(f"{args.out}: {len(runs)} runs")


if __name__ == "__main__":
    main()
