"""Mutation parity: does a smaller set of tests still catch what the old set caught?

Before a cleanup PR deletes tests (`docs/design/test-suite-consolidation.md`),
this runs the same mutants of the product modules against two selections of
tests: `--old`, the tests as they are, and `--new`, the tests that will remain
plus the checkers that replace the deleted ones. A mutant the old selection
kills and the new one does not is a parity failure, and the script exits 1.

How it works:

1. Each selection runs once, unmutated, under coverage with per-test contexts.
   It must pass. The contexts give, for every line of the mutated modules, the
   tests that run it.
2. Each mutant (`mutants.py`) runs against the tests in each selection that
   run its lines, and only those, loaded by `mutation_plugin.py` so nothing is
   written to the tree. Lines run only while modules are imported (a default
   argument, a decorator, a class attribute) are run by no test in particular,
   so mutants on them run against the whole selection.
3. When Hypothesis is installed in a selection's project, every run is
   repeated with each seed in `--seeds`, and a mutant counts as killed only
   if every seed kills it. A kill that depends on the seed is reported as
   `flaky-kill` and does not count (gate 2 of the plan).

A mutant counts as killed when its tests fail or time out. Errors (a mutant
that does not import, a collection error, no tests run) are reported apart
and make the script exit 2, as nothing can be concluded from them.

Usage, from the repository root (core's database tests need Docker), or
`just mutation-parity` with the same arguments:

    uv run --project core scripts/test_suite/mutation_parity.py \\
        --module core/switch_core/delivery/addressing.py \\
        --old core/tests/switch_core/delivery \\
        --new core/tests/switch_core/delivery/test_router.py core/tests/switch_core/properties

`--new` can be left out to only measure the old selection's mutation score.
Selections in `deploy/hosted/controller` name it with `--old-project` or
`--new-project`. The report is written to `--out` (default
`build/test-suite/mutation-parity/`) as `report.json` and `report.md`.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass, field
from pathlib import Path

from coverage import CoverageData
from mutants import Mutant, enumerate_mutants

REPO_ROOT = Path(__file__).resolve().parents[2]
TOOLS_DIR = Path(__file__).resolve().parent

PROJECT_EXTRAS: dict[str, list[str]] = {
    "deploy/hosted/controller": ["--extra", "test"],
}

KILLED = {"killed", "timeout"}


@dataclass
class Selection:
    name: str
    project_dir: Path
    paths: list[str]
    pytest_cmd: list[str]
    python_cmd: list[str]
    hypothesis: bool = False
    xdist: bool = False
    baseline_seconds: float = 0.0
    # line -> test node ids, per mutated file; None means "every test in the selection"
    lines: dict[str, dict[int, set[str] | None]] = field(default_factory=dict)

    def config_args(self) -> list[str]:
        args = ["--rootdir", str(self.project_dir), "-p", "no:cacheprovider"]
        if (self.project_dir / "pyproject.toml").exists():
            args += ["-c", str(self.project_dir / "pyproject.toml")]
        return args


@dataclass
class Outcome:
    status: str
    tests: int
    seconds: float
    seeds: dict[str, str] = field(default_factory=dict)


def _module_name(path: Path) -> str:
    """The dotted name `path` is imported as: up from the file while there is an `__init__.py`."""
    parts = [path.stem] if path.name != "__init__.py" else []
    directory = path.parent
    while (directory / "__init__.py").exists():
        parts.insert(0, directory.name)
        directory = directory.parent
    return ".".join(parts)


def _selection(
    name: str, project: str, paths: list[str], python: str | None
) -> Selection:
    project_dir = (REPO_ROOT / project).resolve()
    if python:
        sel = Selection(name, project_dir, [], [python, "-m", "pytest"], [python])
    else:
        runner = [
            "uv",
            "run",
            "--frozen",
            "--project",
            str(project_dir),
            *PROJECT_EXTRAS.get(project, []),
        ]
        sel = Selection(name, project_dir, [], [*runner, "pytest"], [*runner, "python"])
    for raw in paths:
        resolved = Path(raw) if Path(raw).is_absolute() else (Path.cwd() / raw)
        if not resolved.exists():
            raise SystemExit(f"{name}: {raw} does not exist")
        sel.paths.append(str(resolved.resolve()))
    if not _importable(sel, "pytest_cov"):
        raise SystemExit(
            f"{name}: pytest-cov cannot be imported with {' '.join(sel.python_cmd)} in {project_dir}"
        )
    sel.hypothesis = _importable(sel, "hypothesis")
    sel.xdist = _importable(sel, "xdist")
    return sel


def _importable(sel: Selection, module: str) -> bool:
    probe = subprocess.run(
        [*sel.python_cmd, "-c", f"import {module}"],
        cwd=sel.project_dir,
        capture_output=True,
    )
    return probe.returncode == 0


def _env(extra: dict[str, str]) -> dict[str, str]:
    env = dict(os.environ)
    env["PYTHONPATH"] = os.pathsep.join(
        filter(None, [str(TOOLS_DIR), env.get("PYTHONPATH", "")])
    )
    env.update(extra)
    return env


def _baseline(
    sel: Selection, modules: list[Path], out: Path, workers: str | None
) -> None:
    """Run the selection unmutated under coverage, and map each line to the tests that run it."""
    cov_file = out / f"{sel.name}.coverage"
    cov_file.unlink(missing_ok=True)
    cmd = [
        *sel.pytest_cmd,
        *sel.config_args(),
        "-q",
        "--cov-context=test",
        "--cov-report=",
    ]
    for directory in sorted({str(m.parent) for m in modules}):
        cmd += ["--cov", directory]
    if workers and sel.xdist:
        cmd += ["-n", workers]
    cmd += sel.paths
    print(
        f"[{sel.name}] baseline: {len(sel.paths)} path(s) under coverage",
        file=sys.stderr,
    )
    started = time.monotonic()
    result = subprocess.run(
        cmd,
        cwd=sel.project_dir,
        env=_env({"COVERAGE_FILE": str(cov_file)}),
        capture_output=True,
        text=True,
    )
    sel.baseline_seconds = time.monotonic() - started
    if result.returncode != 0:
        tail = "\n".join((result.stdout + result.stderr).splitlines()[-40:])
        raise SystemExit(
            f"[{sel.name}] the unmutated selection does not pass (exit {result.returncode}); fix that first:\n{tail}"
        )
    data = CoverageData(basename=str(cov_file))
    data.read()
    for module in modules:
        by_line: dict[int, set[str] | None] = {}
        for line, contexts in (data.contexts_by_lineno(str(module)) or {}).items():
            tests = {c.rsplit("|", 1)[0] for c in contexts if c}
            by_line[line] = tests or None
        sel.lines[str(module)] = by_line


def _covering(sel: Selection, module: Path, mutant: Mutant) -> list[str] | None:
    """The tests in `sel` that run the mutant's lines; `None` for the whole selection, [] for none."""
    by_line = sel.lines[str(module)]
    tests: set[str] = set()
    whole = False
    for line in range(mutant.line, mutant.end_line + 1):
        if line not in by_line:
            continue
        found = by_line[line]
        if found is None:
            whole = True
        else:
            tests |= found
    if whole:
        return None
    return sorted(tests)


