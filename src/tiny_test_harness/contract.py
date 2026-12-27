"""A log contract: which events a device logs, and each one's fields (LOG-4).

The contract is a TOML file, kept with the device's source:

    [contract]
    name = "sensor-gateway"
    version = 1
    envelope = ["time", "seq"] # fields that every event has
    others = ["app.*"]         # events outside this contract: not checked
    sequence = "seq"           # the envelope's field that numbers the events

    [fields]                   # one type for each field name
    time = "string"
    seq = "integer"
    attempt = "integer"
    delay = "number"
    state = "conn_state"       # a value list, below

    [values]
    conn_state = ["idle", "connecting", "connected"]

    [events.connect_failed]
    doc = "A connection attempt failed."
    level = "warning"          # or a list; left out, the level isn't checked
    fields = ["attempt", "delay"]
    optional = ["state"]

Types are string, integer, number, boolean, list and object, or the name of
a value list. An event may also have `types`, which override [fields] for
that event, and an `id`, the number that stands for it in a compact log.

It describes what events mean, not how they are written (D-7), so the same
contract serves a JSON log and a compact one that a decoder reads. An event
that a device had to cut short, and that says so with `truncated: true`, may
lack fields.

`sequence` is for a device that numbers the events it logs, one by one from 0
or 1 at each start. It must count an event before it can lose it. SequenceCheck
then finds the lines that are missing (LOG-7).

`python -m tiny_test_harness.check_log` checks a saved log against a
contract, without a test. logs.py checks one while a test runs (LOG-5).
"""

from __future__ import annotations

import fnmatch
import tomllib
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .journal import HarnessError

__all__ = ["EventRule", "LogContract"]


