"""Ordered record of everything that happens in a run, stored in SQLite.

Each record is committed before anyone waiting on the journal can see it.

Secrets are removed before a record is stored or seen by tests (REC-9). PEM
private keys are always removed, and tests can name other secrets with
add_secret(), which also cleans what the run's metadata says already. Where
something was removed, the text says so, and the record's
`removed` attribute lists what. Secrets in other encodings, such as a key in
binary DER form or a password in base64, are not recognised.
"""

from __future__ import annotations

import gc
import json
import re
import sqlite3
import threading
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

# Each entry upgrades the database from the previous version.
_MIGRATIONS = {
    1: """
CREATE TABLE runs (
    run_id      TEXT PRIMARY KEY,
    started_at  REAL NOT NULL,
    finished_at REAL              -- NULL: still running, or incomplete
);
CREATE TABLE records (
    run_id        TEXT NOT NULL REFERENCES runs(run_id),
    seq           INTEGER NOT NULL,
    test_id       TEXT,
    channel       TEXT,
    connection_id TEXT,
    kind          TEXT NOT NULL,  -- message, lifecycle or result
    type          TEXT NOT NULL,
    direction     TEXT,           -- inbound or outbound, for messages
    wall_time     REAL NOT NULL,
    mono_time     REAL NOT NULL,
    attributes    TEXT NOT NULL,  -- JSON
    body          BLOB,
    related_to    INTEGER,        -- seq of a record in the same run
    PRIMARY KEY (run_id, seq)
);
""",
    2: """
CREATE TABLE tests (
    run_id      TEXT NOT NULL REFERENCES runs(run_id),
    test_id     TEXT NOT NULL,
    started_at  REAL NOT NULL,
    finished_at REAL,
    outcome     TEXT,             -- see OUTCOMES. NULL: the test did not finish
    message     TEXT,             -- why the test did not pass
    PRIMARY KEY (run_id, test_id)
);
""",
    3: """
-- What a run tested: label, DUT version, commit, host... (JSON object)
ALTER TABLE runs ADD COLUMN metadata TEXT NOT NULL DEFAULT '{}';
""",
    4: """
-- The DUT a record is from or about (DEV-7). NULL: none was set.
ALTER TABLE records ADD COLUMN dut_id TEXT;
""",
}
SCHEMA_VERSION = max(_MIGRATIONS)
OUTCOMES = ("passed", "failed", "inconclusive", "error", "skipped")
SETTLE_EVERY = 2_000  # records
_PRIVATE_KEY = re.compile(rb"-----BEGIN ([A-Z0-9 ]*)PRIVATE KEY-----.*?-----END \1PRIVATE KEY-----", re.DOTALL)


class HarnessError(Exception):
    """The harness or its environment failed, so the test proves nothing."""


class ExpectationFailed(AssertionError):
    """The DUT did not do what the test expected."""


class Inconclusive(Exception):
    """The evidence doesn't settle what the test asks, so it can't pass.

    Not an ExpectationFailed: the DUT may have done nothing wrong. Tests can
    raise it themselves."""


@dataclass(frozen=True)
class Record:
    """One thing that happened during a run, as the journal keeps it.

    - `seq` is its place in the run, from 1. `kind` is "message", "lifecycle"
      or "result", and `type` says what it is, such as "http.request".
    - `wall_time` is in seconds since 1970, for people to read. `mono_time` is
      from a clock that is never set, so measure durations with it.
    - `test_id`, `channel`, `connection_id` and `dut_id` say where it belongs,
      or are None. `direction` is "inbound" to the harness or "outbound" from
      it, or None.
    - `attributes` holds the details, which depend on the type, and `body` the
      payload, if there is one. Secrets have been removed from both.
    - `related_to` is the `seq` of the record that this one is about."""

    seq: int
    kind: str
    type: str
    wall_time: float
    mono_time: float
    test_id: str | None = None
    channel: str | None = None
    connection_id: str | None = None
    direction: str | None = None
    attributes: dict[str, Any] = field(default_factory=dict)
    body: bytes | None = None
    related_to: int | None = None
    dut_id: str | None = None


