#!/usr/bin/env python3
"""Write docs/api-reference.md: every public name, with its signature and its
description, from the source.

    python scripts/api_reference.py            # write it
    python scripts/api_reference.py --check    # fail if it is out of date

The descriptions are the docstrings, the strings after attributes and
constants, and `#:` comments before constants, so change them there. What is
public is what docs/maintaining.md, section 1, says: the names in `__all__`.
The source is parsed, not imported, so this needs no package but Python.

It fails if a public name is defined in a module that no group below has, or if
two headings would have the same link.
"""

from __future__ import annotations

import argparse
import ast
import difflib
import inspect
import re
import sys
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SOURCE = ROOT / "src" / "tiny_test_harness"
PAGE = ROOT / "docs" / "api-reference.md"
PACKAGE = "tiny_test_harness"
WIDTH = 88  # of a signature on one line

GROUPS = {
    "The run and its records": ("journal", "checks", "selectors", "traffic"),
    "The DUT": ("device", "process", "serial_log", "logs", "contract"),
    "Servers and files": ("http_server", "mqtt", "files", "channel"),
    "Faults and network traffic": ("tcp_proxy", "mqtt_proxy", "mqtt_codec", "tls_hello"),
    "Certificates and keys": ("pki", "pkcs11", "tpm"),
    "The pytest plugin and the command line": ("pytest_plugin", "check_log"),
    "Reports": ("reports.sequence",),
}

INTRODUCTION = """\
# API reference

Every public name of the harness, by topic. For how to use them together, start
with [the guide](using-in-your-project.md). What counts as public, and how long
it stays, is in [maintaining.md](maintaining.md#1-versions-and-the-public-api).

- **An argument of a constructor** can also be read as an attribute with the
  same name, where the class keeps it. Changing it isn't supported.
- **Codes** such as REC-9 name [requirements](requirements.md).

*Written by `scripts/api_reference.py` from the source. Don't edit it: change the
descriptions there, then run `scripts/check.sh fix`.*
"""


@dataclass
class Module:
    name: str  # with its folder's, if it is in one: reports.sequence
    text: str
    tree: ast.Module
    names: list[str]  # its __all__
    constants: dict[str, ast.expr] = field(default_factory=dict)
    imported: dict[str, tuple[str, str]] = field(default_factory=dict)  # name: (module, its name there)

    @classmethod
    def read(cls, path: Path, source: Path) -> Module:
        text = path.read_text()
        module = cls(".".join(path.relative_to(source).with_suffix("").parts), text, ast.parse(text), [])
        for node in module.tree.body:
            if isinstance(node, ast.Assign) and isinstance(node.targets[0], ast.Name):
                module.constants[node.targets[0].id] = node.value
            elif isinstance(node, ast.ImportFrom) and node.level == 1 and node.module:
                module.imported |= {a.asname or a.name: (node.module, a.name) for a in node.names}
        if "__all__" in module.constants:
            module.names = ast.literal_eval(module.constants["__all__"])
        return module


def plain(node: ast.expr) -> bool:
    """Whether a value says all by itself: numbers and strings, and sums."""
    return all(
        isinstance(n, ast.Constant | ast.BinOp | ast.UnaryOp | ast.operator | ast.unaryop) for n in ast.walk(node)
    )


def docstring(node: ast.Module | ast.ClassDef | ast.FunctionDef, where: str) -> str:
    text = ast.get_docstring(node)
    if not text:
        raise SystemExit(f"{where} has no description")
    return text


def string_after(statements: list[ast.stmt], i: int) -> str | None:
    """The string right after a statement, which describes what it sets."""
    after = statements[i + 1] if i + 1 < len(statements) else None
    if isinstance(after, ast.Expr) and isinstance(after.value, ast.Constant) and isinstance(after.value.value, str):
        return inspect.cleandoc(after.value.value)
    return None


def comment_before(text: str, node: ast.stmt) -> str | None:
    lines = text.splitlines()[: node.lineno - 1]
    found: list[str] = []
    while lines and lines[-1].startswith("#:"):
        found.insert(0, lines.pop()[2:].strip())
    return "\n".join(found) or None


def decorators(node: ast.FunctionDef) -> set[str]:
    return {ast.unparse(d.func if isinstance(d, ast.Call) else d).split(".")[-1] for d in node.decorator_list}


def code(text: str) -> str:
    return f"```python\n{text}\n```"


