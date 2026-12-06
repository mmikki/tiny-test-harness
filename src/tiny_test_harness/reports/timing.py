"""Where test time goes: a testability report.

    python -m tiny_test_harness.reports.timing JOURNALS... -o timing.html

JOURNALS are journal files or directories of them. Only clean runs (label
"no bug") whose tests passed are measured, so bugs do not skew the times.

Definitions:
  - Setup and teardown: from the test's start to its function's start, and from
    its function's end to the test's end. Needs the test.call_* records.
  - Waiting: gaps of WAIT seconds or more between consecutive records in the
    test function, when nothing observable happened. Check records are left
    out, because they follow their evidence at once.

The device's own performance is in performance.py, from declared latencies.
"""

from __future__ import annotations

import argparse
import itertools
import math
import statistics
from collections import defaultdict
from html import escape
from pathlib import Path
from typing import Any

from . import _charts, _dataset, _page
from ._dataset import CLEAN, TestRun, brief, short_name, test_number

WAIT = 0.2


def measure(test: TestRun) -> dict[str, Any] | None:
    records = test.records
    start = next((r for r in records if r.type == "test.call_started"), None)
    end = next((r for r in records if r.type == "test.call_finished"), None)
    if not (start and end and test.finished_at):
        return None
    observed = [r for r in records if start.seq <= r.seq <= end.seq and r.kind != "result"]
    gaps = []
    for before, after in itertools.pairwise(observed):
        gap = after.mono_time - before.mono_time
        if gap >= WAIT:
            gaps.append((gap, brief(before), brief(after)))
    return {
        "setup": start.wall_time - test.started_at,
        "body": end.mono_time - start.mono_time,
        "teardown": test.finished_at - end.wall_time,
        "waiting": sum(g[0] for g in gaps),
        "gaps": gaps,
    }


def aggregate(runs: list[_dataset.Run]) -> tuple[dict[str, list[dict]], int]:
    per_test: dict[str, list[dict]] = defaultdict(list)
    clean = [run for run in runs if run.label == CLEAN]
    for run in clean:
        for test in run.tests.values():
            if test.outcome == "passed" and (m := measure(test)):
                per_test[test.test_id].append(m)
    return per_test, len(clean)


def med(values: list[float]) -> float:
    return statistics.median(values) if values else 0.0


def time_budget_chart(rows: list[dict]) -> str:
    label_w, bar_w, row_h, bar_h, top = 330, 560, 30, 16, 28
    maximum = max(r["setup"] + r["body"] + r["teardown"] for r in rows)
    step = _charts.nice_step(maximum)
    scale = bar_w / (math.ceil(maximum / step) * step)
    width, height = label_w + bar_w + 70, top + len(rows) * row_h + 8
    out = [f'<svg viewBox="0 0 {width} {height}" width="{width}" height="{height}" role="img" '
           f'aria-label="Median time per test, split into setup, active, waiting and teardown">']  # fmt: skip
    tick = 0.0
    while tick <= maximum + step / 2:
        x = label_w + tick * scale
        out.append(f'<line x1="{x:.1f}" y1="{top - 6}" x2="{x:.1f}" y2="{height - 4}" style="stroke:var(--grid)"/>')
        out.append(f'<text x="{x:.1f}" y="{top - 12}" class="axis" text-anchor="middle">{tick:g} s</text>')
        tick += step
    parts = [("setup", "--neutral"), ("active", "--s1"), ("waiting", "--s2"), ("teardown", "--neutral")]
    for i, r in enumerate(rows):
        y = top + i * row_h
        total = r["setup"] + r["body"] + r["teardown"]
        tip = (f"{r['name']}\nsetup {_page.seconds(r['setup'])} · active {_page.seconds(r['active'])} · "
               f"waiting {_page.seconds(r['waiting'])} · teardown {_page.seconds(r['teardown'])}\n"
               f"median of {r['n']} runs")  # fmt: skip
        out.append(f'<g data-tip="{escape(tip)}" tabindex="0">')
        out.append(f'<rect class="hit" x="0" y="{y}" width="{width}" height="{row_h}"/>')
        name = r["name"] if len(r["name"]) <= 50 else r["name"][:49] + "…"
        out.append(
            f'<text x="{label_w - 12}" y="{y + row_h / 2 + 4}" text-anchor="end" font-size="12.5">{escape(name)}</text>'
        )
        x = label_w
        visible = [(k, c) for k, c in parts if r[k] * scale >= 0.5]
        for j, (key, color) in enumerate(visible):
            w = r[key] * scale
            gap = 2 if j < len(visible) - 1 else 0
            out.append(_charts.bar(x, y + (row_h - bar_h) / 2, max(w - gap, 0.5), bar_h, color, j == len(visible) - 1))
            x += w
        out.append(f'<text x="{x + 6:.1f}" y="{y + row_h / 2 + 4}" class="axis">{_page.seconds(total)}</text>')
        out.append("</g>")
    out.append("</svg>")
    return "".join(out)


