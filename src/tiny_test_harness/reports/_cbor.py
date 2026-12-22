"""Decode CBOR (RFC 8949) for showing a message body, without a dependency.

    value = decode(data)    # ValueError if data isn't one well-formed item

Byte strings become "h'…'" text, as CBOR's diagnostic notation writes
them, or, when they hold CBOR themselves, its value under "<<CBOR>>"; map
keys become text, so the result can be shown as JSON. A tag
becomes {"tag(N)": value}. Indefinite lengths are refused: the bodies this
shows come from small devices, which use definite ones. The decoder is
bounded: nesting is limited to MAX_DEPTH, and every length is checked
against the bytes that are left, so malformed input fails fast.
"""

from __future__ import annotations

import math
import struct
from typing import Any

MAX_DEPTH = 32


def decode(data: bytes) -> Any:
    """The one CBOR item that data holds, all of it."""
    value, end = _item(data, 0, 0)
    if end != len(data):
        raise ValueError(f"{len(data) - end} bytes after the item")
    return value


def _argument(data: bytes, pos: int, info: int) -> tuple[int, int]:
    if info < 24:
        return info, pos
    if info > 27:
        raise ValueError("indefinite length or reserved value")
    size = 1 << (info - 24)
    if pos + size > len(data):
        raise ValueError("truncated")
    return int.from_bytes(data[pos : pos + size], "big"), pos + size


def _item(data: bytes, pos: int, depth: int) -> tuple[Any, int]:
    if depth > MAX_DEPTH:
        raise ValueError("nested too deeply")
    if pos >= len(data):
        raise ValueError("truncated")
    major, info = data[pos] >> 5, data[pos] & 0x1F
    pos += 1
    if major == 7:
        return _simple(data, pos, info)
    n, pos = _argument(data, pos, info)
    if major == 0:
        return n, pos
    if major == 1:
        return -1 - n, pos
    if major in (2, 3):
        if pos + n > len(data):
            raise ValueError("truncated")
        raw = data[pos : pos + n]
        if major == 3:
            return raw.decode(), pos + n
        return _bytes(raw, depth), pos + n
    if major == 4:
        if n > len(data) - pos:  # each item takes a byte at least
            raise ValueError("truncated")
        items = []
        for _ in range(n):
            value, pos = _item(data, pos, depth + 1)
            items.append(value)
        return items, pos
    if major == 5:
        if 2 * n > len(data) - pos:
            raise ValueError("truncated")
        out: dict[str, Any] = {}
        for _ in range(n):
            key, pos = _item(data, pos, depth + 1)
            value, pos = _item(data, pos, depth + 1)
            out[key if isinstance(key, str) else _key(key)] = value
        return out, pos
    value, pos = _item(data, pos, depth + 1)  # major 6: a tag
    return {f"tag({n})": value}, pos


def _bytes(raw: bytes, depth: int) -> Any:
    """A byte string: its CBOR if it holds one map or array, as
    {"<<CBOR>>": value}, after the diagnostic notation's <<…>>; else
    "h'…'"."""
    if raw and raw[0] >> 5 in (4, 5):
        try:
            value, end = _item(raw, 0, depth + 1)
        except (ValueError, UnicodeDecodeError):
            pass
        else:
            if end == len(raw):
                return {"<<CBOR>>": value}
    return "h'" + raw.hex() + "'"


def _key(key: Any) -> str:
    return str(key).lower() if isinstance(key, bool) else str(key)


def _simple(data: bytes, pos: int, info: int) -> tuple[Any, int]:
    if info in (20, 21):
        return info == 21, pos
    if info in (22, 23):
        return None, pos  # null, and undefined, which JSON hasn't
    sizes = {25: (2, ">e"), 26: (4, ">f"), 27: (8, ">d")}
    if info in sizes:
        size, fmt = sizes[info]
        if pos + size > len(data):
            raise ValueError("truncated")
        value = struct.unpack(fmt, data[pos : pos + size])[0]
        return (value if math.isfinite(value) else str(value)), pos + size
    raise ValueError("unsupported simple value")
