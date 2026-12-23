"""The bug catalogue (tests/sensor_gateway/bugs.toml) agrees with the gateway,
the tests, and the specification's table, and the bug matrix judges results
as documented."""

from __future__ import annotations

import ast
import importlib.util
import re
from pathlib import Path

ROOT = Path(__file__).parents[1]
GATEWAY = ROOT / "examples" / "sensor_gateway" / "gateway.py"
SPEC = ROOT / "docs" / "reference-app.md"

spec = importlib.util.spec_from_file_location("bug_matrix", ROOT / "scripts" / "bug_matrix.py")
assert spec and spec.loader
bug_matrix = importlib.util.module_from_spec(spec)
spec.loader.exec_module(bug_matrix)
BUGS = bug_matrix.load_bugs()


def gateway_bugs() -> dict[str, int]:
    """Bug name -> stage, from the gateway's STAGE_n_BUGS sets. Read from the
    source: importing the gateway would set its OpenSSL configuration."""
    found = {}
    for node in ast.parse(GATEWAY.read_text()).body:
        if isinstance(node, ast.Assign) and isinstance(node.targets[0], ast.Name):
            m = re.fullmatch(r"STAGE_(\d)_BUGS", node.targets[0].id)
            if m:
                for element in node.value.elts:
                    found[element.value] = int(m.group(1))
    return found


def defined_tests() -> set[str]:
    names = set()
    for path in (ROOT / "tests" / "sensor_gateway").glob("test_*.py"):
        for node in ast.walk(ast.parse(path.read_text())):
            if isinstance(node, ast.FunctionDef) and node.name.startswith("test_"):
                names.add(node.name)
    return names


def t_numbers(entries: list[str]) -> set[str]:
    """ "test_t23_refusal..." -> "T23"; tests without a number, such as the tour, by name."""
    numbers = set()
    for entry in entries:
        m = re.match(r"test_t(\d+)_", entry)
        numbers.add(f"T{m.group(1)}" if m else entry.removeprefix("test_").split("_")[0])
    return numbers


def spec_table() -> dict[str, dict]:
    """The rows of the specification's bug table, by bug name."""
    section = SPEC.read_text().split("## 7. Known bugs", 1)[1].split("\n## ", 1)[0]
    rows = {}
    for line in section.splitlines():
        cells = [c.strip() for c in line.strip().strip("|").split("|")]
        if len(cells) == 5 and re.fullmatch(r"B-\d+", cells[0]):
            rows[cells[1].strip("`")] = {"id": cells[0], "stage": int(cells[3]), "caught": cells[4]}
    return rows


def test_the_catalogue_lists_exactly_the_gateways_bugs():
    assert {b["name"]: b["stage"] for b in BUGS} == gateway_bugs()
    ids = [b["id"] for b in BUGS]
    assert len(set(ids)) == len(ids) and all(re.fullmatch(r"B-\d+", i) for i in ids)


def test_every_bug_names_existing_tests_that_catch_it():
    existing = defined_tests()
    for bug in BUGS:
        assert bug["caught_by"], f"{bug['id']} has no test that catches it"
        for entry in [*bug["caught_by"], *bug.get("may_also_fail", [])]:
            assert entry.split("[")[0] in existing, f"{bug['id']}: no test function {entry}"


def test_the_specification_table_matches_the_catalogue():
    table = spec_table()
    assert set(table) == {b["name"] for b in BUGS}
    for bug in BUGS:
        row = table[bug["name"]]
        assert (row["id"], row["stage"]) == (bug["id"], bug["stage"]), bug["name"]
        mentioned = set(re.findall(r"T\d+|tour", row["caught"]))
        assert mentioned == t_numbers(bug["caught_by"]), f"{bug['id']}: the table says {row['caught']!r}"


def test_the_matrix_verdict():
    caught = {"id": "B-0", "caught_by": ["test_t1_a", "test_t6_b[wrong-host]"], "may_also_fail": ["test_tour"]}

    def outcomes(**failed: bool) -> dict[str, str]:
        names = {"t1": "test_t1_a", "wrong_host": "test_t6_b[wrong-host]", "untrusted": "test_t6_b[untrusted]",
                 "tour": "test_tour", "t9": "test_t9_c"}  # fmt: skip
        return {f"{base}{names[k]}": "failed" if v else "passed" for k, v in failed.items()}

    base = "tests/sensor_gateway/t.py::"
    runs = [
        outcomes(t1=True, wrong_host=True, untrusted=False, tour=True, t9=False),
        outcomes(t1=True, wrong_host=True, untrusted=False, tour=False, t9=False),
    ]
    assert bug_matrix.verdict(caught, runs) == []
    runs[1][base + "test_t1_a"] = "passed"
    runs[1][base + "test_t9_c"] = "failed"
    assert bug_matrix.verdict(caught, runs) == [
        "test_t1_a caught it in only 1 of 2 runs",
        "test_t9_c failed, but is not declared (1/2)",
    ]
    assert bug_matrix.verdict({"id": "B-0", "caught_by": ["test_gone"]}, runs) == [
        "test_gone did not run",
        "test_t1_a failed, but is not declared (1/2)",
        "test_t6_b[wrong-host] failed, but is not declared (2/2)",
        "test_t9_c failed, but is not declared (1/2)",
        "test_tour failed, but is not declared (1/2)",
    ]
    assert bug_matrix.verdict(None, runs) == [
        "test_t1_a failed without a bug (1/2)",
        "test_t6_b[wrong-host] failed without a bug (2/2)",
        "test_t9_c failed without a bug (1/2)",
        "test_tour failed without a bug (1/2)",
    ]
    # An inconclusive test catches nothing, and is a problem with or without a bug.
    runs = [outcomes(t1=True, wrong_host=True, t9=False), outcomes(t1=True, wrong_host=True, t9=False)]
    runs[1][base + "test_t1_a"] = "inconclusive"
    assert bug_matrix.verdict(caught, runs) == [
        "test_t1_a caught it in only 1 of 2 runs",
        "test_t1_a was inconclusive (1/2)",
    ]
    assert bug_matrix.verdict(None, [{base + "test_t9_c": "inconclusive"}]) == ["test_t9_c was inconclusive (1/1)"]
    assert bug_matrix.matches("test_t6_b", base + "test_t6_b[untrusted]")
    assert not bug_matrix.matches("test_t6_b[wrong-host]", base + "test_t6_b[untrusted]")