def render(runs: list[_dataset.Run]) -> str:
    per_test, clean_runs = aggregate(runs)
    rows: list[dict[str, Any]] = []
    for test_id in sorted(per_test, key=test_number):
        ms = per_test[test_id]
        body, waiting = med([m["body"] for m in ms]), med([m["waiting"] for m in ms])
        rows.append({
            "name": short_name(test_id), "n": len(ms),
            "setup": med([m["setup"] for m in ms]), "teardown": med([m["teardown"] for m in ms]),
            "body": body, "waiting": min(waiting, body), "active": max(body - waiting, 0),
            "longest": max((g for m in ms for g in m["gaps"]), default=None, key=lambda g: g[0]),
        })  # fmt: skip
    if not rows:
        return _page.page("Test time profile", "no data", "Where the time goes",
                          "No clean runs with test.call_* records were found.", "")  # fmt: skip
    total = sum(r["setup"] + r["body"] + r["teardown"] for r in rows)
    waiting = sum(r["waiting"] for r in rows)
    fixtures = sum(r["setup"] + r["teardown"] for r in rows)

    # Waits that recur across tests, such as the DUT's start-up, are the best
    # places to shorten the whole suite.
    recurring: dict[tuple[str, str], list[float]] = defaultdict(list)
    for ms in per_test.values():
        per_kind: dict[tuple[str, str], list[float]] = defaultdict(list)
        for m in ms:
            for gap, before, after in m["gaps"]:
                per_kind[(before, after)].append(gap)
        for kind, gaps in per_kind.items():
            recurring[kind].append(med(gaps) * len(gaps) / len(ms))  # median time per run
    recurring_rows = sorted(
        ([f'<span class="mono">{escape(b)}</span> → <span class="mono">{escape(a)}</span>',
          str(len(v)), _page.seconds(sum(v)), f"{sum(v) / total:.0%}"]
         for (b, a), v in recurring.items()),
        key=lambda row: -float(row[3].rstrip("%")),
    )[:12]  # fmt: skip

    tiles = (
        '<div class="tiles">'
        f'<div class="tile"><span class="label">Suite time, sum of medians</span><span class="value">{_page.seconds(total)}</span>'
        f'<span class="sub">{len(rows)} tests, {clean_runs} clean runs</span></div>'
        f'<div class="tile"><span class="label">Waiting for the device</span><span class="value">{waiting / total:.0%}</span>'
        f'<span class="sub">{_page.seconds(waiting)} with no records for {WAIT:g} s or more</span></div>'
        f'<div class="tile"><span class="label">Setup and teardown</span><span class="value">{fixtures / total:.0%}</span>'
        f'<span class="sub">{_page.seconds(fixtures)} in fixtures: broker, device, servers</span></div>'
        "</div>"
    )
    waste_rows = [
        [escape(r["name"]), _page.seconds(r["body"]), _page.seconds(r["waiting"]),
         f"{r['waiting'] / r['body']:.0%}" if r["body"] else "–",
         (f"{_page.seconds(r['longest'][0])} between <span class=\"mono\">{escape(r['longest'][1])}</span> "
          f"and <span class=\"mono\">{escape(r['longest'][2])}</span>") if r["longest"] else "–"]
        for r in sorted(rows, key=lambda r: -r["waiting"]) if r["waiting"] >= WAIT
    ]  # fmt: skip
    content = (
        tiles + '<section class="card"><h2>Where each test\'s time goes</h2>'
        '<p class="lede">Median over clean runs. Waiting is time inside the test function when '
        f"nothing was recorded for {WAIT:g} s or more: usually a timer in the device that the test has to sit out.</p>"
        '<div class="legend"><span><i style="background:var(--neutral)"></i>setup and teardown</span>'
        '<span><i style="background:var(--s1)"></i>active</span><span><i style="background:var(--s2)"></i>waiting</span></div>'
        f'<div class="scroll">{time_budget_chart(rows)}</div></section>'
        + '<section class="card"><h2>Waits that recur across tests</h2>'
        '<p class="lede">The same wait in many tests, named by the records before and after it. '
        "Shortening one of these shortens every test that has it.</p>"
        + _page.table(["Waiting between", "Tests", "Time per suite run", "Share of suite"], recurring_rows, {1, 2, 3})
        + "</section>"
        + '<section class="card"><h2>Longest wait in each test</h2>'
        + _page.table(
            ["Test", "Test function", "Waiting", "Share", "Longest wait (slowest run)"], waste_rows, {1, 2, 3}
        )
        + "</section>"
        + '<section class="card"><h2>Reading these numbers</h2><ul class="notes">'
        "<li>Times are when the harness received or sent something, on one machine over loopback.</li>"
        "<li>Medians of each part are shown, so the parts of a bar need not add up to the median total.</li>"
        "<li>A wait may be the test's own pause, such as holding the network for a second, rather than the device's timer.</li>"
        "</ul></section>"
    )
    return _page.page(
        "Test time profile",
        f"{len(runs)} runs · {sum(len(r.tests) for r in runs)} test results",
        "Where the test time goes",
        "How long each test takes, and how much of it is spent waiting for the device, from the clean runs.",
        content,
    )


def main() -> None:
    parser = argparse.ArgumentParser(prog="python -m tiny_test_harness.reports.timing",
                                     description=__doc__.split("\n")[0])  # fmt: skip
    parser.add_argument("journals", nargs="+", type=Path)
    parser.add_argument("-o", "--out", type=Path, default=Path("timing.html"))
    args = parser.parse_args()
    runs = _dataset.load(_dataset.journals(args.journals))
    args.out.write_text(render(runs))
    print(f"{args.out}: {len(runs)} runs")


if __name__ == "__main__":
    main()