class Reference:
    def __init__(self, source: Path):
        self.modules = {m.name: m for m in (Module.read(path, source) for path in sorted(source.rglob("*.py")))}
        self.exported = set(self.modules["__init__"].names)
        self.anchors: dict[str, str] = {}  # each heading's link, and the heading
        self.links: dict[str, str] = {}  # each public class's

    def public(self, module: Module) -> list[tuple[str, ast.stmt, int]]:
        """The public names that a module defines, in its order. The package
        exports none from its folders, where a name can mean something else."""
        names = set(module.names) | (set() if "." in module.name else self.exported)
        found = []
        for i, node in enumerate(module.tree.body):
            name = getattr(node, "name", None)
            if isinstance(node, ast.Assign) and isinstance(node.targets[0], ast.Name):
                name = node.targets[0].id
            if name in names:
                found.append((name, node, i))
        return found

    def default(self, module: Module, node: ast.expr) -> str:
        """A default as the reader needs it: a constant's value, not its name."""
        if isinstance(node, ast.Call) and ast.unparse(node.func) == "field":
            values = {k.arg: k.value for k in node.keywords}
            made = {"dict": "{}", "list": "[]"}.get(ast.unparse(values.get("default_factory", ast.Constant(None))))
            return made or self.default(module, values["default"])
        original = node
        while isinstance(node, ast.Name):
            if node.id in module.constants:
                node = module.constants[node.id]
            elif node.id in module.imported:
                there, name = module.imported[node.id]
                module, node = self.modules[there], ast.Name(name)
                if name not in module.constants:
                    break
            else:
                break
        return ast.unparse(node if plain(node) else original)

    def signature(self, module: Module, name: str, node: ast.FunctionDef, *, bound: bool) -> str:
        """The call as a test writes it: without `self`, and the constructor
        without its result."""

        def parameter(a: ast.arg, value: ast.expr | None) -> str:
            text = a.arg + (f": {ast.unparse(a.annotation)}" if a.annotation else "")
            if value is not None:
                text += (" = " if a.annotation else "=") + self.default(module, value)
            return text

        args = node.args
        positional = [*args.posonlyargs, *args.args]
        defaults = [None] * (len(positional) - len(args.defaults)) + list(args.defaults)
        parts = [parameter(a, value) for a, value in zip(positional, defaults, strict=True)][1 if bound else 0 :]
        if args.vararg:
            parts.append("*" + parameter(args.vararg, None))
        elif args.kwonlyargs:
            parts.append("*")
        parts += [parameter(a, value) for a, value in zip(args.kwonlyargs, args.kw_defaults, strict=True)]
        if args.kwarg:
            parts.append("**" + parameter(args.kwarg, None))
        result = f" -> {ast.unparse(node.returns)}" if node.returns and node.name != "__init__" else ""
        return self.call(name, parts, result)

    @staticmethod
    def call(name: str, parts: list[str], result: str = "") -> str:
        line = f"{name}({', '.join(parts)}){result}"
        if len(line) <= WIDTH:
            return line
        return f"{name}(\n" + "".join(f"    {part},\n" for part in parts) + f"){result}"

    @staticmethod
    def link(text: str) -> str:
        """The link that GitHub makes of a heading's text."""
        return re.sub(r"[^\w\- ]", "", text.lower()).replace(" ", "-")

    def heading(self, level: int, text: str) -> str:
        """A heading. A second one with the same link would get a number, and
        move when names are added."""
        link = self.link(text)
        if link in self.anchors:
            raise SystemExit(f"two headings have the link #{link}: {self.anchors[link]!r} and {text!r}")
        self.anchors[link] = text
        return f"{'#' * level} {text}"

    def attributes(self, node: ast.ClassDef) -> Iterator[tuple[list[str], str]]:
        """What the class describes with a string after it: its fields, and
        what its methods set on `self`."""
        methods = [n for n in node.body if isinstance(n, ast.FunctionDef)]
        for owner in (node, *methods):
            for parent in [owner] if owner is node else ast.walk(owner):
                for _, block in ast.iter_fields(parent):
                    statements = [s for s in block if isinstance(s, ast.stmt)] if isinstance(block, list) else []
                    for i, statement in enumerate(statements):
                        targets = getattr(statement, "targets", None) or [getattr(statement, "target", None)]
                        flat = [e for t in targets if t for e in (t.elts if isinstance(t, ast.Tuple) else [t])]
                        if owner is node:
                            names = [t.id for t in flat if isinstance(t, ast.Name)]
                        else:
                            names = [t.attr for t in flat if isinstance(t, ast.Attribute)]
                        names = [name for name in names if not name.startswith("_")]
                        text = string_after(statements, i)
                        if names and text:
                            yield names, text

    def describe_class(self, module: Module, node: ast.ClassDef) -> Iterator[str]:
        name = node.name
        methods = [n for n in node.body if isinstance(n, ast.FunctionDef)]
        constructor = next((m for m in methods if m.name == "__init__"), None)
        fields = [
            (n.target.id, n)
            for n in node.body
            if isinstance(n, ast.AnnAssign) and isinstance(n.target, ast.Name) and not n.target.id.startswith("_")
        ]
        if constructor:
            yield code(self.signature(module, name, constructor, bound=True))
        elif any(ast.unparse(d).startswith("dataclass") for d in node.decorator_list):
            parts = [
                f"{key}: {ast.unparse(n.annotation)}" + (f" = {self.default(module, n.value)}" if n.value else "")
                for key, n in fields
            ]
            yield code(self.call(name, parts))
        yield docstring(node, name)
        bases = [base for base in map(ast.unparse, node.bases) if base in self.links]
        if bases:
            links = " and ".join(f"[`{base}`](#{self.links[base]})" for base in bases)
            yield f"It is a {links}, and has what that has."
        can = {
            n.targets[0].id: n.value.value
            for n in node.body
            if isinstance(n, ast.Assign) and isinstance(n.targets[0], ast.Name) and isinstance(n.value, ast.Constant)
        }
        if "can_send" in can:
            yield ", ".join(f"`{key}` is {can[key]}" for key in ("can_send", "can_receive")) + "."
        described = [
            f"- **{', '.join(f'`{key}`' for key in names)}:** " + text.replace("\n", "\n  ")
            for names, text in self.attributes(node)
        ]
        if described:
            yield "Attributes:\n\n" + "\n".join(described)
        for method in methods:
            if method.name.startswith("_"):
                continue
            called = f"{name}.{method.name}"
            kinds = decorators(method)
            if "property" in kinds:
                yield self.heading(5, called)
                yield code(f"{method.name}: {ast.unparse(method.returns)}" if method.returns else method.name)
            else:
                yield self.heading(5, f"{called}()")
                on_class = kinds & {"classmethod", "staticmethod"}
                yield code(
                    self.signature(
                        module, called if on_class else method.name, method, bound="staticmethod" not in kinds
                    )
                )
            yield docstring(method, called)

    def describe(self, module: Module) -> Iterator[str]:
        for name, node, i in self.public(module):
            yield self.heading(4, self.title(name, node))
            place = PACKAGE if name in self.exported else f"{PACKAGE}.{module.name}"
            yield f"`from {place} import {name}`"
            if isinstance(node, ast.ClassDef):
                yield from self.describe_class(module, node)
            elif isinstance(node, ast.FunctionDef):
                yield code(self.signature(module, name, node, bound=False))
                yield docstring(node, name)
            else:
                text = string_after(module.tree.body, i) or comment_before(module.text, node)
                if not text:
                    raise SystemExit(f"{module.name}.{name} has no description")
                yield code(ast.unparse(node))
                yield text
        if module.name == "pytest_plugin":
            for node in module.tree.body:
                if isinstance(node, ast.FunctionDef) and "fixture" in decorators(node):
                    yield self.heading(4, f"fixture {node.name}")
                    yield docstring(node, node.name)

    @staticmethod
    def title(name: str, node: ast.stmt) -> str:
        """Kinds that differ keep `Step` and `step()` apart in links too."""
        if isinstance(node, ast.ClassDef):
            return f"class {name}"
        return f"{name}()" if isinstance(node, ast.FunctionDef) else name

    def page(self) -> str:
        grouped = {name for names in GROUPS.values() for name in names}
        left = {m.name for m in self.modules.values() if self.public(m)} - grouped - {"__init__"}
        if left:
            raise SystemExit(f"no group in {Path(__file__).name} has the modules {', '.join(sorted(left))}")
        for module in self.modules.values():
            for name, node, _ in self.public(module):
                if isinstance(node, ast.ClassDef):
                    self.links[name] = f"class-{name.lower()}"
        contents, parts = [], []
        for title, names in GROUPS.items():
            parts.append(self.heading(2, title))
            contents.append(f"- **{title}**")
            for module in (self.modules[name] for name in names):
                parts += [self.heading(3, f"Module {module.name}"), docstring(module.tree, module.name)]
                before = len(self.anchors)
                parts += self.describe(module)
                own = [(link, text) for link, text in list(self.anchors.items())[before:] if "." not in text]
                shown = ", ".join(f"[`{re.sub('^(class|fixture) ', '', text)}`](#{link})" for link, text in own)
                contents.append(
                    f"  - [{module.name}](#{self.link(f'Module {module.name}')})" + (f": {shown}" if shown else "")
                )
        return "\n\n".join([INTRODUCTION.rstrip(), "\n".join(contents), *parts]) + "\n"


def main() -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    parser.add_argument("--check", action="store_true", help="fail if the page is out of date, and don't write it")
    check = parser.parse_args().check
    page = Reference(SOURCE).page()
    before = PAGE.read_text() if PAGE.exists() else ""
    if page == before:
        return 0
    name = PAGE.relative_to(ROOT)
    if not check:
        PAGE.write_text(page)
        print(f"{name} written")
        return 0
    changes = list(difflib.unified_diff(before.splitlines(), page.splitlines(), "now", "from the source", "", "", 1))
    print("\n".join(changes[:40]))
    print(f"{name} is out of date: run scripts/check.sh fix")
    return 1


if __name__ == "__main__":
    sys.exit(main())