def _run_mutant(
    sel: Selection,
    module: Path,
    mutant: Mutant,
    tests: list[str] | None,
    seed: int | None,
) -> tuple[str, float]:
    with tempfile.TemporaryDirectory(prefix="mutant-") as tmp:
        marker = Path(tmp) / "loaded"
        argsfile = Path(tmp) / "args"
        argsfile.write_text("\n".join(tests if tests is not None else sel.paths) + "\n")
        cmd = [
            *sel.pytest_cmd,
            *sel.config_args(),
            "-p",
            "mutation_plugin",
            "-x",
            "-q",
            "--no-header",
            f"@{argsfile}",
        ]
        if seed is not None:
            cmd.append(f"--hypothesis-seed={seed}")
        env = _env(
            {
                "SWITCH_MUTANT": f"{_module_name(module)}:{mutant.index}:{module}",
                "SWITCH_MUTANT_LOADED": str(marker),
            }
        )
        timeout = 2 * sel.baseline_seconds + 60
        started = time.monotonic()
        try:
            result = subprocess.run(
                cmd,
                cwd=sel.project_dir,
                env=env,
                capture_output=True,
                text=True,
                timeout=timeout,
            )
        except subprocess.TimeoutExpired:
            return "timeout", time.monotonic() - started
        seconds = time.monotonic() - started
        if result.returncode == 1:
            return "killed", seconds
        if result.returncode == 0:
            return ("survived" if marker.exists() else "not-loaded"), seconds
        return f"error (exit {result.returncode})", seconds


