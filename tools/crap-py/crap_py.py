"""CRAP scores for the Ubique hub: cyclomatic complexity weighed against test coverage,
c*c*(1-cov)^3 + c, per function. Exits 1 when any function reaches the threshold (10), or when the test
run fails.

It runs the hub's test suite under coverage (statement coverage, into a temporary data file so
parallel runs do not collide), measures complexity with radon, and reports every function at or over
the threshold. Functions in files the tests never imported have no coverage data; they are listed
separately and scored as uncovered. Closures and methods are scored on their own, as radon counts
them, and a function's coverage leaves out the lines of its closures.

Usage (from anywhere; paths are files or directories, default hub/src/ubique_hub):

    tools/crap-py/crap-py [--no-run DATA_FILE] [--all] [--threshold N] [paths ...] [-- pytest args]

A failing or crashed test run still gets its report (scores from a partial run), then a last line that
starts with "FAILED:" and the exit status 1, whatever the scores. With --no-run no tests run, and only
the scores decide.
"""

import argparse
import subprocess
import sys
import tempfile
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from pathlib import Path

import coverage
from radon.complexity import cc_visit
from radon.visitors import Function

HUB = Path(__file__).resolve().parents[2] / "hub"
THRESHOLD = 10.0


@dataclass(frozen=True)
class Score:
    file: str
    name: str
    line: int
    complexity: int
    coverage: float
    measured: bool

    @property
    def crap(self) -> float:
        return crap(self.complexity, self.coverage)


def crap(complexity: int, covered: float) -> float:
    return complexity * complexity * (1 - covered) ** 3 + complexity


def functions(source: str) -> list[tuple[str, Function]]:
    """(qualified name, radon Function) for every function, method and closure in source."""
    found: list[tuple[str, Function]] = []
    for block in cc_visit(source):
        if isinstance(block, Function):
            _add(found, block, f"{block.classname}.{block.name}" if block.classname else block.name)
    return found


def _add(found: list[tuple[str, Function]], func: Function, name: str) -> None:
    found.append((name, func))
    for closure in func.closures:
        _add(found, closure, f"{name}.{closure.name}")


def own_lines(func: Function) -> set[int]:
    """The function's line range without the ranges of its closures."""
    lines = set(range(func.lineno, func.endline + 1))
    for closure in func.closures:
        lines -= set(range(closure.lineno, closure.endline + 1))
    return lines


def line_coverage(lines: set[int], statements: Iterable[int], missing: Iterable[int]) -> float:
    """Share of the statements on these lines that ran; 1.0 when there are none."""
    mine = lines & set(statements)
    if not mine:
        return 1.0
    return 1 - len(mine & set(missing)) / len(mine)


def score_file(cov: coverage.Coverage, measured: set[str], path: Path) -> list[Score]:
    has_data = str(path) in measured
    statements, missing = _analysis(cov, path) if has_data else ([], [])
    scores = []
    for name, func in functions(path.read_text()):
        covered = line_coverage(own_lines(func), statements, missing) if has_data else 0.0
        scores.append(Score(_display(path), name, func.lineno, func.complexity, covered, has_data))
    return scores


def _analysis(cov: coverage.Coverage, path: Path) -> tuple[list[int], list[int]]:
    _, statements, _, missing, _ = cov.analysis2(str(path))
    return statements, missing


def _display(path: Path) -> str:
    try:
        return str(path.relative_to(HUB))
    except ValueError:
        return str(path)


def python_files(paths: Sequence[str]) -> list[Path]:
    files: list[Path] = []
    for raw in paths or [str(HUB / "src" / "ubique_hub")]:
        path = Path(raw).resolve()
        files.extend(sorted(path.rglob("*.py")) if path.is_dir() else [path])
    return files


def run_tests(data_file: Path, pytest_args: Sequence[str]) -> int:
    """Run pytest under coverage and print its summary line; returns pytest's exit status. The end of its
    output goes to stderr when it did not pass (the failing tests, or why it stopped)."""
    command = [sys.executable, "-m", "coverage", "run", f"--data-file={data_file}", "-m", "pytest", "-q"]
    result = subprocess.run([*command, *pytest_args], cwd=HUB, capture_output=True, text=True)
    lines = result.stdout.strip().splitlines()
    print(f"pytest: {lines[-1] if lines else 'no output'} (exit {result.returncode})")
    if result.returncode != 0:
        print(result.stdout[-2000:], result.stderr[-2000:], sep="\n", file=sys.stderr)
    return result.returncode


def verdict(scores_status: int, tests_status: int) -> int:
    """The exit status: 1 when the tests did not pass (saying so on the last line), else the scores'."""
    if tests_status == 0:
        return scores_status
    print(f"FAILED: the tests did not pass (pytest exit {tests_status}), so this run is not clean.")
    return 1


def report(scores: list[Score], threshold: float, show_all: bool) -> int:
    """Print the scores (all, or only offenders), the unmeasured functions and a summary line.
    Returns the exit status: 1 when any function is at or over the threshold."""
    offenders = [s for s in scores if s.crap >= threshold]
    for s in sorted(scores if show_all else offenders, key=_worst_first):
        print(_row(s))
    _print_unmeasured([s for s in scores if not s.measured])
    print(f"\n{len(scores)} functions, {len(offenders)} at or over CRAP {threshold:g}{_worst(scores)}")
    return 1 if offenders else 0


def _worst_first(s: Score) -> float:
    return -s.crap


def _print_unmeasured(unmeasured: list[Score]) -> None:
    if unmeasured:
        print(f"\nno coverage data ({len(unmeasured)} functions, scored as uncovered):")
    for s in unmeasured:
        print(f"  {s.file}:{s.line} {s.name}")


def _worst(scores: list[Score]) -> str:
    if not scores:
        return ""
    worst = min(scores, key=_worst_first)
    return f", worst {worst.crap:.1f} {worst.name}"


def _row(s: Score) -> str:
    return f"CRAP {s.crap:6.1f}  cc {s.complexity:3d}  cov {s.coverage:6.1%}  {s.file}:{s.line} {s.name}"


def parse_args(argv: Sequence[str]) -> tuple[argparse.Namespace, list[str]]:
    argv = list(argv)
    split = argv.index("--") if "--" in argv else len(argv)
    own, pytest_args = argv[:split], argv[split + 1 :]
    parser = argparse.ArgumentParser(prog="crap-py", description="CRAP scores for the Ubique hub")
    parser.add_argument("paths", nargs="*", help="files or directories to report on")
    parser.add_argument("--no-run", metavar="DATA_FILE", help="use this coverage data file instead of running tests")
    parser.add_argument("--all", action="store_true", help="list every function, not only offenders")
    parser.add_argument("--threshold", type=float, default=THRESHOLD)
    return parser.parse_args(own), pytest_args


def main(argv: Sequence[str]) -> int:
    args, pytest_args = parse_args(argv)
    with tempfile.TemporaryDirectory(prefix="crap-py-") as tmp:
        data_file = Path(args.no_run) if args.no_run else Path(tmp) / ".coverage"
        tests_status = 0 if args.no_run else run_tests(data_file, pytest_args)
        cov = coverage.Coverage(data_file=str(data_file), config_file=False)
        cov.load()
        measured = set(cov.get_data().measured_files())
        scores = [s for path in python_files(args.paths) for s in score_file(cov, measured, path)]
    return verdict(report(scores, args.threshold, args.all), tests_status)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
