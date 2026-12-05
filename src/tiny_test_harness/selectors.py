"""Record selectors: small dictionaries that describe which records to match.

Used by expect_sequence() in tests, and by the performance report's
latencies.toml. Keys:

    type, channel, direction   exact values
    topic                      an MQTT filter, with + and #
    event, status              a log event's name, an HTTP status
    target, name               shell patterns for an HTTP target, a file name
    body                       a dictionary of JSON body fields and their values
"""

from __future__ import annotations

import fnmatch
import json
from typing import Any

from .journal import Record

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


def describe(selector: dict[str, Any]) -> str:
    return " ".join(
        f"{k}={json.dumps(v, separators=(',', ':')) if isinstance(v, dict) else v}"
        for k, v in selector.items()
    )