def _judge(sel: Selection, module: Path, mutant: Mutant, seeds: list[int]) -> Outcome:
    tests = _covering(sel, module, mutant)
    if tests == []:
        return Outcome("no-tests", 0, 0.0)
    count = len(tests) if tests is not None else -1
    if not sel.hypothesis:
        status, seconds = _run_mutant(sel, module, mutant, tests, None)
        return Outcome(status, count, seconds)
    per_seed: dict[str, str] = {}
    total = 0.0
    for seed in seeds:
        status, seconds = _run_mutant(sel, module, mutant, tests, seed)
        per_seed[str(seed)] = status
        total += seconds
        if status not in KILLED:
            break
    statuses = set(per_seed.values())
    if statuses <= KILLED:
        status = "killed" if "killed" in statuses else "timeout"
    elif any(s.startswith("error") for s in statuses):
        status = next(s for s in per_seed.values() if s.startswith("error"))
    elif statuses & KILLED:
        status = "flaky-kill"
    else:
        status = next(iter(per_seed.values()))
    return Outcome(status, count, total, per_seed)


def _parse_lines(spec: str | None) -> tuple[int, int] | None:
    if not spec:
        return None
    start, _, end = spec.partition("-")
    return int(start), int(end or start)


def _render(report: dict) -> str:
    out = ["# Mutation parity", ""]
    for name in ("old", "new"):
        score = report["scores"].get(name)
        if score:
            out.append(
                f"- **{name}**: {score['killed']} of {score['total']} mutants killed ({score['percent']:.1f}%), {score['no_tests']} run by no test"
            )
    out.append("")
    failures = report["parity_failures"]
    if report["scores"].get("new"):
        out.append(f"## Parity failures: {len(failures)}")
        out.append("")
        if failures:
            out += [
                "Killed by the old tests, not by the new ones.",
                "",
                "| Module | Line | Operator | Mutant | Old | New |",
                "| --- | --- | --- | --- | --- | --- |",
            ]
            for f in failures:
                out.append(
                    f"| `{f['module']}` | {f['line']} | {f['operator']} | `{f['description']}` | {f['old']} | {f['new']} |"
                )
            out.append("")
    errors = report["errors"]
    if errors:
        out += [
            f"## Errors: {len(errors)}",
            "",
            "| Module | Line | Mutant | Selection | Status |",
            "| --- | --- | --- | --- | --- |",
        ]
        for e in errors:
            out.append(
                f"| `{e['module']}` | {e['line']} | `{e['description']}` | {e['selection']} | {e['status']} |"
            )
        out.append("")
    return "\n".join(out)


