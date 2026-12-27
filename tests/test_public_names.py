"""Tests that the public API is what docs/maintaining.md, section 1, says."""

from __future__ import annotations

import ast
import importlib
import inspect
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


def undescribed(source: str, public: set[str]) -> list[str]:
    """The public names defined in `source` without a description: a
    docstring, or for a constant, a string after it or a `#:` comment before.
    A method that overrides a described one still needs its own."""
    lines = source.splitlines()
    body = ast.parse(source).body
    found = []
    for node, after in zip(body, [*body[1:], None], strict=True):
        if isinstance(node, ast.FunctionDef | ast.ClassDef) and node.name in public:
            members = node.body if isinstance(node, ast.ClassDef) else []
            methods = [m for m in members if isinstance(m, ast.FunctionDef) and not m.name.startswith("_")]
            found += [node.name] if not ast.get_docstring(node) else []
            found += [f"{node.name}.{m.name}" for m in methods if not ast.get_docstring(m)]
        elif isinstance(node, ast.Assign | ast.AnnAssign):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            string = isinstance(after, ast.Expr) and isinstance(after.value, ast.Constant)
            if not string and not lines[node.lineno - 2].startswith("#:"):
                found += [t.id for t in targets if isinstance(t, ast.Name) and t.id in public]
    return found


def test_every_public_name_has_a_description():
    exported = set(tiny_test_harness.__all__)
    modules = documented_modules()
    missing = []
    for path in sorted(Path(tiny_test_harness.__file__).parent.glob("*.py")):
        public = set(exported)
        if path.stem in modules:
            public |= set(importlib.import_module(f"tiny_test_harness.{path.stem}").__all__)
        missing += [f"{path.name}: {name}" for name in undescribed(path.read_text(), public)]
    assert not missing, "describe what each does for a test's author:\n" + "\n".join(missing)


def test_a_missing_description_is_found():
    source = inspect.cleandoc("""
        #: Described.
        ONE = 1
        TWO = 2
        THREE = 3
        'Described.'
        def plain(): ...
        def other(): ...
        class Thing:
            'Described.'
            def method(self): ...
            def described(self):
                'Described.'
            def _internal(self): ...
    """)
    public = {"ONE", "TWO", "THREE", "plain", "Thing"}
    assert undescribed(source, public) == ["TWO", "plain", "Thing.method"]
