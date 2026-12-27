"""A directory that tests change and watch, as another application would.

Tests act through write() and delete(). Each action is recorded once it has
succeeded, and its effect is recorded right after it, as an observed change.
So a file that the test writes is always seen to appear, even if the DUT
deletes it before the next check.

A background thread checks the directory and records each file that appears,
changes or disappears. Checks are periodic, so a change that the DUT makes and
undoes before the next check, such as a file that exists only briefly, may be
missed. One check can also see some of the DUT's changes but not others, so
the order of observed changes can differ from the order in which the DUT made
them. Use wait_for_changes() to wait for several changes in any order.
"""

from __future__ import annotations

import fnmatch
import json
import os
import threading
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .channel import DEFAULT_TIMEOUT, Channel, Codec, Compare, Differences, decoded, differences, encoded, similar
from .journal import ExpectationFailed, Journal, Record

CHANGES = ("created", "modified", "deleted")
MAX_CONTENT_BYTES = 1024 * 1024


@dataclass(frozen=True)
class FileChange:
    """A change that the watcher observed. `record` is its journal entry."""

    record: Record

    @property
    def name(self) -> str:
        """The file's name, without its folder."""
        return self.record.attributes["name"]

    @property
    def change(self) -> str:
        """What happened: "created", "modified" or "deleted"."""
        return self.record.type.removeprefix("file.")

    @property
    def content(self) -> bytes | None:
        """The content when the change was observed. None for a deleted file."""
        return self.record.body

    def json(self) -> Any:
        """The content read as JSON. Fails the test if it isn't JSON, or if no
        content was recorded."""
        if self.content is None:
            raise ExpectationFailed(f"no content was recorded for {self.name}")
        try:
            return json.loads(self.content)
        except ValueError as error:
            raise ExpectationFailed(f"{self.name} is not valid JSON: {error}") from error

    def decode(self, codec: Codec) -> Any:
        """The content in another format than JSON."""
        if self.content is None:
            raise ExpectationFailed(f"no content was recorded for {self.name}")
        return decoded(self.content, codec, self.name)


