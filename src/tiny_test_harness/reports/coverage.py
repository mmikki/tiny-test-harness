"""What the tests did to the DUT, and which of its behaviour they saw.

    python -m tiny_test_harness.reports.coverage JOURNALS... \
        --events-from examples/sensor_gateway/gateway.py -o coverage.html

Stimuli are the test's own actions (HTTP statuses, faults, commands, restarts).
Observed behaviour is the DUT's log events, HTTP requests and MQTT topics.
With --events-from, every event the DUT's source can log is listed, so events
that no test triggered stand out. Only clean runs count.
"""

from __future__ import annotations

import argparse
import re
from collections import defaultdict
from html import escape
from pathlib import Path

from . import _dataset, _page
from ._dataset import CLEAN, short_name, stimulus_label, test_number

_EVENT = re.compile(r"""\blog\(\s*["']([a-z][a-z0-9_]*)["']""")


def catalogue(paths: list[Path]) -> list[str]:
    events: list[str] = []
    for path in paths:
        for name in _EVENT.findall(path.read_text()):
            if name not in events:
                events.append(name)
    return events


def observe(runs: list[_dataset.Run]) -> tuple[dict, dict, dict, list[str]]:
    stimuli: dict[str, set[str]] = defaultdict(set)
    events: dict[str, set[str]] = defaultdict(set)
    surface: dict[str, set[str]] = defaultdict(set)
    tests: set[str] = set()
    for run in runs:
        if run.label != CLEAN:
            continue
        for test in run.tests.values():
            tests.add(test.test_id)
            started = False
            for r in test.records:
                if r.type == "test.call_started":
                    started = True
                if r.type == "log.event":
                    events[str(r.attributes.get("event"))].add(test.test_id)
                elif r.type == "http.request":
                    target = re.sub(r"/[0-9a-f]{16,}", "/<id>", str(r.attributes.get("target")))
                    surface[f"HTTP {r.attributes.get('method')} {target}"].add(test.test_id)
                elif r.type == "mqtt.publish" and r.direction == "inbound":
                    topic = re.sub(r"^devices/[^/]+/", "devices/<id>/", str(r.attributes.get("topic")))
                    surface[f"MQTT {topic}"].add(test.test_id)
                if started and (label := stimulus_label(r)):
                    stimuli[re.sub(r"^process restarted$", "process restarted (after stop or kill)", label)].add(
                        test.test_id
                    )
    return stimuli, events, surface, sorted(tests, key=test_number)


def matrix(rows: list[tuple[str, set[str], str]], tests: list[str], label_w: int = 300) -> str:
    """rows: (label, tests it appears in, note shown when it appears in none)."""
    cell, top = 24, 64
    width = label_w + len(tests) * cell + 90
    height = top + len(rows) * cell + 8
    out = [
        f'<svg viewBox="0 0 {width} {height}" width="{width}" height="{height}" role="img" aria-label="Coverage matrix">'
    ]
    for j, test_id in enumerate(tests):
        x = label_w + j * cell + cell / 2
        number = short_name(test_id).split(" ")[0]
        param = re.search(r"\[(.+)\]", test_id)
        tip = short_name(test_id)
        out.append(
            f'<g data-tip="{escape(tip)}" tabindex="0"><rect class="hit" x="{x - cell / 2}" y="0" width="{cell}" height="{height}"/>'
        )
        out.append(f'<text transform="translate({x + 4:.1f},{top - 10}) rotate(-60)" font-size="11.5">'
                   f'{escape(number + ("·" + param.group(1)[:8] if param else ""))}</text></g>')  # fmt: skip
    for i, (label, seen, missing) in enumerate(rows):
        y = top + i * cell
        if i % 2 == 0:
            out.append(f'<rect x="0" y="{y}" width="{width}" height="{cell}" style="fill:var(--bg)" opacity="0.6"/>')
        out.append(
            f'<text x="{label_w - 10}" y="{y + 16}" text-anchor="end" font-size="12" class="mono">{escape(label[:44])}</text>'
        )
        for j, test_id in enumerate(tests):
            if test_id in seen:
                cx = label_w + j * cell + cell / 2
                tip = f"{label}\n{short_name(test_id)}"
                out.append(f'<circle data-tip="{escape(tip)}" tabindex="0" cx="{cx}" cy="{y + cell / 2}" r="5" '
                           f'style="fill:var(--s1);stroke:var(--panel)" stroke-width="2"/>')  # fmt: skip
        count = len(seen & set(tests))
        note = f"{count} test{'s' if count != 1 else ''}" if count else missing
        style = "fill:var(--muted)" if count else "fill:var(--critical);font-weight:600"
        out.append(
            f'<text x="{label_w + len(tests) * cell + 10}" y="{y + 16}" font-size="11.5" style="{style}">{escape(note)}</text>'
        )
    out.append("</svg>")
    return "".join(out)


