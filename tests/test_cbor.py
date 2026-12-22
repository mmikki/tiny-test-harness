"""The reports' CBOR decoder (reports/_cbor.py): every major type, CBOR
held in a byte string, and malformed input refused fast."""

from __future__ import annotations

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from tiny_test_harness.reports import _cbor, sequence


@pytest.mark.parametrize(
    ("hex_", "value"),
    [
        ("00", 0),
        ("17", 23),
        ("1818", 24),
        ("190100", 256),
        ("1a000f4240", 1000000),
        ("1b000000e8d4a51000", 1000000000000),
        ("20", -1),
        ("3863", -100),
        ("4401020304", "h'01020304'"),
        ("6449455446", "IETF"),
        ("83010203", [1, 2, 3]),
        ("a201020304", {"1": 2, "3": 4}),
        ("a1f501", {"true": 1}),
        ("f4", False),
        ("f5", True),
        ("f6", None),
        ("f7", None),
        ("f93c00", 1.0),
        ("fa47c35000", 100000.0),
        ("fb3ff199999999999a", 1.1),
        ("f97c00", "inf"),
        ("c11a514b67b0", {"tag(1)": 1363896240}),
        ("4382a0a0", {"<<CBOR>>": [{}, {}]}),  # CBOR in a byte string
        ("4282a0", "h'82a0'"),  # looks like it, but isn't one whole item
    ],
)
def test_decodes_every_major_type(hex_, value):
    assert _cbor.decode(bytes.fromhex(hex_)) == value


@pytest.mark.parametrize(
    "hex_",
    [
        "",  # nothing
        "18",  # an argument cut short
        "1c",  # a reserved additional value
        "5f",  # an indefinite length
        "45010203",  # a byte string cut short
        "84010203",  # an array cut short
        "a2010203",  # a map cut short
        "0000",  # bytes after the item
        "62c328",  # text that isn't UTF-8
        "f8",  # a simple value in the next byte: unsupported
        "fa0000",  # a float cut short
        "81" * 40 + "00",  # nested too deeply
        "9bffffffffffffffff",  # a length far beyond the data
    ],
)
def test_refuses_malformed_input(hex_):
    with pytest.raises(ValueError):
        _cbor.decode(bytes.fromhex(hex_))


@settings(max_examples=2000, deadline=None)
@given(st.binary(max_size=64))
def test_any_bytes_decode_or_are_refused(data):
    try:
        _cbor.decode(data)
    except ValueError:
        pass
    sequence.describe_body(data)  # never raises
