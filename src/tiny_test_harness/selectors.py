"""Record selectors: small dictionaries that describe which records to match.

Used by expect_sequence() in tests, and by the performance report's
latencies.toml. Keys:

    type, channel, direction   exact values
    topic                      an MQTT filter, with + and #
    event, status              a log event's name, an HTTP status
    target, name               shell patterns for an HTTP target, a file name
    body                       a dictionary of body fields and their values, in
                               JSON, or in the format of a step's codec
"""

from __future__ import annotations

import fnmatch
import json
from collections.abc import Iterator
from typing import Any

from .channel import MISSING, Codec, Differences, decoded, similar
from .journal import ExpectationFailed, Record

KEYS = ("type", "channel", "direction", "topic", "event", "status", "target", "name", "body")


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
    """A field for pairing records: "channel", a JSON body field or an attribute."""
    if key == "channel":
        return r.channel
    body = body_json(r)
    return body[key] if key in body else r.attributes.get(key)


def check(selector: dict[str, Any]) -> dict[str, Any]:
    """Return the selector, or raise ValueError if it has an unknown key."""
    unknown = set(selector) - set(KEYS)
    if unknown:
        raise ValueError(f"unknown selector keys {sorted(unknown)}; use {', '.join(KEYS)}")
    return selector


class _Undecodable:
    """Why a body has no fields, as a failure shows it."""

    def __init__(self, reason: str):
        self.reason = reason

    def __repr__(self) -> str:
        return self.reason


def _body(r: Record, codec: Codec | None) -> dict | _Undecodable:
    if codec is None:
        return body_json(r)
    try:
        value = decoded(r.body or b"", codec, "a body that")
    except ExpectationFailed as error:
        return _Undecodable(str(error))
    if isinstance(value, dict):
        return value
    return _Undecodable(f"{codec.name} that holds {type(value).__name__}, not a dictionary")


def storable(value: Any) -> Any:
    """A selector's value for the journal, which stores JSON. What a codec
    has and JSON hasn't, such as bytes, becomes its repr()."""
    if isinstance(value, dict):
        return {k if isinstance(k, str) else repr(k): storable(v) for k, v in value.items()}
    if isinstance(value, list | tuple):
        return [storable(v) for v in value]
    return value if value is None or isinstance(value, str | int | float) else repr(value)


def _unmet(r: Record, selector: dict[str, Any], codec: Codec | None = None) -> Iterator[tuple[str, Any, Any]]:
    """Each part of the selector that the record doesn't match, and what it has."""
    a = r.attributes
    for key, want in selector.items():
        if key in ("type", "channel", "direction"):
            if getattr(r, key) != want:
                yield key, want, getattr(r, key)
        elif key == "topic":
            if not topic_matches(want, str(a.get("topic", ""))):
                yield key, want, a.get(key, MISSING)
        elif key in ("event", "status"):
            if a.get(key) != want:
                yield key, want, a.get(key, MISSING)
        elif key in ("target", "name"):
            if not fnmatch.fnmatchcase(str(a.get(key, "")), want):
                yield key, want, a.get(key, MISSING)
        elif key == "body":
            body = _body(r, codec)
            if isinstance(body, _Undecodable):
                yield key, want, body
                continue
            for k, v in want.items():
                if body.get(k) != v:
                    yield f"body {k}", v, body.get(k, MISSING)
        else:
            raise ValueError(f"unknown selector key {key!r}")


def matches(r: Record, selector: dict[str, Any], codec: Codec | None = None) -> bool:
    return next(_unmet(r, selector, codec), None) is None


def _compare(r: Record, selector: dict[str, Any], codec: Codec | None = None) -> Differences | None:
    """How the record differs from the selector, or None if it isn't close:
    of another type, another event, or alike in nothing but its type."""
    differing = {key: (want, got) for key, want, got in _unmet(r, selector, codec)}
    if "type" in differing or ("event" in differing and not similar(*differing["event"])):
        return None
    if any(got is MISSING for name, (_, got) in differing.items() if not name.startswith("body ")):
        return None
    parts = {name.split(" ")[0] for name in differing}
    return differing if len(parts) <= 1 or set(selector) - parts - {"type", "direction"} else None


def describe(selector: dict[str, Any]) -> str:
    return " ".join(
        f"{k}={json.dumps(storable(v), separators=(',', ':')) if isinstance(v, dict) else v}"
        for k, v in selector.items()
    )