class Directory(Channel):
    """Watches files in `path` whose names match `pattern`.

    As in a shell, names that start with a dot are ignored unless the pattern
    also starts with one. write() uses such a name for its temporary file.
    """

    can_send = True
    can_receive = True

    def __init__(
        self,
        journal: Journal,
        path: str | Path,
        *,
        name: str = "files",
        pattern: str = "*",
        poll_interval: float = 0.01,
    ):
        super().__init__(journal, name)
        self.path = Path(path)
        """The folder it watches."""
        self.pattern = pattern
        self.poll_interval = poll_interval
        self._lock = threading.Lock()  # between the watcher and the test's actions
        self._known = self._scan()
        journal.append(
            "lifecycle",
            "file.snapshot",
            channel=name,
            attributes={
                "path": str(self.path),
                "pattern": pattern,
                "files": sorted(self._known),
            },
        )
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._watch, name=f"{name}-watch")
        self._thread.start()

    def __enter__(self) -> Directory:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    def write(self, name: str, data: bytes | str | Any, *, atomic: bool = True, codec: Codec | None = None) -> Record:
        """Write a file. Data that is not bytes or text is written as JSON.
        With `codec`, any data is written in its format.

        If `atomic` is true, the content goes to a temporary file that is then
        renamed, so a reader never sees part of it.
        """
        target = self._file(name)
        content = encoded(data, codec)

        attributes = {"name": name, "atomic": atomic}
        if not atomic:
            return self._action(lambda: target.write_bytes(content), "file.write", attributes, content)
        temporary = target.with_name(f".{name}.tmp")
        temporary.write_bytes(content)
        return self._action(lambda: temporary.replace(target), "file.write", attributes, content)

    def delete(self, name: str) -> Record:
        """Delete a file, which must exist."""
        return self._action(self._file(name).unlink, "file.delete", {"name": name})

    def names(self) -> list[str]:
        """Return the names of the matching files that exist now."""
        return sorted(self._scan())

    def wait_for_changes(self, names: Iterable[str], change: str, timeout: float = DEFAULT_TIMEOUT) -> list[FileChange]:
        """Wait until each named file has changed in this way, in any order.

        The time limit applies to the whole wait. Returns the changes in the
        order of `names`.
        """
        if change not in CHANGES:
            raise ValueError(f"change must be one of {CHANGES}")
        names = list(names)
        found = self._all(
            "change",
            {f"file {n} {change}": _changed(n, change) for n in names},
            timeout,
            {f"file {n} {change}": _compare_change(n, change) for n in names},
        )
        changes = [FileChange(found[f"file {n} {change}"]) for n in names]
        for c in changes:
            self._result(True, f"file {c.name} {change}", c.record)
        return changes

    def wait_for_change(
        self,
        name: str | None = None,
        change: str | None = None,
        timeout: float = DEFAULT_TIMEOUT,
    ) -> FileChange:
        """Return the next observed change that matches `name` and `change`.

        `change` is "created", "modified" or "deleted". Leave out either
        argument to accept any value. Like other waits, this skips changes
        that do not match, so wait for changes in the order you expect them.
        """
        if change is not None and change not in CHANGES:
            raise ValueError(f"change must be one of {CHANGES}")
        types = {f"file.{change}"} if change else {f"file.{c}" for c in CHANGES}
        what = f"file {name or '(any)'} {change or 'changed'}"
        record = self._next(
            "change",
            what,
            lambda r: r.type in types and name in (None, r.attributes["name"]),
            timeout,
            _compare_change(name, change),
        )
        self._result(True, what, record)
        return FileChange(record)

    def expect_no_change(self, name: str | None = None, change: str | None = None, *, duration: float) -> None:
        """Fail if a matching change is observed within `duration` seconds.

        Changes already observed, but not yet returned by wait_for_change(),
        also count.
        """
        if change is not None and change not in CHANGES:
            raise ValueError(f"change must be one of {CHANGES}")
        types = {f"file.{change}"} if change else {f"file.{c}" for c in CHANGES}
        self._absent(
            "change",
            f"no file {name or '(any)'} {change or 'changed'}",
            lambda r: r.type in types and name in (None, r.attributes["name"]),
            duration,
        )

    def close(self) -> None:
        """Stop watching, after recording any changes not yet observed."""
        self._stop.set()
        self._thread.join()
        with self._lock:
            self._check()

    def _file(self, name: str) -> Path:
        if not name or name in (".", "..") or "/" in name or os.sep in name:
            raise ValueError(f"not a file name in {self.path}: {name!r}")
        return self.path / name

    def _action(
        self,
        action: Callable[[], object],
        type: str,
        attributes: dict[str, Any],
        content: bytes | None = None,
    ) -> Record:
        """Carry out and record an action, then record its effect on the file."""
        name = attributes["name"]
        with self._lock:
            record = self.journal.append_after(
                action,
                "message",
                type,
                channel=self.name,
                direction="outbound",
                attributes=attributes,
                body=content,
            )
            self._check_one(name, content)
            return record

    def _watch(self) -> None:
        try:
            while not self._stop.wait(self.poll_interval):
                with self._lock:
                    self._check()
        except Exception as error:
            self.journal.fail(error)

    def _check_one(self, name: str, written: bytes | None) -> None:
        """Record the effect of the test's own action on one file.

        If the DUT already deleted a file that the test wrote, the file is
        recorded as created, with the written content, and then deleted.
        """
        try:
            stat = os.stat(self.path / name, follow_symlinks=False)
            now = (stat.st_ino, stat.st_size, stat.st_mtime_ns)
        except FileNotFoundError:
            now = None
        before = self._known.get(name)
        if written is not None and now is None:
            # The DUT deleted it before the check: record that it existed.
            self._observed(
                "created" if before is None else "modified", name, content=written,
                seen="written by the test, deleted before it could be checked",
            )  # fmt: skip
            self._observed("deleted", name)
        elif now != before:
            if now is None:
                self._observed("deleted", name)
            elif before is None:
                self._observed("created", name)
            else:
                self._observed("modified", name, replaced=before[0] != now[0])
        if now is None:
            self._known.pop(name, None)
        else:
            self._known[name] = now

    def _scan(self) -> dict[str, tuple[int, int, int]]:
        found = {}
        with os.scandir(self.path) as entries:
            for entry in entries:
                if entry.name.startswith(".") and not self.pattern.startswith("."):
                    continue
                if not fnmatch.fnmatchcase(entry.name, self.pattern):
                    continue
                try:
                    if not entry.is_file(follow_symlinks=False):
                        continue
                    stat = entry.stat(follow_symlinks=False)
                except FileNotFoundError:
                    continue  # deleted while scanning
                found[entry.name] = (stat.st_ino, stat.st_size, stat.st_mtime_ns)
        return found

    def _check(self) -> None:
        current = self._scan()
        for name in sorted(self._known.keys() | current.keys()):
            before, now = self._known.get(name), current.get(name)
            if before == now:
                continue
            if now is None:
                self._observed("deleted", name)
            elif before is None:
                self._observed("created", name)
            else:
                # A different inode means another file was renamed over it.
                self._observed("modified", name, replaced=before[0] != now[0])
        self._known = current

    def _observed(self, change: str, name: str, content: bytes | None = None, **attributes: Any) -> None:
        attributes = {"name": name, **attributes}
        if change != "deleted" and content is None:
            try:
                with open(self.path / name, "rb") as file:
                    content = file.read(MAX_CONTENT_BYTES + 1)
            except FileNotFoundError:
                attributes["content"] = "file disappeared before it could be read"
            else:
                if len(content) > MAX_CONTENT_BYTES:
                    content = content[:MAX_CONTENT_BYTES]
                    attributes["truncated"] = True
        self.journal.append(
            "message",
            f"file.{change}",
            channel=self.name,
            attributes=attributes,
            body=content,
        )


def _compare_change(name: str | None, change: str | None) -> Compare:
    """Close: another change to the file, or this change to one named much like it."""
    wanted = {k: v for k, v in (("name", name), ("change", change)) if v is not None}

    def compare(r: Record) -> Differences | None:
        observed = r.type.removeprefix("file.")
        if observed not in CHANGES:
            return None
        differing = differences(wanted, {"name": r.attributes["name"], "change": observed})
        other_file = "name" in differing and ("change" in differing or not similar(name, r.attributes["name"]))
        return None if other_file else differing

    return compare


def _changed(name: str, change: str) -> Callable[[Record], bool]:
    """Match a record of this change to the file `name`."""
    return lambda r: r.type == f"file.{change}" and r.attributes["name"] == name
