"""docs/api-reference.md, as scripts/api_reference.py writes it, says what the
code does: its signatures are the running code's, and nothing public is left
out. `scripts/check.sh lint` checks that the page itself is up to date."""

from __future__ import annotations

import ast
import dataclasses
import importlib
import importlib.util
import inspect
import re
import sys
from datetime import timedelta
from pathlib import Path

import pytest

import tiny_test_harness

ROOT = Path(__file__).parents[1]
spec = importlib.util.spec_from_file_location("api_reference", ROOT / "scripts" / "api_reference.py")
assert spec and spec.loader
api_reference = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = api_reference  # where dataclass looks for it
spec.loader.exec_module(api_reference)

ENTRY = r"^#{4,5} (?:class )?([\w.]+)(\(\))?\n\n(?:`from (\S+) import \w+`\n\n)?```python\n(.*?)\n```"


@pytest.fixture(scope="module")
def page() -> str:
    return api_reference.Reference(api_reference.SOURCE).page()


def entries(page: str) -> list[tuple[str, object, str]]:
    """Each name on the page with a signature, the running code's object, and
    the signature as it is on the page."""
    found = []
    place = None
    for name, _, imported, shown in re.findall(ENTRY, page, re.M | re.S):
        place = imported or place  # a method has the place of its class
        item: object = importlib.import_module(place)
        for part in name.split("."):
            item = inspect.getattr_static(item, part)
        found.append((name, item, shown))
    return found


def public_names() -> dict[str, object]:
    found = {name: getattr(tiny_test_harness, name) for name in tiny_test_harness.__all__}
    package = Path(tiny_test_harness.__file__).parent
    for path in package.rglob("[!_]*.py"):
        if "__all__" in path.read_text():
            name = ".".join(path.relative_to(package).with_suffix("").parts)
            module = importlib.import_module(f"tiny_test_harness.{name}")
            found |= {name: getattr(module, name) for name in module.__all__}
    return found


def value(default: ast.expr) -> object:
    """A default as the page has it: values, sums of them, and names that
    the reader can look up: the public ones, and `timedelta`. Any other name is a NameError."""
    return eval(ast.unparse(default), {"__builtins__": {}, "timedelta": timedelta, **public_names()})


def parameters(shown: str) -> dict[str, tuple[str, object]]:
    """The names, kinds and defaults in a signature on the page."""
    call = re.sub(r"^[\w.]+\(", "def f(", shown, count=1)
    args = ast.parse(f"{call}: ...").body[0].args
    empty = inspect.Parameter.empty
    positional = [empty] * (len(args.args) - len(args.defaults)) + [value(d) for d in args.defaults]
    found = {a.arg: ("positional", d) for a, d in zip(args.args, positional, strict=True)}
    if args.vararg:
        found[args.vararg.arg] = ("*", empty)
    found |= {
        a.arg: ("keyword", empty if d is None else value(d))
        for a, d in zip(args.kwonlyargs, args.kw_defaults, strict=True)
    }
    if args.kwarg:
        found[args.kwarg.arg] = ("**", empty)
    return found


def running(item: object) -> dict[str, tuple[str, object]]:
    if isinstance(item, type) and dataclasses.is_dataclass(item) and "__init__" in vars(item):
        made = {f.name: f.default_factory for f in dataclasses.fields(item)}
    else:
        made = {}
    is_method = not isinstance(item, type) and "." in getattr(item, "__qualname__", "")
    if isinstance(item, staticmethod | classmethod):
        is_method, item = isinstance(item, classmethod), item.__func__
    kinds = {
        inspect.Parameter.POSITIONAL_OR_KEYWORD: "positional",
        inspect.Parameter.KEYWORD_ONLY: "keyword",
        inspect.Parameter.VAR_POSITIONAL: "*",
        inspect.Parameter.VAR_KEYWORD: "**",
    }
    found = {}
    for p in list(inspect.signature(item).parameters.values())[1 if is_method else 0 :]:
        factory = made.get(p.name, dataclasses.MISSING)
        if not p.name.startswith("_"):
            found[p.name] = (kinds[p.kind], p.default if factory is dataclasses.MISSING else factory())
    return found