def render(runs: list[_dataset.Run], catalogue_events: list[str], sources: list[Path]) -> str:
    stimuli, events, surface, tests = observe(runs)
    stimulus_rows = [(k, v, "") for k, v in sorted(stimuli.items(), key=lambda kv: (-len(kv[1]), kv[0]))]
    names = catalogue_events + sorted(set(events) - set(catalogue_events))
    event_rows = [(f"log {e}", events.get(e, set()), "never seen") for e in names]
    event_rows.sort(key=lambda r: (bool(r[1]), -len(r[1])))
    surface_rows = [(k, v, "") for k, v in sorted(surface.items())]
    never = [e for e in catalogue_events if e not in events]
    unknown = sorted(set(events) - set(catalogue_events)) if catalogue_events else []

    tiles = (
        '<div class="tiles">'
        f'<div class="tile"><span class="label">Kinds of stimulus</span><span class="value">{len(stimuli)}</span>'
        f'<span class="sub">faults, HTTP statuses, commands and restarts the tests used</span></div>'
        + (
            f'<div class="tile"><span class="label">Device log events seen</span><span class="value">'
            f"{len(catalogue_events) - len(never)} of {len(catalogue_events)}</span>"
            f'<span class="sub">events in {escape(", ".join(p.name for p in sources))} that some test triggered</span></div>'
            if catalogue_events
            else ""
        )
        + f'<div class="tile"><span class="label">Interfaces seen</span><span class="value">{len(surface)}</span>'
        f'<span class="sub">HTTP endpoints and MQTT topics the device used</span></div>'
        "</div>"
    )
    never_html = ""
    if catalogue_events:
        items = "".join(f'<li><span class="mono">{escape(e)}</span></li>' for e in never) or "<li>None</li>"
        extra = (f"<p>Seen but not found in the source: <span class=\"mono\">{escape(', '.join(unknown))}</span></p>"
                 if unknown else "")  # fmt: skip
        never_html = (
            '<section class="card"><h2>Device events no test triggered</h2>'
            '<p class="lede">These events are in the device\'s code but never appeared in a clean run. '
            "Each is a code path that the tests do not reach, or reach without checking.</p>"
            f'<ul class="notes">{items}</ul>{extra}</section>'
        )
    body = (
        tiles + never_html + '<section class="card"><h2>What the tests did to the device</h2>'
        '<p class="lede">Actions taken inside test functions. Columns are tests; hover a column for its name.</p>'
        f'<div class="scroll">{matrix(stimulus_rows, tests)}</div></section>'
        + '<section class="card"><h2>Which device behaviour the tests saw</h2>'
        '<p class="lede">Log events, sorted so that events no test triggered come first.</p>'
        f'<div class="scroll">{matrix(event_rows, tests)}</div>'
        "<h3>Interfaces the device used</h3>"
        f'<div class="scroll">{matrix(surface_rows, tests)}</div></section>'
        + '<section class="card"><h2>Reading this page</h2><ul class="notes">'
        "<li>Seen means the record appeared during the test, not that the test checked it.</li>"
        "<li>Event names come from a regular expression over the source, so events logged under a computed name are missed.</li>"
        "<li>Stimuli in fixtures (setup and teardown) are left out.</li></ul></section>"
    )
    return _page.page(
        "Test coverage map",
        f"{sum(r.label == CLEAN for r in runs)} clean runs · {len(tests)} tests",
        "What the tests exercise",
        "Stimuli the tests applied and device behaviour they observed, from the journals of the clean runs.",
        body,
    )


def main() -> None:
    parser = argparse.ArgumentParser(prog="python -m tiny_test_harness.reports.coverage",
                                     description=__doc__.split("\n")[0])  # fmt: skip
    parser.add_argument("journals", nargs="+", type=Path)
    parser.add_argument("--events-from", type=Path, action="append", default=[],
                        help="DUT source to read log event names from")  # fmt: skip
    parser.add_argument("-o", "--out", type=Path, default=Path("coverage.html"))
    args = parser.parse_args()
    runs = _dataset.load(_dataset.journals(args.journals))
    args.out.write_text(render(runs, catalogue(args.events_from), args.events_from))
    print(f"{args.out}: {len(runs)} runs")


if __name__ == "__main__":
    main()
