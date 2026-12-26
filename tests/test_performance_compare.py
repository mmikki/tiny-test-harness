"""The comparison of performance runs (scripts/performance_compare.py) follows
its rules, and refuses runs that can't be compared."""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path

import pytest

SCRIPT = Path(__file__).parents[1] / "scripts" / "performance_compare.py"
spec = importlib.util.spec_from_file_location("performance_compare", SCRIPT)
assert spec and spec.loader
compare = importlib.util.module_from_spec(spec)
spec.loader.exec_module(compare)


def run(p99=0.005, slowest=0.5, **changed) -> dict:
    return {"p50": 0.004, "p99": p99, "p999": 0.2, "slowest": slowest, "wrong": [], "late": False, "others": 0.02,
            "protocol": "mqtt", "seconds": 600, "rate": 500, "size": 1024, "environment": {"processor": "x"},
            **changed}  # fmt: skip


def write(directory: Path, without: list[dict], with_: list[dict]) -> Path:
    for name, runs in (("without", without), ("with", with_)):
        for n, figures in enumerate(runs, start=1):
            (directory / f"{name}-{n}.json").write_text(json.dumps(figures))
    return directory


@pytest.mark.parametrize(
    "with_, status",
    [
        ([run(slowest=0.05)] * 3, 0),
        ([run(slowest=0.05, p99=0.0059)] * 3, 0),
        ([run(slowest=0.05, p99=0.0061)] * 3, 1),  # it costs too much
        ([run(slowest=0.5)] * 3, 1),  # it doesn't help
        ([run(slowest=0.05), run(slowest=0.05), run(slowest=9.0, p99=0.05)], 0),  # one bad run of three
        ([run(slowest=0.05), run(slowest=0.05), run(slowest=0.05, wrong=["1 lost at the proxy"])], 1),
        ([run(slowest=0.05), run(slowest=0.05), run(slowest=0.05, late=True)], 1),
        ([run(slowest=0.05)] * 2, 2),  # too few
        ([run(slowest=0.05), run(slowest=0.05), run(slowest=0.05, others=0.3)], 2),
        ([run(slowest=0.05), run(slowest=0.05), run(slowest=0.05, environment={"processor": "y"})], 2),
        ([run(slowest=0.05, protocol="http")] * 3, 2),
        ([], 2),
    ],
)
def test_the_rules(tmp_path, capsys, with_, status):
    assert compare.main(write(tmp_path, [run()] * 3, with_)) == status
    assert ("NOT SETTLED" in capsys.readouterr().out) == (status == 2)


def test_the_target_must_hold_for_both_versions(tmp_path, capsys):
    assert compare.main(write(tmp_path, [run(p99=0.0105)] * 3, [run(p99=0.0105, slowest=0.05)] * 3)) == 1
    assert capsys.readouterr().out.count("FAILED") == 2


def test_the_table_has_the_median_and_the_range():
    without = [run(p99=n / 1000) for n in (4, 9, 5)]
    assert "| 99% | 5.00 (4.00 to 9.00) | 5.00 (5.00 to 5.00) |" in compare.table(without, [run()] * 3)
