"""Tests for crap_py's pure parts. Run: uv run --project hub pytest tools/crap-py"""

import sys
from pathlib import Path

import coverage
import pytest

sys.path.insert(0, str(Path(__file__).parent))

import crap_py  # noqa: E402

SOURCE = '''
class Box:
    def size(self, x):
        if x:
            return 1
        return 2


def outer(a):
    def inner(b):
        if b:
            return 1
        return 0
    if a:
        return inner(a)
    return None
'''


def test_crap_formula():
    assert crap_py.crap(1, 1.0) == 1
    assert crap_py.crap(3, 0.0) == 12
    assert crap_py.crap(10, 1.0) == 10
    assert crap_py.crap(4, 0.5) == pytest.approx(4 + 16 * 0.125)


def test_functions_lists_methods_and_closures_with_qualified_names():
    names = sorted(name for name, _ in crap_py.functions(SOURCE))
    assert names == ["Box.size", "outer", "outer.inner"]


def test_own_lines_leave_out_closures():
    funcs = dict(crap_py.functions(SOURCE))
    outer, inner = funcs["outer"], funcs["outer.inner"]
    assert inner.lineno in set(range(outer.lineno, outer.endline + 1))
    assert not crap_py.own_lines(outer) & crap_py.own_lines(inner)


def test_line_coverage():
    assert crap_py.line_coverage({1, 2, 3, 4}, statements=[1, 2, 3, 9], missing=[3, 9]) == pytest.approx(2 / 3)
    assert crap_py.line_coverage({1, 2}, statements=[5], missing=[5]) == 1.0


def test_report_exits_1_and_lists_offenders_and_unmeasured(capsys):
    scores = [
        crap_py.Score("a.py", "fine", 1, 2, 1.0, True),
        crap_py.Score("a.py", "risky", 5, 4, 0.0, True),
        crap_py.Score("b.py", "never_imported", 1, 1, 0.0, False),
    ]
    assert crap_py.report(scores, 10, show_all=False) == 1
    out = capsys.readouterr().out
    assert "a.py:5 risky" in out and "fine" not in out.split("no coverage data")[0]
    assert "no coverage data (1 functions" in out and "b.py:1 never_imported" in out
    assert "3 functions, 1 at or over CRAP 10, worst 20.0 risky" in out


def test_report_exits_0_when_clean(capsys):
    assert crap_py.report([crap_py.Score("a.py", "fine", 1, 2, 1.0, True)], 10, show_all=True) == 0
    assert "a.py:1 fine" in capsys.readouterr().out


def test_paths_and_pytest_args_are_split_at_double_dash():
    args, pytest_args = crap_py.parse_args(["src/x.py", "--all", "--", "-k", "registry"])
    assert args.paths == ["src/x.py"] and args.all
    assert pytest_args == ["-k", "registry"]


def test_main_scores_files_from_an_existing_coverage_file(tmp_path, capsys):
    package = tmp_path / "pkg"
    package.mkdir()
    (package / "used.py").write_text("def half(x):\n    if x:\n        return x / 2\n    return 0\n")
    (package / "unused.py").write_text("def never(x):\n    if x:\n        return 1\n    return 2\n")
    data_file = tmp_path / ".coverage"
    cov = coverage.Coverage(data_file=str(data_file), include=[str(package / "*")], config_file=False)
    sys.path.insert(0, str(tmp_path))
    try:
        cov.start()
        from pkg import used

        used.half(4)
        cov.stop()
        cov.save()
    finally:
        sys.path.remove(str(tmp_path))
    assert crap_py.main([str(package), "--no-run", str(data_file), "--all"]) == 0
    out = capsys.readouterr().out
    assert f"cov  75.0%  {package / 'used.py'}:1 half" in out
    assert f"{package / 'unused.py'}:1 never" in out.split("no coverage data")[1]
    assert crap_py.main([str(package / "unused.py"), "--no-run", str(data_file), "--threshold", "5"]) == 1


def test_main_runs_the_hub_tests_it_is_given(capsys):
    budget = str(crap_py.HUB / "src" / "ubique_hub" / "budget.py")
    assert crap_py.main([budget, "--", "tests/test_budget.py"]) == 0
    out = capsys.readouterr().out
    assert out.startswith("pytest: ") and "passed" in out.splitlines()[0]
    assert "functions, 0 at or over CRAP 10" in out


CLEAN_MODULE = "def one():\n    return 1\n"
"""A module whose only function scores CRAP 2 even with no coverage, so a run over it is clean."""


@pytest.mark.parametrize(
    ("test_source", "status"),
    [
        ("def test_fails():\n    assert 1 == 2\n", "exit 1"),
        ("import os\n\n\ndef test_crashes():\n    os._exit(3)\n", "exit 3"),
    ],
    ids=["failing", "crashed"],
)
def test_main_fails_and_says_so_last_when_the_tests_fail_even_with_clean_scores(tmp_path, capsys, test_source, status):
    module, test = tmp_path / "clean.py", tmp_path / "test_probe.py"
    module.write_text(CLEAN_MODULE)
    test.write_text(test_source)
    assert crap_py.main([str(module), "--", str(test), "-p", "no:cacheprovider"]) == 1
    lines = capsys.readouterr().out.strip().splitlines()
    assert lines[0].startswith("pytest: ") and f"({status})" in lines[0]
    assert "1 functions, 0 at or over CRAP 10" in lines[-2]
    assert lines[-1].startswith("FAILED: ") and status in lines[-1]


def test_a_passing_run_ends_on_the_summary_line(tmp_path, capsys):
    module, test = tmp_path / "clean.py", tmp_path / "test_probe.py"
    module.write_text(CLEAN_MODULE)
    test.write_text("def test_passes():\n    assert True\n")
    assert crap_py.main([str(module), "--", str(test), "-p", "no:cacheprovider"]) == 0
    lines = capsys.readouterr().out.strip().splitlines()
    assert lines[-1].startswith("1 functions, 0 at or over CRAP 10")
    assert not any(line.startswith("FAILED") for line in lines)


def test_the_default_paths_are_the_hub_package():
    files = crap_py.python_files([])
    assert crap_py.HUB / "src" / "ubique_hub" / "server.py" in files
