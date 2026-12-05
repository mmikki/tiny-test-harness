"""Declared latencies of the DUT, and the traffic each test makes it send.

    python -m tiny_test_harness.reports.performance JOURNALS... \
        --latencies tests/sensor_gateway/latencies.toml -o performance.html

A latency is declared as two record selectors in a TOML file:

    [[latency]]
    name = "Command to reply"
    about = "What it measures, and what the specification says about it."
    from = { type = "mqtt.publish", direction = "outbound", topic = "devices/+/commands" }
    to = { type = "mqtt.publish", direction = "inbound", topic = "devices/+/responses" }
    same = ["request_id"]

Every record in a test function that matches `from` is paired with the first
later record that matches `to` and has the same values for the `same` fields
(from the JSON body, the attributes, or "channel"). Selector keys:

    type, channel, direction   exact values
    topic                      an MQTT filter, with + and #
    event, status              a log event's name, an HTTP status
    target, name               shell patterns for an HTTP target, a file name
    body                       a table of JSON body fields and their values

Only clean runs (label "no bug") whose tests passed are measured.
"""

from __future__ import annotations

import argparse
import fnmatch
import json
import statistics
import tomllib
from collections import defaultdict
from dataclasses import dataclass, field
from html import escape
from pathlib import Path
from typing import Any

from ..journal import Record
from . import _charts, _dataset, _page
from ._dataset import CLEAN, short_name, test_number


@dataclass
class Latency:
    name: str
    start: dict[str, Any]
    end: dict[str, Any]
    same: list[str] = field(default_factory=list)
    about: str = ""


def load_latencies(path: Path) -> list[Latency]:
    declared = tomllib.loads(path.read_text()).get("latency", [])
    return [Latency(d["name"], d["from"], d["to"], d.get("same", []), d.get("about", "")) for d in declared]


def topic_matches(pattern: str, topic: str) -> bool:
    want, have = pattern.split("/"), topic.split("/")
    for i, part in enumerate(want):
        if part == "#":
            return True
        if i >= len(have) or (part != "+" and part != have[i]):
            return False
    return len(want) == len(have)


def body_json(r: Record) -> dict:
    try:
        value = json.loads(r.body or b"")
    except (ValueError, UnicodeDecodeError):
        return {}
    return value if isinstance(value, dict) else {}


def value_of(r: Record, key: str) -> Any:
    if key == "channel":
        return r.channel
    body = body_json(r)
    return body[key] if key in body else r.attributes.get(key)


def matches(r: Record, selector: dict[str, Any]) -> bool:
    a = r.attributes
    for key, want in selector.items():
        if key in ("type", "channel", "direction"):
            ok = getattr(r, key) == want
        elif key == "topic":
            ok = topic_matches(want, str(a.get("topic", "")))
        elif key in ("event", "status"):
            ok = a.get(key) == want
        elif key in ("target", "name"):
            ok = fnmatch.fnmatchcase(str(a.get(key, "")), want)
        elif key == "body":
            body = body_json(r)
            ok = all(body.get(k) == v for k, v in want.items())
        else:
            raise ValueError(f"unknown selector key {key!r}")
        if not ok:
            return False
    return True


def measure(latency: Latency, records: list[Record]) -> list[float]:
    start = next((r for r in records if r.type == "test.call_started"), None)
    end = next((r for r in records if r.type == "test.call_finished"), None)
    body = [r for r in records if (not start or r.seq >= start.seq) and (not end or r.seq <= end.seq)]
    found = []
    for i, r in enumerate(body):
        if not matches(r, latency.start):
            continue
        wanted = {k: value_of(r, k) for k in latency.same}
        reply = next((x for x in body[i + 1 :] if matches(x, latency.end)
                      and all(value_of(x, k) == v for k, v in wanted.items())), None)  # fmt: skip
        if reply is not None:
            found.append(reply.mono_time - r.mono_time)
    return found


def traffic(records: list[Record]) -> dict[str, float]:
    volume: dict[str, float] = defaultdict(float)
    for r in records:
        if r.type == "tcp.closed" and "bytes_to_server" in r.attributes:
            volume["mqtt_up"] += r.attributes["bytes_to_server"]
            volume["mqtt_down"] += r.attributes["bytes_to_client"]
        elif r.type == "http.request":
            volume["http_up"] += len(r.body or b"")
        elif r.type == "http.response":
            volume["http_down"] += len(r.body or b"")
        if r.type == "mqtt.publish":
            volume["published" if r.direction == "inbound" else "commands"] += 1
    return volume