def test_the_signatures_are_the_running_codes(page):
    wrong, checked = [], 0
    for name, item, shown in entries(page):
        if re.match(r"[\w.]+\(", shown):  # not a property or a constant
            checked += 1
            if parameters(shown) != running(item):
                wrong.append((name, parameters(shown), running(item)))
    assert not wrong
    assert checked > 150


def test_every_public_name_is_on_the_page(page):
    shown = {name for name, _, _ in entries(page)} | set(re.findall(r"^#### (?:class )?(\w+)", page, re.M))
    assert public_names().keys() - shown == set()
    assert {"fixture journal", "fixture dut"} <= set(re.findall(r"^#### (fixture \w+)", page, re.M))


def small(tmp_path: Path, monkeypatch, source: str, exports: str = "[]") -> str:
    """The page of a package with one module, `wire`."""
    (tmp_path / "__init__.py").write_text(f"__all__ = {exports}\n")
    (tmp_path / "limits.py").write_text("LIMIT = 2 * 3\nWIDE = LIMIT\n")
    (tmp_path / "wire.py").write_text(inspect.cleandoc(source) + "\n")
    monkeypatch.setattr(api_reference, "GROUPS", {"All": ("wire",)})
    return api_reference.Reference(tmp_path).page()


def test_a_default_is_shown_by_its_value(tmp_path, monkeypatch):
    page = small(
        tmp_path,
        monkeypatch,
        '''
        """Wire."""
        from .limits import WIDE as MOST
        from .limits import LIMIT
        LEAST = -1
        OTHER = object()
        __all__ = ["send"]
        def send(a=MOST, b=LIMIT, c=LEAST, d=OTHER, e=len, *, f: str = "x"):
            """Send."""
        ''',
    )
    assert "send(a=2 * 3, b=2 * 3, c=-1, d=OTHER, e=len, *, f: str = 'x')" in page


@pytest.mark.parametrize(
    ("source", "problem"),
    [
        ('"""Wire."""\n__all__ = ["send"]\ndef send(): ...', "send has no description"),
        ('"""Wire."""\n__all__ = ["LIMIT"]\nLIMIT = 1', "wire.LIMIT has no description"),
        ('"""Wire."""\n__all__ = ["Step"]\nclass Step:\n    "A."\n    def go(self): ...', "Step.go has no description"),
        ('"""Wire."""\n__all__ = ["A", "a"]\nA = 1\n"One."\na = 1\n"Two."', "two headings have the link #a"),
    ],
)
def test_what_would_make_a_bad_page_is_refused(tmp_path, monkeypatch, source, problem):
    with pytest.raises(SystemExit, match=problem):
        small(tmp_path, monkeypatch, source)


def test_a_module_that_no_group_has_is_refused(tmp_path, monkeypatch):
    (tmp_path / "new.py").write_text('"""New."""\n__all__ = ["fresh"]\n\n\ndef fresh():\n    "Fresh."\n')
    with pytest.raises(SystemExit, match="no group in .* has the modules new"):
        small(tmp_path, monkeypatch, '"""Wire."""')


def test_check_finds_a_page_that_is_out_of_date(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(api_reference, "ROOT", tmp_path)
    monkeypatch.setattr(api_reference, "PAGE", tmp_path / "page.md")

    def run(*arguments: str) -> int:
        monkeypatch.setattr(sys, "argv", ["api_reference.py", *arguments])
        return api_reference.main()

    assert run("--check") == 1 and not (tmp_path / "page.md").exists()
    assert "out of date" in capsys.readouterr().out
    assert run() == 0 and run("--check") == 0
    written = (tmp_path / "page.md").read_text()
    (tmp_path / "page.md").write_text(written.replace("open_timeout: float = 5.0", "open_timeout: float = 9.0"))
    assert run("--check") == 1
    assert "-    open_timeout: float = 9.0" in capsys.readouterr().out
