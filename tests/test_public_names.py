"""Tests that the public API is what docs/maintaining.md, section 1, says."""

from __future__ import annotations

import importlib
import re
from pathlib import Path

import tiny_test_harness

DOCUMENT = Path(__file__).parents[1] / "docs" / "maintaining.md"


def documented_modules() -> set[str]:
    row = next(line for line in DOCUMENT.read_text().splitlines() if line.startswith("| Python API |"))
    listed = re.search("of its modules (.*?);", row)
    assert listed
    modules = set(re.findall(r"`(\w+)`", listed[1]))
    assert len(modules) >= 13, "the row in the document reads differently now"
    return modules


def test_every_public_name_exists_and_is_listed_once():
    for name in ("", *(f".{m}" for m in sorted(documented_modules()))):
        module = importlib.import_module(f"tiny_test_harness{name}")  # each must have a list
        assert len(set(module.__all__)) == len(module.__all__), module
        for public in module.__all__:
            assert hasattr(module, public) and not public.startswith("_"), f"{module.__name__}.{public}"


def test_what_the_package_exports_from_a_public_module_is_public_there_too():
    for name in tiny_test_harness.__all__:
        origin = getattr(getattr(tiny_test_harness, name), "__module__", "")
        if origin.removeprefix("tiny_test_harness.") in documented_modules():
            assert name in importlib.import_module(origin).__all__, f"{origin}.{name}"