def _is_integer(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


TYPES: dict[str, Callable[[Any], bool]] = {
    "string": lambda v: isinstance(v, str),
    "integer": _is_integer,
    "number": lambda v: _is_integer(v) or isinstance(v, float),
    "boolean": lambda v: isinstance(v, bool),
    "list": lambda v: isinstance(v, list),
    "object": lambda v: isinstance(v, dict),
}

# Every event may have these, and [fields] doesn't declare them.
_OWN_FIELDS = ("event", "level", "truncated")


@dataclass(frozen=True)
class EventRule:
    """What the contract says about one event: the fields that it always has
    and those that it may have, the levels it is logged at (any, if empty),
    its number and its description."""

    name: str
    required: tuple[str, ...]
    optional: tuple[str, ...]
    types: Mapping[str, str]
    """The type of each of its fields, as in `LogContract.fields`."""
    levels: tuple[str, ...] = ()
    id: int | None = None
    doc: str = ""


class LogContract:
    """A log contract, read from a file with load(), or from its tables."""

    def __init__(self, document: Mapping[str, Any], source: str = "log contract"):
        self._source = source
        self._keys("the file", document, {"contract", "fields", "values", "events"})
        head = self._table(document, "contract")
        self._keys("[contract]", head, {"name", "version", "envelope", "others", "sequence"})
        self.name = head.get("name")
        """The contract's name, from its file."""
        self.version = head.get("version")
        """The contract's version, an integer."""
        if not isinstance(self.name, str) or not self.name:
            self._refuse("[contract] needs a name")
        if not _is_integer(self.version):
            self._refuse("[contract] needs a version, an integer")
        self._others = self._strings(head, "others", "[contract]")

        self.values: dict[str, tuple[str, ...]] = {}
        """The value lists by name: the values that each allows."""
        for name in self._table(document, "values"):
            if name in TYPES:
                self._refuse(f"[values] {name} is the name of a type")
            self.values[name] = self._strings(document["values"], name, "[values]")
        self.fields = self._types(self._table(document, "fields"), "[fields]")
        """The type of each field: a name such as "integer", or a value list's.
        An event may give a field another type: see EventRule."""
        envelope = self._strings(head, "envelope", "[contract]")
        self._sequence: str | None = head.get("sequence")
        if self._sequence is not None and (
            self._sequence not in envelope or self.fields.get(self._sequence) != "integer"
        ):
            self._refuse("[contract] sequence must name an integer field of the envelope")

        self.events: dict[str, EventRule] = {}
        """The events by name, for example to compare with those that the
        firmware's source logs."""
        ids: dict[int, str] = {}
        events = self._table(document, "events")
        for name in events:
            rule = self._rule(name, self._table(events, name), envelope)
            if rule.id is not None and ids.setdefault(rule.id, name) != name:
                self._refuse(f"{ids[rule.id]} and {name} have the same id, {rule.id:#x}")
            self.events[name] = rule

    @classmethod
    def load(cls, path: str | Path) -> LogContract:
        """Read a contract. Raises HarnessError if the file can't be read, or
        isn't a valid contract."""
        try:
            with open(path, "rb") as file:
                document = tomllib.load(file)
        except (OSError, tomllib.TOMLDecodeError) as error:
            raise HarnessError(f"could not read the log contract {path}: {error}") from error
        return cls(document, str(path))

    def __str__(self) -> str:
        return f"{self.name} {self.version}"

    def covers(self, event: str) -> bool:
        """Whether the event is this contract's to check: not one of `others`."""
        return event in self.events or not any(fnmatch.fnmatchcase(event, pattern) for pattern in self._others)

    def problems(self, event: Mapping[str, Any]) -> list[str]:
        """What in a decoded event breaks the contract. Empty if nothing does."""
        name = str(event.get("event"))
        if not self.covers(name):
            return []
        rule = self.events.get(name)
        if rule is None:
            return ["the event is not in the contract"]
        found = []
        if rule.levels and event.get("level") not in rule.levels:
            found.append(f"level is {event.get('level')!r}, not {' or '.join(rule.levels)}")
        if event.get("truncated") is not True:
            found += [f"{field} is missing" for field in rule.required if field not in event]
        for field, value in event.items():
            if field in _OWN_FIELDS:
                continue
            type = rule.types.get(field)
            if type is None:
                found.append(f"{field} is not in the contract")
            elif type in self.values:
                if value not in self.values[type]:
                    found.append(f"{field} is {value!r}, which is not a {type}")
            elif not TYPES[type](value):
                found.append(f"{field} is {value!r}, not {type}")
        return found

    def _check_expected(self, event: str | None, fields: Mapping[str, Any]) -> None:
        """Raise HarnessError if a test asks for what the contract rules out,
        such as an event with a mistyped name: waiting for it could only time
        out, and a check that it is not logged could only pass."""
        if event is None or not self.covers(event):
            return
        rule = self.events.get(event)
        if rule is None:
            raise HarnessError(f"log contract {self} has no event {event!r}")
        for field, value in fields.items():
            if field in _OWN_FIELDS:
                continue
            type = rule.types.get(field)
            if type is None:
                raise HarnessError(f"log contract {self}: event {event} has no field {field!r}")
            if type in self.values and value not in self.values[type]:
                raise HarnessError(f"log contract {self}: {event}'s {field} is never {value!r}, which is not a {type}")

    def _rule(self, name: str, table: Mapping[str, Any], envelope: tuple[str, ...]) -> EventRule:
        where = f"[events.{name}]"
        self._keys(where, table, {"doc", "id", "level", "fields", "optional", "types"})
        required = envelope + self._strings(table, "fields", where)
        optional = self._strings(table, "optional", where)
        types = {**self.fields, **self._types(self._table(table, "types"), where)}
        named = required + optional
        for field in named:
            if named.count(field) > 1:
                self._refuse(f"{where} names {field} twice")
            if field not in types:
                self._refuse(f"{where}: {field} has no type in [fields]")
        for field in self._table(table, "types"):
            if field not in named:
                self._refuse(f"{where} gives a type to {field}, which is not one of its fields")
        level, id = table.get("level", []), table.get("id")
        if id is not None and not _is_integer(id):
            self._refuse(f"{where} id must be an integer")
        return EventRule(
            name=name,
            required=required,
            optional=optional,
            types={field: types[field] for field in named},
            levels=(level,) if isinstance(level, str) else self._strings(table, "level", where),
            id=id,
            doc=str(table.get("doc", "")),
        )

    def _types(self, table: Mapping[str, Any], where: str) -> dict[str, str]:
        for field, type in table.items():
            if field in _OWN_FIELDS:
                self._refuse(f"{where} can't declare {field}, which every event may have")
            if not isinstance(type, str) or (type not in TYPES and type not in self.values):
                self._refuse(f"{where} {field}: {type!r} is neither a type ({', '.join(TYPES)}) nor in [values]")
        return dict(table)

    def _table(self, table: Mapping[str, Any], key: str) -> Mapping[str, Any]:
        value = table.get(key, {})
        if not isinstance(value, Mapping):
            self._refuse(f"{key} must be a table")
        return value

    def _strings(self, table: Mapping[str, Any], key: str, where: str) -> tuple[str, ...]:
        value = table.get(key, [])
        if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
            self._refuse(f"{where} {key} must be a list of strings")
        return tuple(value)

    def _keys(self, where: str, table: Mapping[str, Any], known: set[str]) -> None:
        unknown = sorted(set(table) - known)
        if unknown:
            self._refuse(f"{where} has unknown keys {unknown}; known: {', '.join(sorted(known))}")

    def _refuse(self, problem: str) -> None:
        raise HarnessError(f"{self._source}: {problem}")


class SequenceCheck:
    """Finds missing lines in one log, by the numbers its events have (LOG-7).

    Counting begins at the first number it sees, as reading may have begun
    after the device did. A number that is not higher than the one before
    means that the device started again, or that its counter did: it then
    counts from 0 or 1. An event cut short that lost its number counts as
    present. Lines lost at the end, or just before a start, don't show."""

    def __init__(self, field: str):
        self.field = field
        self.last: int | None = None
        self._unnumbered = 0

    def missing(self, event: Mapping[str, Any]) -> int:
        """How many lines are missing just before this event, the log's next."""
        number = event.get(self.field)
        if not isinstance(number, int) or isinstance(number, bool):
            if event.get("truncated") is True:
                self._unnumbered += 1
            return 0
        last, unnumbered = self.last, self._unnumbered
        self.last, self._unnumbered = number, 0
        if last is None:
            return 0
        return max(0, number - (last if number > last else 0) - 1 - unnumbered)