class Journal:
    """The records of one run, in memory and in an SQLite database.

    Channels add the records, and tests read them with `records()` and
    `wait()`. Any thread may use it. The pytest plugin's `journal` fixture
    provides one for the run. A database can hold several runs, and `run_id`
    tells them apart."""

    def __init__(self, path: str | Path):
        self.run_id = uuid.uuid4().hex[:12]
        """Tells this run from others in the same database."""
        self.test_id: str | None = None
        """The test that runs now, or None between tests."""
        self.dut_id: str | None = None
        """The DUT that records are about now, or None: see set_dut()."""
        self._records: list[Record] = []
        self._changed = threading.Condition()
        self._error: BaseException | None = None
        self._secrets: list[tuple[bytes, str]] = []
        self._settled = False
        self.metadata: dict[str, Any] = {}
        """What the run tested and where. Change it with set_metadata()."""
        self.path = Path(path)
        """The database's file."""
        self._db = sqlite3.connect(path, check_same_thread=False)
        try:
            self._open_schema(path)
            self._execute(
                "INSERT INTO runs (run_id, started_at) VALUES (?, ?)",
                (self.run_id, time.time()),
            )
        except BaseException:
            self._db.close()
            raise
        self._settle()  # now, as the first time takes longest: no device waits yet

    def _open_schema(self, path: str | Path) -> None:
        version = self._db.execute("PRAGMA user_version").fetchone()[0]
        if version > SCHEMA_VERSION:
            raise HarnessError(f"{path}: unsupported schema version {version}")
        for new in range(version + 1, SCHEMA_VERSION + 1):
            self._db.executescript(f"BEGIN; {_MIGRATIONS[new]} PRAGMA user_version = {new}; COMMIT;")
        self._db.execute("PRAGMA journal_mode = WAL")
        self._db.execute("PRAGMA synchronous = NORMAL")

    @property
    def last_seq(self) -> int:
        """The `seq` of the latest record, or 0 if there is none yet."""
        with self._changed:
            return len(self._records)

    def add_secret(self, value: str | bytes, label: str = "secret") -> None:
        """Remove `value` from all later records, wherever it appears, and
        from the run's metadata, which is stored before a test can name its
        secrets. Earlier records keep it."""
        secret = value.encode() if isinstance(value, str) else bytes(value)
        if not secret:
            raise ValueError("a secret cannot be empty")
        with self._changed:
            self._secrets.append((secret, label))
            removed: set[str] = set()
            cleaned = self._scrub_value(self.metadata, removed)
            if removed:
                self.metadata = cleaned
                self._store_metadata()

    def _scrub(self, data: bytes, removed: set[str]) -> bytes:
        def key(match: re.Match[bytes]) -> bytes:
            removed.add("private key")
            return b"[removed: private key]"

        data = _PRIVATE_KEY.sub(key, data)
        for secret, label in self._secrets:
            if secret in data:
                removed.add(label)
                data = data.replace(secret, f"[removed: {label}]".encode())
        return data

    def _scrub_value(self, value: Any, removed: set[str]) -> Any:
        if isinstance(value, str):
            if "PRIVATE KEY" not in value and not any(s.decode("utf-8", "ignore") in value for s, _ in self._secrets):
                return value
            return self._scrub(value.encode("utf-8", "surrogateescape"), removed).decode("utf-8", "surrogateescape")
        if isinstance(value, dict):
            return {k: self._scrub_value(v, removed) for k, v in value.items()}
        if isinstance(value, (list, tuple)):
            return [self._scrub_value(v, removed) for v in value]
        return value

    def append(self, kind: str, type: str, **fields: Any) -> Record:
        """Store a record, then make it visible to waiting tests."""
        wall_time, mono_time = time.time(), time.monotonic()
        with self._changed:
            removed: set[str] = set()
            if fields.get("body") is not None:
                fields["body"] = self._scrub(fields["body"], removed)
            if fields.get("attributes"):
                fields["attributes"] = self._scrub_value(fields["attributes"], removed)
            if removed:
                fields["attributes"] = {**fields.get("attributes", {}), "removed": sorted(removed)}
            r = Record(
                seq=len(self._records) + 1,
                kind=kind,
                type=type,
                wall_time=wall_time,
                mono_time=mono_time,
                test_id=self.test_id,
                dut_id=fields.pop("dut_id", self.dut_id),
                **fields,
            )
            self._execute(
                "INSERT INTO records (run_id, seq, test_id, channel, connection_id, kind, type, direction,"
                " wall_time, mono_time, attributes, body, related_to, dut_id) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    self.run_id, r.seq, r.test_id, r.channel, r.connection_id,
                    r.kind, r.type, r.direction, r.wall_time, r.mono_time,
                    json.dumps(r.attributes), r.body, r.related_to, r.dut_id,
                ),
            )  # fmt: skip
            self._records.append(r)
            self._changed.notify_all()
            if r.seq % SETTLE_EVERY == 0:
                self._settle()
            return r

    def _settle(self) -> None:
        """Keep Python's garbage collector from looking through old records.

        The journal keeps every record, so there is nothing to collect among
        them, but each full collection looked at them all, and stopped every
        thread meanwhile: for 0.9 s at 800,000 records, which a device sees
        as a server that answers late (QUA-2). So the collector sets aside
        what is in use now, records and all else, until close(). Collecting
        first keeps garbage from being set aside with it. The first time takes
        longest, about 10 ms, as it looks through all that Python has loaded.
        """
        if gc.isenabled():  # otherwise there are no such pauses
            gc.collect()
            gc.freeze()
            self._settled = True

    def append_after(self, action: Callable[[], object], kind: str, type: str, **fields: Any) -> Record:
        """Carry out an action, then record it if it succeeded.

        No other record can be added while the action runs, so nothing that
        the action causes can appear in the journal before it. The action must
        therefore be quick, and must not wait for anything that needs the
        journal. If it raises an exception, nothing is recorded.
        """
        with self._changed:
            action()
            return self.append(kind, type, **fields)

    def set_metadata(self, **fields: Any) -> None:
        """Describe the run, for reports: what it tested and where.

        Fields merge with earlier ones. Values must be JSON. Secrets are
        removed, as from records.
        """
        with self._changed:
            removed: set[str] = set()
            self.metadata.update(self._scrub_value(fields, removed))
            self._store_metadata()

    def _store_metadata(self) -> None:
        self._execute(
            "UPDATE runs SET metadata = ? WHERE run_id = ?",
            (json.dumps(self.metadata, sort_keys=True), self.run_id),
        )

    def section(self, title: str) -> Record:
        """Mark the start of a named part of a test, for reports to show."""
        return self.append("lifecycle", "test.section", attributes={"title": title})

    def set_dut(self, dut_id: str | None) -> None:
        """Name the DUT that the following records are from or about, such
        as its serial number, until it is set to None (DEV-7). Every record
        appended meanwhile carries it as `dut_id`, unless it names its own.

        One DUT at a time: naming another while one is set is a HarnessError.
        DUT adapters that the configuration builds set it themselves
        (device.py)."""
        with self._changed:
            if dut_id is not None and self.dut_id is not None and dut_id != self.dut_id:
                raise HarnessError(f"the DUT is already {self.dut_id!r}: one DUT at a time, not also {dut_id!r}")
            self.dut_id = dut_id

    def start_test(self, test_id: str) -> None:
        """Store that a test started, and link the following records to it."""
        with self._changed:
            self._execute(
                "INSERT INTO tests (run_id, test_id, started_at) VALUES (?, ?, ?)",
                (self.run_id, test_id, time.time()),
            )
            self.test_id = test_id

    def finish_test(self, outcome: str, message: str | None = None) -> None:
        """Store the outcome of the current test."""
        if outcome not in OUTCOMES:
            raise ValueError(f"unknown outcome {outcome!r}")
        with self._changed:
            if self.test_id is None:
                raise HarnessError("no test has been started")
            self._execute(
                "UPDATE tests SET finished_at = ?, outcome = ?, message = ? WHERE run_id = ? AND test_id = ?",
                (time.time(), outcome, message, self.run_id, self.test_id),
            )
            self.test_id = None

    def _execute(self, sql: str, parameters: tuple) -> None:
        """Commit one statement. Any failure makes the run invalid."""
        try:
            with self._db:
                self._db.execute(sql, parameters)
        except Exception as error:
            self.fail(error)
            raise HarnessError(f"could not store data: {error}") from error

    def fail(self, error: BaseException) -> None:
        """Report a background failure. The first one makes the run invalid."""
        with self._changed:
            self._error = self._error or error
            self._changed.notify_all()

    def check(self) -> None:
        """Raise HarnessError if anything has failed in the background."""
        with self._changed:
            if self._error:
                raise HarnessError(f"harness failed: {self._error!r}") from self._error

    def records(self, after: int = 0) -> list[Record]:
        """Return the records with a higher seq than `after`."""
        with self._changed:
            return self._records[after:]

    def wait(self, match: Callable[[Record], bool], *, after: int, timeout: float) -> Record | None:
        """Return the first match after seq `after`, or None on timeout.

        Matching does not remove the record. The timeout starts at this call.
        """
        deadline = time.monotonic() + timeout
        with self._changed:
            while True:
                self.check()
                for record in self._records[after:]:
                    if match(record):
                        return record
                after = len(self._records)
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return None
                self._changed.wait(remaining)

    def close(self) -> None:
        """Close the database. The run is marked finished only if nothing failed."""
        with self._changed:
            try:
                if not self._error:
                    self._execute(
                        "UPDATE runs SET finished_at = ? WHERE run_id = ?",
                        (time.time(), self.run_id),
                    )
            finally:
                self._db.close()
                if self._settled:
                    gc.unfreeze()


def format_timeline(records: list[Record]) -> str:
    """The records as text, one line each, as failures show them. Times are
    in seconds from the first of `records`, and long bodies are cut."""
    if not records:
        return "  (no records)"
    start = records[0].mono_time
    arrows = {"inbound": "<-", "outbound": "->"}
    lines = []
    for r in records:
        details = " ".join(
            f"{key}={value}" for key, value in r.attributes.items() if key != "headers" and value is not None
        )
        if r.body:
            details += f" body={r.body[:80]!r}" + ("..." if len(r.body) > 80 else "")
        if r.related_to:
            details += f" (see #{r.related_to})"
        lines.append(
            f"  #{r.seq:<4} +{r.mono_time - start:7.3f}s "
            f"{arrows.get(r.direction or '', '  ')} "
            f"{r.connection_id or r.channel or '-':<10} {r.type:<22} {details}".rstrip()
        )
    return "\n".join(lines)