def render(runs: list[_dataset.Run], latencies: list[Latency], source: str) -> str:
    clean = [run for run in runs if run.label == CLEAN]
    samples: dict[str, dict[str, list[float]]] = {lat.name: defaultdict(list) for lat in latencies}
    volumes: dict[str, list[dict]] = defaultdict(list)
    for run in clean:
        for test in run.tests.values():
            if test.outcome != "passed":
                continue
            volumes[test.test_id].append(traffic(test.records))
            for lat in latencies:
                samples[lat.name][test.test_id].extend(measure(lat, test.records))

    chart_rows, table_rows, missing = [], [], []
    for lat in latencies:
        by_test = samples[lat.name]
        values = [v for vs in by_test.values() for v in vs]
        if not values:
            missing.append(lat.name)
            continue
        chart_rows.append({"group": "", "label": lat.name, "values": values,
                           "tip": _charts.spread_tip(lat.name, values)})  # fmt: skip
        tests = ", ".join(short_name(t).split(" ")[0] for t in sorted(by_test, key=test_number) if by_test[t])
        table_rows.append([
            f"<b>{escape(lat.name)}</b><br><span style=\"color:var(--muted)\">{escape(lat.about)}</span>",
            str(len(values)), _page.seconds(min(values)), _page.seconds(statistics.median(values)),
            _page.seconds(_dataset.percentile(values, 95)), _page.seconds(max(values)), escape(tests),
        ])  # fmt: skip

    def m(vs: list[dict], key: str) -> float:
        return statistics.median(v.get(key, 0) for v in vs)

    volume_rows = [
        [escape(short_name(t)), _page.size(m(vs, "mqtt_up")), _page.size(m(vs, "mqtt_down")),
         _page.size(m(vs, "http_up")), _page.size(m(vs, "http_down")),
         f"{m(vs, 'published'):g}", f"{m(vs, 'commands'):g}"]
        for t, vs in sorted(volumes.items(), key=lambda kv: test_number(kv[0]))
    ]  # fmt: skip
    missing_html = (f"<p class=\"lede\">Declared but never seen: {escape(', '.join(missing))}.</p>"
                    if missing else "")  # fmt: skip
    body = (
        '<section class="card"><h2>Declared latencies</h2>'
        f"<p class=\"lede\">Each row is a latency declared in <span class=\"mono\">{escape(source)}</span>, "
        "measured wherever it occurs in any test. Each dot is one occurrence; the bar is the median. Log scale.</p>"
        f'<div class="scroll">{_charts.strip_chart(chart_rows, label_w=300)}</div>'
        + missing_html
        + _page.table(["Latency", "n", "Min", "Median", "p95", "Max", "Seen in"], table_rows, {1, 2, 3, 4, 5})
        + "</section>"
        + '<section class="card"><h2>What each test makes the device send</h2>'
        "<p class=\"lede\">Median bytes on the device's MQTT connections (through the proxy, TLS included) and "
        "in HTTP bodies, and MQTT messages the test received and sent.</p>"
        + _page.table(["Test", "MQTT up", "MQTT down", "HTTP up", "HTTP down", "Messages from device", "Commands to device"],
                      volume_rows, {1, 2, 3, 4, 5, 6})  # fmt: skip
        + "</section>"
        + '<section class="card"><h2>Reading these numbers</h2><ul class="notes">'
        "<li>Times are when the harness received or sent something, on one machine over loopback. They show "
        "how the device's own timers and processing add up, not production figures.</li>"
        "<li>Many latencies are set by configuration, such as the batch interval, or vary by design, such as "
        "retries with jitter. The declaration's description says which.</li>"
        "</ul></section>"
    )
    return _page.page(
        "Device latency profile",
        f"{len(clean)} clean runs · {len(latencies)} declared latencies",
        "How fast the device responds",
        "Latencies declared for the device, measured in every test of the clean runs, and the traffic each test causes.",
        body,
    )


def main() -> None:
    parser = argparse.ArgumentParser(prog="python -m tiny_test_harness.reports.performance",
                                     description=__doc__.split("\n")[0])  # fmt: skip
    parser.add_argument("journals", nargs="+", type=Path)
    parser.add_argument("--latencies", type=Path, required=True, help="TOML file of declared latencies")
    parser.add_argument("-o", "--out", type=Path, default=Path("performance.html"))
    args = parser.parse_args()
    runs = _dataset.load(_dataset.journals(args.journals))
    args.out.write_text(render(runs, load_latencies(args.latencies), str(args.latencies)))
    print(f"{args.out}: {len(runs)} runs")


if __name__ == "__main__":
    main()
