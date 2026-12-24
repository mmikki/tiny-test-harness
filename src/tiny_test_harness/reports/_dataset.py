"""Many journals at once: runs, their tests, and each test's records.

A run's label names the bug injected into the device. It is its metadata's
"label" (TTH_LABEL when it ran), or else its "bugs", which a conftest can
record. A run with neither is a clean one, whatever its journal is called.
Only journals from before run metadata are labelled by a file name such as
`<label>-<number>.db`, as scripts/bug_matrix.py writes them.
"""

from __future__ import annotations

import json
import re
import statistics
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ..journal import Record
from . import _db

CLEAN = "no bug"


@dataclass
class TestRun:
    test_id: str
    outcome: str
    message: str | None
    started_at: float
    finished_at: float | None
    records: list[Record] = field(default_factory=list)

    @property
    def name(self) -> str:
        return short_name(self.test_id)


@dataclass
class Run:
    path: Path
    label: str
    run_id: str
    started_at: float
    metadata: dict = field(default_factory=dict)
    tests: dict[str, TestRun] = field(default_factory=dict)


def label_of(path: Path, metadata: dict[str, Any]) -> str:
    if metadata:
        label = metadata.get("label") or ", ".join(map(str, metadata.get("bugs") or []))
    else:
        label, _, number = path.stem.rpartition("-")
        if not number.isdigit():  # such as harness.db, the plugin's own name for it
            label = ""
    return CLEAN if label in ("none", "") else label


def load(paths: list[Path]) -> list[Run]:
    runs = []
    for path in sorted(paths):
        db = _db.connect(path)
        for row in db.execute("SELECT * FROM runs ORDER BY started_at"):
            metadata = json.loads(row["metadata"]) if "metadata" in row.keys() else {}
            run = Run(path, label_of(path, metadata), row["run_id"], row["started_at"], metadata)
            for t in db.execute("SELECT * FROM tests WHERE run_id = ? ORDER BY started_at", (run.run_id,)):
                run.tests[t["test_id"]] = TestRun(
                    t["test_id"], t["outcome"] or "unfinished", t["message"],
                    t["started_at"], t["finished_at"],
                )  # fmt: skip
            for r in db.execute("SELECT * FROM records WHERE run_id = ? ORDER BY seq", (run.run_id,)):
                record = _db.to_record(r)
                if record.test_id in run.tests:
                    run.tests[record.test_id].records.append(record)
            runs.append(run)
        db.close()
    return runs


def journals(arguments: list[Path]) -> list[Path]:
    """Journal files from paths that are files or directories of them."""
    found = []
    for path in arguments:
        found.extend(sorted(path.glob("*.db")) if path.is_dir() else [path])
    return found


def short_name(test_id: str) -> str:
    """'tests/x/test_t16_a_cert.py::test_t16_a_certificate' -> 'T16 a certificate'."""
    name = test_id.split("::")[-1].removeprefix("test_")
    name = re.sub(r"^(t\d+)_", lambda m: m.group(1).upper() + " ", name)
    return name.replace("_", " ")


def test_number(test_id: str) -> tuple[int, str]:
    """A sort key that puts T2 before T10."""
    m = re.search(r"test_t(\d+)", test_id)
    return (int(m.group(1)) if m else 10**6, test_id)


def brief(r: Record) -> str:
    """A short description of a record, for tables."""
    a = r.attributes
    if r.type == "http.request":
        return f"{a.get('method')} {a.get('target')}"
    if r.type == "http.response":
        return f"HTTP {a.get('status')}"
    if r.type == "mqtt.publish":
        topic = str(a.get("topic", "")).split("/")[-1]
        return f"{'publish' if r.direction == 'outbound' else 'message'} …/{topic}"
    if r.type == "log.event":
        return f"log {a.get('event')}"
    if r.type == "log.text":
        return f"{r.channel} log"
    if r.type.startswith("file."):
        return f"{r.type.removeprefix('file.')} {file_pattern(a.get('name', ''))}".strip()
    if r.type == "test.section":
        title = str(a.get("title", ""))
        return "section " + (title if len(title) <= 32 else title[:31] + "…")
    if r.type.startswith("test.call"):
        return "test function " + ("start" if r.type.endswith("started") else "end")
    return r.type


def stimulus_label(r: Record) -> str | None:
    """A short name for something the test did to the DUT, or None."""
    a = r.attributes
    if r.type == "dut.started":
        return "process started" if a.get("run", 1) == 1 else "process restarted"
    if r.type == "http.response":
        return f"HTTP {a.get('status')}" + (" (cut short)" if "cut_after" in a else "")
    if r.type == "fault.connection_dropped":
        return "HTTP connection dropped"
    if r.type.startswith("fault."):
        return r.type.removeprefix("fault.").replace("_", " ")
    if r.type == "mqtt.publish" and r.direction == "outbound":
        try:
            command = json.loads(r.body or b"{}").get("command")
        except (ValueError, AttributeError):
            command = None
        return f"command {command}" if command else brief(r)
    if r.type == "file.write":
        return f"test writes {file_pattern(a.get('name', ''))}"
    return None


def file_pattern(name: str) -> str:
    """'r-007.json' -> 'r-*.json', so numbered files fall into one group."""
    return re.sub(r"\d+", "*", str(name))


def percentile(values: list[float], p: float) -> float:
    if len(values) == 1:
        return values[0]
    return statistics.quantiles(values, n=100, method="inclusive")[int(p) - 1]