def main() -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument(
        "--module",
        action="append",
        required=True,
        help="product module to mutate (repeatable)",
    )
    parser.add_argument(
        "--old", nargs="+", required=True, help="test paths or node ids as they are"
    )
    parser.add_argument(
        "--new",
        nargs="+",
        help="test paths or node ids that remain, plus the replacements",
    )
    parser.add_argument(
        "--old-project",
        default="core",
        help="project the old selection runs in (default: core)",
    )
    parser.add_argument(
        "--new-project",
        default="core",
        help="project the new selection runs in (default: core)",
    )
    parser.add_argument(
        "--seeds",
        default="0,1,2",
        help="Hypothesis seeds every kill must hold under (default: 0,1,2)",
    )
    parser.add_argument(
        "--lines", help="only mutants starting in this line range, e.g. 40-120"
    )
    parser.add_argument(
        "--operator", action="append", help="only these mutation operators (repeatable)"
    )
    parser.add_argument(
        "--limit", type=int, help="stop after this many mutants per module"
    )
    parser.add_argument(
        "--jobs", type=int, default=4, help="mutants run at once (default: 4)"
    )
    parser.add_argument(
        "--workers",
        default="auto",
        help="pytest-xdist workers for the baseline runs, or 0 (default: auto)",
    )
    parser.add_argument(
        "--out", default="build/test-suite/mutation-parity", help="report directory"
    )
    parser.add_argument(
        "--python", help=argparse.SUPPRESS
    )  # run `python -m pytest` in place of uv, for the tool's own tests
    args = parser.parse_args()

    out = Path(args.out).resolve()
    out.mkdir(parents=True, exist_ok=True)
    modules = [Path(m).resolve() for m in args.module]
    for module in modules:
        if not module.is_file():
            raise SystemExit(f"{module} is not a file")
    seeds = [int(s) for s in args.seeds.split(",") if s.strip()]
    workers = None if args.workers in ("0", "") else args.workers

    selections = [_selection("old", args.old_project, args.old, args.python)]
    if args.new:
        selections.append(_selection("new", args.new_project, args.new, args.python))
    for sel in selections:
        _baseline(sel, modules, out, workers)

    line_range = _parse_lines(args.lines)
    jobs: list[tuple[Path, Mutant]] = []
    for module in modules:
        found = enumerate_mutants(module.read_text())
        if line_range:
            found = [m for m in found if line_range[0] <= m.line <= line_range[1]]
        if args.operator:
            found = [m for m in found if m.operator in args.operator]
        if args.limit:
            found = found[: args.limit]
        jobs += [(module, m) for m in found]

    lock = threading.Lock()
    done = 0
    results: list[dict] = []

    def judge(job: tuple[Path, Mutant]) -> dict:
        nonlocal done
        module, mutant = job
        row: dict = {
            "module": str(module.relative_to(REPO_ROOT))
            if module.is_relative_to(REPO_ROOT)
            else str(module),
            **asdict(mutant),
        }
        for sel in selections:
            row[sel.name] = asdict(_judge(sel, module, mutant, seeds))
        with lock:
            done += 1
            verdicts = ", ".join(
                f"{sel.name} {row[sel.name]['status']}" for sel in selections
            )
            print(
                f"[{done}/{len(jobs)}] {row['module']}:{mutant.line} {mutant.operator} `{mutant.description}`: {verdicts}",
                file=sys.stderr,
            )
        return row

    with ThreadPoolExecutor(max_workers=args.jobs) as pool:
        results = list(pool.map(judge, jobs))

    scores: dict[str, dict] = {}
    for sel in selections:
        statuses = [r[sel.name]["status"] for r in results]
        killed = sum(s in KILLED for s in statuses)
        scores[sel.name] = {
            "killed": killed,
            "total": len(statuses),
            "no_tests": statuses.count("no-tests"),
            "percent": 100.0 * killed / len(statuses) if statuses else 0.0,
        }
    parity_failures = []
    errors = []
    for r in results:
        for sel in selections:
            status = r[sel.name]["status"]
            if status.startswith("error") or status == "not-loaded":
                errors.append({**r, "selection": sel.name, "status": status})
        if (
            args.new
            and r["old"]["status"] in KILLED
            and r["new"]["status"] not in KILLED
        ):
            parity_failures.append(
                {**r, "old": r["old"]["status"], "new": r["new"]["status"]}
            )

    report = {
        "modules": [str(m) for m in modules],
        "selections": {
            s.name: {
                "project": str(s.project_dir),
                "paths": s.paths,
                "hypothesis": s.hypothesis,
                "baseline_seconds": s.baseline_seconds,
            }
            for s in selections
        },
        "seeds": seeds,
        "scores": scores,
        "parity_failures": parity_failures,
        "errors": errors,
        "mutants": results,
    }
    (out / "report.json").write_text(json.dumps(report, indent=2) + "\n")
    rendered = _render(report)
    (out / "report.md").write_text(rendered + "\n")
    print(rendered)
    print(f"\nReport: {out / 'report.md'}", file=sys.stderr)
    if errors:
        return 2
    return 1 if parity_failures else 0


if __name__ == "__main__":
    sys.exit(main())
