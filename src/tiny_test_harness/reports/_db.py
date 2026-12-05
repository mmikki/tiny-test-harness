"""Reading journals: tests, records and record bodies."""

from __future__ import annotations

import json
import sqlite3
import sys
from datetime import datetime, timezone
from pathlib import Path

from ..journal import Record


def connect(path: str | Path) -> sqlite3.Connection:
    if not Path(path).is_file():
        sys.exit(f"{path}: no such file")
    db = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    db.row_factory = sqlite3.Row
    return db


def find_test(db: sqlite3.Connection, pattern: str, run_id: str | None = None) -> sqlite3.Row:
    """The latest run of the one test whose ID contains `pattern`."""
    rows = db.execute(
        "SELECT * FROM tests WHERE instr(test_id, ?) > 0 AND (? IS NULL OR run_id = ?) "
        "ORDER BY started_at DESC",
        (pattern, run_id, run_id),
    ).fetchall()
    if not rows:
        sys.exit(f"no test matches {pattern!r}")
    names = sorted({row["test_id"] for row in rows})
    if len(names) > 1:
        sys.exit(f"{pattern!r} matches several tests:\n  " + "\n  ".join(names))
    return rows[0]


def load_records(db: sqlite3.Connection, run_id: str, test_id: str | None) -> list[Record]:
    rows = db.execute(
        "SELECT * FROM records WHERE run_id = ? AND test_id IS ? ORDER BY seq", (run_id, test_id)
    )
    return [to_record(row) for row in rows]


def to_record(row: sqlite3.Row) -> Record:
    values = dict(row)
    del values["run_id"]
    values["attributes"] = json.loads(values["attributes"])
    return Record(**values)


def iso(wall_time: float) -> str:
    return datetime.fromtimestamp(wall_time, timezone.utc).isoformat(timespec="milliseconds")


def text(body: bytes | None) -> str | None:
    """The body as text, or None if it is binary."""
    if body is None:
        return None
    try:
        return body.decode()
    except UnicodeDecodeError:
        return None


def embed_json(value: object) -> str:
    """JSON that is safe inside a <script> element."""
    return json.dumps(value, separators=(",", ":")).replace("</", "<\\/")
