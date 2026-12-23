"""Mutation parity: does a smaller set of tests still catch what the old set caught?

Before a cleanup PR deletes tests (`docs/design/test-suite-consolidation.md`),
this runs the same mutants of the product modules against two selections of
tests: `--old`, the tests as they are, and the new selection, either named
with `--new` or given as the old one minus `--drop`. A mutant the old
selection kills and the new one does not is a parity failure, and the script
exits 1.

How it works:

1. Coverage with per-test contexts gives, for every line of the mutated
   modules, the tests that run it. Either each selection runs once,
   unmutated, under coverage (and must pass), or `--coverage` reuses the file
   `just test-baseline` wrote, which must come from the same product code.
2. Each mutant (`mutants.py`) runs against the tests in each selection that
   run its lines, and only those, loaded by `mutation_plugin.py` so nothing is
   written to the tree. A line run only while modules are imported (a default
   argument, a decorator, a class attribute) is run by no test in particular.
   Mutants on it run against every test in the selection that runs any line
   of the module.
3. When Hypothesis is installed in a selection's project, every run is
   repeated with each seed in `--seeds`, and a mutant counts as killed only
   if every seed kills it. A kill that depends on the seed is reported as
   `flaky-kill` and does not count (gate 2 of the plan).

A mutant counts as killed when its tests fail or time out, or when it loaded
and then stopped pytest before any test ran (a conftest that no longer
imports). Other errors (bad arguments, no tests run, a mutant never loaded)
are reported apart and make the script exit 2, as nothing can be concluded
from them. `--resume` judges those again.

Options that make a run affordable:

* `--skip-unaffected`: a mutant whose covering tests are the same in both
  selections cannot differ between them, so it is not run (`unaffected`, left
  out of the scores). With `--drop`, only mutants on lines a dropped test runs
  are run.
* Leaving out `--module` with `--drop` and `--coverage`: the modules are every
  product file a dropped test runs a line of.
* With `--drop`, the new selection is the old one without the dropped tests,
  so only a mutant a dropped test kills can be a parity failure. For each
  mutant, the dropped tests that run its lines run first, and the remaining
  tests run only if those kill it, stopping at their first failure. The
  verdict is exact, but the old selection's score is known only for the
  mutants the dropped tests kill.

`--matrix` answers a different question: for the old selection alone, which
test kills which mutant. Each mutant runs all its covering tests, without
stopping at the first failure, and the report lists, per test, the mutants it
kills, the ones only it kills, and whether a greedy cover of every killed
mutant needs it. A test the cover does not need is a candidate for deletion,
to be confirmed by a parity run with `--drop`.

Usage, from the repository root (core's database tests need Docker), or
`just mutation-parity` with the same arguments:

    # parity for one module, two named selections
    uv run --project core scripts/test_suite/mutation_parity.py \\
        --module core/switch_core/delivery/addressing.py \\
        --old core/tests/switch_core/delivery \\
        --new core/tests/switch_core/delivery/test_router.py

    # parity for dropping files from the whole suite, from the baseline coverage
    uv run --project core scripts/test_suite/mutation_parity.py \\
        --coverage build/test-suite/core.coverage --skip-unaffected \\
        --old core/tests --drop core/tests/switch_core/delivery/test_a.py

    # which test kills which mutant
    uv run --project core scripts/test_suite/mutation_parity.py --matrix \\
        --coverage build/test-suite/core.coverage \\
        --module core/switch_core/delivery/router.py --old core/tests/switch_core/delivery

Selections in `deploy/hosted/controller` name it with `--old-project` or
`--new-project`. The report is written to `--out` (default
`build/test-suite/mutation-parity/`) as `report.json` and `report.md`, and in
matrix mode also `tests.csv` and `files.csv`.
"""

from __future__ import annotations

import argparse
import ast
import csv
import json
import os
import re
import signal
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from collections import defaultdict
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

# Product code, as opposed to tests, for choosing modules from coverage.
PRODUCT_ROOTS = (
    REPO_ROOT / "core" / "switch_core",
    REPO_ROOT / "deploy" / "hosted" / "controller" / "src",
)

KILLED = {"killed", "timeout"}
SUMMARY_LINE = re.compile(r"^(FAILED|ERROR) (.+)$")


@dataclass
class CoverageMap:
    """For each mutated file: line -> tests that run it, and lines run only at import."""

    lines: dict[str, dict[int, set[str]]] = field(default_factory=dict)
    import_only: dict[str, set[int]] = field(default_factory=dict)

    @classmethod
    def read(cls, cov_file: Path, modules: list[Path]) -> CoverageMap:
        data = CoverageData(basename=str(cov_file))
        data.read()
        result = cls()
        for module in modules:
            by_line: dict[int, set[str]] = {}
            import_only: set[int] = set()
            for line, contexts in (data.contexts_by_lineno(str(module)) or {}).items():
                tests = {c.rsplit("|", 1)[0] for c in contexts if c}
                if tests:
                    by_line[line] = tests
                else:
                    import_only.add(line)
            result.lines[str(module)] = by_line
            result.import_only[str(module)] = import_only
        return result


@dataclass
class Selection:
    name: str
    project_dir: Path
    paths: list[str]  # absolute; a node id is `path::name`
    dropped: list[str]
    pytest_cmd: list[str]
    python_cmd: list[str]
    hypothesis: bool = False
    xdist: bool = False
    test_timeout: int = 0
    always_include: list[str] = field(default_factory=list)
    baseline_seconds: float = 0.0
    coverage: CoverageMap = field(default_factory=CoverageMap)
    _contains: dict[str, bool] = field(default_factory=dict, repr=False)
    _module_users: dict[str, list[str]] = field(default_factory=dict, repr=False)
    _file_defs: dict[Path, tuple[set[str], dict[str, tuple[set[str], bool]]] | None] = (
        field(default_factory=dict, repr=False)
    )
    _skipped_stale: set[str] = field(default_factory=set, repr=False)

    def config_args(self) -> list[str]:
        args = ["--rootdir", str(self.project_dir), "-p", "no:cacheprovider"]
        if (self.project_dir / "pyproject.toml").exists():
            args += ["-c", str(self.project_dir / "pyproject.toml")]
        return args

    def drop_args(self) -> list[str]:
        """`--deselect` / `--ignore` flags for dropped tests, so they never run."""
        args: list[str] = []
        for drop in self.dropped:
            if "::" in drop:
                path, _, name = drop.partition("::")
                args.append(
                    f"--deselect={Path(path).relative_to(self.project_dir)}::{name}"
                )
            else:
                args.append(f"--ignore={drop}")
        return args

    def whole_args(self) -> list[str]:
        """Arguments that run every test in the selection."""
        return [*self.paths, *self.drop_args()]

    def _nodeid_exists(self, path: str, rest: str) -> bool:
        """Whether a coverage node id still exists on disk (skips tests deleted since baseline)."""
        file_path = self.project_dir / path
        if file_path not in self._file_defs:
            if not file_path.is_file():
                self._file_defs[file_path] = None
            else:
                try:
                    tree = ast.parse(file_path.read_text())
                except SyntaxError:
                    self._file_defs[file_path] = None
                else:
                    module_names = _bound_names(tree.body)
                    classes: dict[str, tuple[set[str], bool]] = {}
                    for node in tree.body:
                        if isinstance(node, ast.ClassDef):
                            classes[node.name] = (
                                _bound_names(node.body),
                                bool(node.bases),
                            )
                    self._file_defs[file_path] = (module_names, classes)
        defs = self._file_defs[file_path]
        if defs is None:
            return False
        if not rest:
            return True
        module_names, classes = defs
        # Strip parametrized `[...]` before splitting on `::` so ids like
        # `test_x[a::b]` do not split into a bogus class name.
        base = rest.split("[", 1)[0]
        parts = base.split("::")
        if len(parts) == 1:
            return parts[0] in module_names
        if len(parts) == 2:
            class_name, method_name = parts
            if class_name not in classes:
                return False
            own_names, has_bases = classes[class_name]
            return method_name in own_names or has_bases
        return parts[0] in classes

    def contains(self, nodeid: str) -> bool:
        """Whether a test (node id relative to the project) is in the selection."""
        known = self._contains.get(nodeid)
        if known is None:
            path, sep, name = nodeid.partition("::")
            absolute = str(self.project_dir / path) + (sep + name if sep else "")
            in_scope = _under_any(absolute, self.paths) and not _under_any(
                absolute, self.dropped
            )
            if in_scope and not self._nodeid_exists(path, name):
                self._skipped_stale.add(nodeid)
                known = False
            else:
                known = in_scope
            self._contains[nodeid] = known
        return known

    def covering(self, module: Path, mutant: Mutant) -> list[str]:
        """The tests in the selection that run the mutant's lines."""
        key = str(module)
        by_line = self.coverage.lines.get(key, {})
        import_only = self.coverage.import_only.get(key, set())
        lines = range(mutant.line, mutant.end_line + 1)
        if any(line in import_only for line in lines):
            return self._users(key)
        tests: set[str] = set()
        for line in lines:
            tests |= by_line.get(line, set())
        return sorted(t for t in tests if self.contains(t))

    def effective_tests(self, tests: list[str]) -> list[str]:
        """Tests to run for a mutant: coverage-matched tests first, then any `--always-include`."""
        if not self.always_include:
            return tests
        seen = set(tests)
        return [*tests, *(t for t in self.always_include if t not in seen)]

    def _users(self, module: str) -> list[str]:
        """Every test in the selection that runs a line of `module`, worked out once."""
        found = self._module_users.get(module)
        if found is None:
            union: set[str] = set().union(*self.coverage.lines.get(module, {}).values())
            found = sorted(t for t in union if self.contains(t))
            self._module_users[module] = found
        return found


@dataclass
class Outcome:
    status: str
    tests: int
    seconds: float
    seeds: dict[str, str] = field(default_factory=dict)
    killers: list[str] | None = None


def _bound_names(body: list[ast.stmt]) -> set[str]:
    """Names bound directly in a module or class body (defs, assignments, imports)."""
    names: set[str] = set()
    for node in body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            names.add(node.name)
        elif isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name):
                    names.add(target.id)
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            names.add(node.target.id)
        elif isinstance(node, (ast.Import, ast.ImportFrom)):
            for alias in node.names:
                names.add(alias.asname or alias.name.split(".", 1)[0])
    return names


def _under_any(target: str, prefixes: list[str]) -> bool:
    for prefix in prefixes:
        if target == prefix or target.startswith(prefix.rstrip("/") + "/"):
            return True
        if target.startswith(prefix + "::") or target.startswith(prefix + "["):
            return True
    return False


def _module_name(path: Path) -> str:
    """The dotted name `path` is imported as: up from the file while there is an `__init__.py`."""
    parts = [path.stem] if path.name != "__init__.py" else []
    directory = path.parent
    while (directory / "__init__.py").exists():
        parts.insert(0, directory.name)
        directory = directory.parent
    return ".".join(parts)


def _absolute(name: str, raw: str) -> str:
    path, sep, rest = raw.partition("::")
    resolved = Path(path) if Path(path).is_absolute() else (Path.cwd() / path)
    if not resolved.exists():
        raise SystemExit(f"{name}: {path} does not exist")
    return str(resolved.resolve()) + (sep + rest if sep else "")


def _project_relative(name: str, project_dir: Path, raw: str) -> str:
    absolute = _absolute(name, raw)
    path, sep, rest = absolute.partition("::")
    try:
        relative = Path(path).relative_to(project_dir)
    except ValueError as exc:
        raise SystemExit(f"{name}: {raw} is outside {project_dir}") from exc
    return str(relative) + (sep + rest if sep else "")


def _cleanup_leaked_containers(run_id: str) -> int:
    """Remove any running or exited testcontainers labelled for this parity run."""
    try:
        listed = subprocess.run(
            [
                "docker",
                "ps",
                "-aq",
                "--filter",
                f"label=switch.parity_run={run_id}",
            ],
            capture_output=True,
            text=True,
            timeout=10,
        )
    except FileNotFoundError:
        return 0
    except (subprocess.TimeoutExpired, OSError) as exc:
        print(f"[cleanup] docker ps failed: {exc}", file=sys.stderr)
        return 0
    if listed.returncode != 0:
        detail = (listed.stderr or listed.stdout).strip()
        print(
            f"[cleanup] docker ps exited {listed.returncode}: {detail}",
            file=sys.stderr,
        )
        return 0
    leaked = sorted(line.strip() for line in listed.stdout.splitlines() if line.strip())
    if not leaked:
        return 0
    try:
        removed = subprocess.run(
            ["docker", "rm", "-f", *leaked],
            capture_output=True,
            text=True,
            timeout=30,
        )
    except (FileNotFoundError, subprocess.TimeoutExpired, OSError) as exc:
        print(f"[cleanup] docker rm failed: {exc}", file=sys.stderr)
        return 0
    if removed.returncode != 0:
        detail = (removed.stderr or removed.stdout).strip()
        print(
            f"[cleanup] docker rm exited {removed.returncode}: {detail}",
            file=sys.stderr,
        )
        return 0
    print(
        f"[cleanup] removed {len(leaked)} leaked testcontainer(s) for run {run_id}",
        file=sys.stderr,
    )
    return len(leaked)


def _selection(
    name: str,
    project: str,
    paths: list[str],
    dropped: list[str],
    python: str | None,
    test_timeout: int,
) -> Selection:
    project_dir = (REPO_ROOT / project).resolve()
    if python:
        pytest_cmd, python_cmd = [python, "-m", "pytest"], [python]
    else:
        runner = [
            "uv",
            "run",
            "--frozen",
            "--project",
            str(project_dir),
            *PROJECT_EXTRAS.get(project, []),
        ]
        pytest_cmd, python_cmd = [*runner, "pytest"], [*runner, "python"]
    sel = Selection(
        name,
        project_dir,
        [_absolute(name, p) for p in paths],
        [_absolute(name, d) for d in dropped],
        pytest_cmd,
        python_cmd,
    )
    if not _importable(sel, "pytest_cov"):
        raise SystemExit(
            f"{name}: pytest-cov cannot be imported with {' '.join(sel.python_cmd)} in {project_dir}"
        )
    sel.hypothesis = _importable(sel, "hypothesis")
    sel.xdist = _importable(sel, "xdist")
    if test_timeout and _importable(sel, "pytest_timeout"):
        sel.test_timeout = test_timeout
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
    env["COLUMNS"] = "10000"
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
    if (sel.project_dir / "pyproject.toml").exists():
        cmd += ["--cov-config", str(sel.project_dir / "pyproject.toml")]
    for directory in sorted({str(m.parent) for m in modules}):
        cmd += ["--cov", directory]
    if workers and sel.xdist:
        cmd += ["-n", workers]
    cmd += sel.whole_args()
    print(f"[{sel.name}] baseline under coverage", file=sys.stderr)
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
    sel.coverage = CoverageMap.read(cov_file, modules)


def modules_run_by(cov_file: Path, tests: Selection, among: Selection) -> list[Path]:
    """Product files that a test in `among` but not in `tests` runs a line of."""
    data = CoverageData(basename=str(cov_file))
    data.read()
    found: list[Path] = []
    for measured in sorted(data.measured_files()):
        path = Path(measured)
        if not any(path.is_relative_to(root) for root in PRODUCT_ROOTS):
            continue
        for contexts in (data.contexts_by_lineno(measured) or {}).values():
            if any(
                c
                and among.contains(c.rsplit("|", 1)[0])
                and not tests.contains(c.rsplit("|", 1)[0])
                for c in contexts
            ):
                found.append(path)
                break
    return found


def failed_tests(output: str) -> set[str]:
    """Node ids from pytest's short summary (`-rfE`), failures and errors alike."""
    found: set[str] = set()
    for line in output.splitlines():
        match = SUMMARY_LINE.match(line)
        if not match:
            continue
        rest = match.group(2)
        bracket = rest.find("[")
        dash = rest.find(" - ")
        if bracket != -1 and (dash == -1 or bracket < dash):
            # A parametrized id may itself hold " - ": it ends at the "]"
            # followed by the message separator, or at the end of the line.
            close = rest.find("] - ", bracket)
            nodeid = rest[: close + 1] if close != -1 else rest
        else:
            nodeid = rest if dash == -1 else rest[:dash]
        found.add(nodeid.strip())
    return found


def _run_mutant(
    sel: Selection,
    module: Path,
    mutant: Mutant,
    tests: list[str],
    seed: int | None,
    timeout: float,
    matrix: bool,
) -> tuple[str, float, set[str]]:
    with tempfile.TemporaryDirectory(prefix="mutant-") as tmp:
        marker = Path(tmp) / "loaded"
        argsfile = Path(tmp) / "args"
        argsfile.write_text("\n".join(tests) + "\n")
        cmd = [
            *sel.pytest_cmd,
            *sel.config_args(),
            *sel.drop_args(),
            "-p",
            "mutation_plugin",
            "-q",
            "--no-header",
            f"@{argsfile}",
        ]
        cmd += ["-rfE", "--tb=no"] if matrix else ["-x"]
        if seed is not None:
            cmd.append(f"--hypothesis-seed={seed}")
        env = _env(
            {
                "SWITCH_MUTANT": f"{_module_name(module)}:{mutant.index}:{module}",
                "SWITCH_MUTANT_LOADED": str(marker),
            }
        )
        if sel.test_timeout:
            cmd.append(f"--timeout={sel.test_timeout}")
        started = time.monotonic()
        finished = _run_in_group(cmd, sel.project_dir, env, timeout)
        seconds = time.monotonic() - started
        if finished is None:
            return "timeout", seconds, set()
        returncode, stdout = finished
        if returncode == 1:
            return "killed", seconds, failed_tests(stdout) if matrix else set()
        if returncode == 0:
            return ("survived" if marker.exists() else "not-loaded"), seconds, set()
        if returncode == 4 and "not found:" in stdout:
            # A stale or invalid test node id failed collection after imports;
            # never score a missing test id as a kill.
            return f"error (exit {returncode})", seconds, set()
        if returncode in (2, 4) and marker.exists():
            # The mutant loaded and then stopped pytest before any test ran
            # (a conftest or test module failing to import, a collection
            # error): every test fails under it, so it is caught. Usage errors
            # from bad arguments come before anything is imported, so they
            # leave no marker and stay errors.
            return "killed", seconds, set()
        return f"error (exit {returncode})", seconds, set()


def _run_in_group(
    cmd: list[str], cwd: Path, env: dict[str, str], timeout: float
) -> tuple[int, str] | None:
    """Run `cmd` in a process group of its own; `None` if it ran past `timeout`.

    On a timeout the whole group is interrupted, not only `uv`, so pytest
    gets a KeyboardInterrupt and tears down its session fixtures, and with
    them the test database container it started. Only a group still running
    a minute later is killed outright.
    """
    process = subprocess.Popen(
        cmd,
        cwd=cwd,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        start_new_session=True,
    )
    try:
        stdout, _ = process.communicate(timeout=timeout)
        return process.returncode, stdout
    except subprocess.TimeoutExpired:
        os.killpg(process.pid, signal.SIGINT)
        try:
            process.communicate(timeout=60)
        except subprocess.TimeoutExpired:
            os.killpg(process.pid, signal.SIGKILL)
            process.communicate()
        return None


def _judge(
    sel: Selection,
    module: Path,
    mutant: Mutant,
    tests: list[str],
    seeds: list[int],
    timeout: float,
    matrix: bool,
) -> Outcome:
    if not tests:
        return Outcome("no-tests", 0, 0.0, killers=[] if matrix else None)
    runs = seeds if sel.hypothesis else [None]
    per_seed: dict[str, str] = {}
    killers: set[str] | None = None
    total = 0.0
    for seed in runs:
        status, seconds, failed = _run_mutant(
            sel, module, mutant, tests, seed, timeout, matrix
        )
        per_seed[str(seed)] = status
        total += seconds
        killers = failed if killers is None else killers & failed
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
    outcome = Outcome(
        status,
        len(tests),
        total,
        per_seed if sel.hypothesis else {},
    )
    if matrix:
        outcome.killers = sorted(killers or set()) if status == "killed" else []
    return outcome


def _row_key(row: dict) -> tuple:
    return (
        row["module"],
        row["index"],
        row["line"],
        row["operator"],
        row["description"],
    )


def _judge_drop(
    row: dict,
    old: Selection,
    new: Selection,
    module: Path,
    mutant: Mutant,
    covering: dict[str, list[str]],
    seeds: list[int],
    timeout_for,
) -> None:
    """Judge a mutant for dropping tests, running as little as gives the answer.

    The new selection is the old one without the dropped tests, so the old
    selection kills a mutant exactly when the new one does or a dropped test
    does. A parity failure needs a dropped test to kill it and the new
    selection not to. So the dropped tests that run the mutant's lines go
    first, and only if they kill it does the new selection run, stopping at
    its first failure. The old selection's verdict is the dropped tests'
    verdict where they kill, and is not known otherwise (`not-by-dropped`).
    """
    new_tests = set(covering["new"])
    dropped = [t for t in covering["old"] if t not in new_tests]
    if not dropped:
        row["old"] = asdict(Outcome("unaffected", len(covering["old"]), 0.0))
        row["new"] = asdict(Outcome("unaffected", len(covering["new"]), 0.0))
        return
    by_dropped = _judge(old, module, mutant, dropped, seeds, timeout_for(old), False)
    row["dropped"] = asdict(by_dropped)
    if by_dropped.status not in KILLED:
        status = by_dropped.status
        if status in ("survived", "flaky-kill"):
            status = "not-by-dropped"
        row["old"] = asdict(Outcome(status, len(dropped), by_dropped.seconds))
        row["new"] = asdict(Outcome("not-needed", len(covering["new"]), 0.0))
        return
    row["old"] = asdict(by_dropped)
    row["new"] = asdict(
        _judge(
            new,
            module,
            mutant,
            new.effective_tests(covering["new"]),
            seeds,
            timeout_for(new),
            False,
        )
    )


def _parse_lines(spec: str | None) -> tuple[int, int] | None:
    if not spec:
        return None
    start, _, end = spec.partition("-")
    return int(start), int(end or start)


def greedy_cover(kills: dict[str, set[str]]) -> list[str]:
    """Tests that between them kill every killed mutant, chosen greedily.

    Each round takes the test that kills the most mutants not yet killed;
    ties go to the test that kills fewer mutants in all (the more focused
    one), then to the node id, so the choice is the same on every run.
    """
    remaining = set().union(*kills.values()) if kills else set()
    chosen: list[str] = []
    while remaining:
        best = min(
            (t for t in kills if kills[t] & remaining),
            key=lambda t: (-len(kills[t] & remaining), len(kills[t]), t),
        )
        chosen.append(best)
        remaining -= kills[best]
    return chosen


def _matrix_report(results: list[dict], out: Path) -> dict:
    kills: dict[str, set[str]] = defaultdict(set)
    covering: dict[str, int] = defaultdict(int)
    unattributed = 0
    for r in results:
        key = f"{r['module']}#{r['index']}"
        outcome = r["old"]
        for test in outcome.get("covering", []):
            covering[test] += 1
        if outcome["status"] == "killed" and not outcome["killers"]:
            unattributed += 1
        for test in outcome["killers"] or []:
            kills[test].add(key)
    for test in covering:
        kills.setdefault(test, set())
    killed_by: dict[str, int] = defaultdict(int)
    for found in kills.values():
        for key in found:
            killed_by[key] += 1
    needed = set(greedy_cover({t: k for t, k in kills.items() if k}))
    rows = []
    for test in sorted(covering):
        unique = sum(1 for key in kills[test] if killed_by[key] == 1)
        rows.append(
            {
                "test": test,
                "file": test.split("::", 1)[0],
                "covered_mutants": covering[test],
                "kills": len(kills[test]),
                "unique_kills": unique,
                "needed": test in needed,
            }
        )
    with open(out / "tests.csv", "w", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=list(rows[0]) if rows else ["test"])
        writer.writeheader()
        writer.writerows(rows)
    files: dict[str, dict] = defaultdict(
        lambda: {"tests": 0, "killing": 0, "needed": 0, "unique_kills": 0}
    )
    for row in rows:
        f = files[row["file"]]
        f["tests"] += 1
        f["killing"] += row["kills"] > 0
        f["needed"] += row["needed"]
        f["unique_kills"] += row["unique_kills"]
    file_rows = [{"file": k, **v} for k, v in sorted(files.items())]
    with open(out / "files.csv", "w", newline="") as f:
        writer = csv.DictWriter(
            f, fieldnames=["file", "tests", "killing", "needed", "unique_kills"]
        )
        writer.writeheader()
        writer.writerows(file_rows)
    return {
        "tests": len(rows),
        "killing": sum(r["kills"] > 0 for r in rows),
        "needed": len(needed),
        "unattributed_kills": unattributed,
        "files": file_rows,
    }


def _render(report: dict) -> str:
    out = ["# Mutation parity" if not report.get("matrix") else "# Kill matrix", ""]
    if report.get("drop"):
        old, new = report["scores"]["old"], report["scores"]["new"]
        affected = sum(
            1 for r in report["mutants"] if r["old"]["status"] != "unaffected"
        )
        out += [
            f"- {affected} mutants are on lines a dropped test runs; the dropped tests kill {old['killed']} of them.",
            f"- The remaining tests kill {new['killed']} of those {old['killed']}.",
            "",
        ]
    for name in ("old", "new") if not report.get("drop") else ():
        score = report["scores"].get(name)
        if score:
            out.append(
                f"- **{name}**: {score['killed']} of {score['total']} mutants killed ({score['percent']:.1f}%), "
                f"{score['no_tests']} run by no test, {score['unaffected']} unaffected and not run"
            )
    out.append("")
    matrix = report.get("matrix")
    if matrix:
        out += [
            f"{matrix['tests']} tests run a mutated line; {matrix['killing']} kill at least one mutant; "
            f"a greedy cover of every killed mutant needs {matrix['needed']}.",
            "",
        ]
        if matrix["unattributed_kills"]:
            out += [
                f"{matrix['unattributed_kills']} mutants were killed with no failing test named "
                "(a crash, or a failure outside a test): their killers are unknown, so treat the "
                "tests that run them as needed.",
                "",
            ]
        out += [
            "| File | Tests | Killing | Needed | Unique kills |",
            "| --- | --- | --- | --- | --- |",
        ]
        for f in matrix["files"]:
            out.append(
                f"| `{f['file']}` | {f['tests']} | {f['killing']} | {f['needed']} | {f['unique_kills']} |"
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
        flaky = sorted(
            (f for f in failures if f["new"] == "flaky-kill"),
            key=lambda f: (f["module"], f["line"], f["index"]),
        )
        if flaky:
            out += [
                f"## Flaky kills to turn into fixed scenarios: {len(flaky)}",
                "",
                "Killed by the old tests and killed by the new tests on some Hypothesis seeds but not all. "
                "Add a fixed scenario beside the machine rather than keeping a unit test.",
                "",
                "| Module | Line | Operator | Mutant | Seeds |",
                "| --- | --- | --- | --- | --- |",
            ]
            for f in flaky:
                seed_summary = ", ".join(
                    f"{k}={v}" for k, v in (f.get("new_seeds") or {}).items()
                )
                out.append(
                    f"| `{f['module']}` | {f['line']} | {f['operator']} | `{f['description']}` | `{seed_summary}` |"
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
        "--module", action="append", help="product module to mutate (repeatable)"
    )
    parser.add_argument(
        "--old", nargs="+", required=True, help="test paths or node ids as they are"
    )
    new = parser.add_mutually_exclusive_group()
    new.add_argument(
        "--new", nargs="+", help="test paths or node ids that remain, plus replacements"
    )
    new.add_argument(
        "--drop", nargs="+", help="the new selection is the old one without these"
    )
    parser.add_argument(
        "--old-project",
        default="core",
        help="project the old selection runs in (default: core)",
    )
    parser.add_argument(
        "--new-project",
        help="project the new selection runs in (default: the old one's)",
    )
    parser.add_argument(
        "--coverage",
        help="coverage file with per-test contexts to use in place of baseline runs",
    )
    parser.add_argument(
        "--skip-unaffected",
        action="store_true",
        help="do not run mutants whose covering tests are the same in both selections",
    )
    parser.add_argument(
        "--always-include",
        nargs="+",
        default=[],
        help="test paths or node ids always appended to the new selection's covering tests "
        "(for suites whose in-process HTTP calls are missed by per-test coverage)",
    )
    parser.add_argument(
        "--matrix",
        action="store_true",
        help="record which test kills which mutant, for the old selection",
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
        "--timeout",
        type=float,
        help="seconds before a mutant's run counts as timed out "
        "(default: twice the baseline plus a minute, or 900 with --coverage)",
    )
    parser.add_argument(
        "--test-timeout",
        type=int,
        default=60,
        help="seconds one test may take under a mutant before it fails, with "
        "pytest-timeout; 0 for none (default: 60)",
    )
    parser.add_argument(
        "--resume",
        action="store_true",
        help="keep the mutants already judged in --out (rows.jsonl) and run the rest",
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
    seeds = [int(s) for s in args.seeds.split(",") if s.strip()]
    workers = None if args.workers in ("0", "") else args.workers
    new_project = args.new_project or args.old_project
    if args.matrix and (args.new or args.drop):
        raise SystemExit("--matrix looks at the old selection only")
    if args.coverage and new_project != args.old_project:
        raise SystemExit(
            "--coverage is one project's coverage; both selections must be in it"
        )
    if args.skip_unaffected and new_project != args.old_project:
        raise SystemExit("--skip-unaffected needs both selections in one project")

    t = args.test_timeout
    selections = [_selection("old", args.old_project, args.old, [], args.python, t)]
    if args.new:
        selections.append(_selection("new", new_project, args.new, [], args.python, t))
    elif args.drop:
        selections.append(
            _selection("new", new_project, args.old, args.drop, args.python, t)
        )
    if args.always_include:
        if len(selections) != 2:
            raise SystemExit("--always-include requires --new or --drop")
        new_sel = selections[1]
        for raw in args.always_include:
            if _under_any(_absolute("--always-include", raw), new_sel.dropped):
                raise SystemExit(f"--always-include: {raw} is in --drop")
        new_sel.always_include = [
            _project_relative("--always-include", new_sel.project_dir, raw)
            for raw in args.always_include
        ]

    if args.module:
        modules = [Path(m).resolve() for m in args.module]
    elif args.coverage and len(selections) == 2:
        modules = modules_run_by(Path(args.coverage), selections[1], selections[0])
        print(
            f"{len(modules)} product modules run by the dropped tests", file=sys.stderr
        )
    else:
        raise SystemExit(
            "name the modules with --module, or use --drop with --coverage"
        )
    for module in modules:
        if not module.is_file():
            raise SystemExit(f"{module} is not a file")

    if args.coverage:
        shared = CoverageMap.read(Path(args.coverage), modules)
        for sel in selections:
            sel.coverage = shared
    else:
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

    rows_file = out / "rows.jsonl"
    kept: dict[tuple, dict] = {}
    if args.resume and rows_file.exists():
        for line in rows_file.read_text().splitlines():
            row = json.loads(line)
            statuses = [row[k]["status"] for k in ("old", "new") if k in row]
            if any(s.startswith("error") or s == "not-loaded" for s in statuses):
                continue  # judged again
            kept[_row_key(row)] = row
        print(f"resuming: {len(kept)} mutants already judged", file=sys.stderr)
    elif rows_file.exists():
        rows_file.unlink()

    lock = threading.Lock()
    done = 0

    def timeout_for(sel: Selection) -> float:
        if args.timeout:
            return args.timeout
        return 2 * sel.baseline_seconds + 60 if sel.baseline_seconds else 900.0

    def judge(job: tuple[Path, Mutant]) -> dict:
        nonlocal done
        module, mutant = job
        row: dict = {
            "module": str(module.relative_to(REPO_ROOT))
            if module.is_relative_to(REPO_ROOT)
            else str(module),
            **asdict(mutant),
        }
        previous = kept.get(_row_key(row))
        if previous is not None:
            return previous
        covering = {sel.name: sel.covering(module, mutant) for sel in selections}
        if args.drop:
            old, new = selections
            _judge_drop(row, old, new, module, mutant, covering, seeds, timeout_for)
        effective = {
            sel.name: sel.effective_tests(covering[sel.name]) for sel in selections
        }
        unaffected = (
            args.skip_unaffected
            and len(selections) == 2
            and effective["old"] == effective["new"]
        )
        for sel in selections if not args.drop else []:
            if unaffected:
                outcome = Outcome("unaffected", len(effective[sel.name]), 0.0)
            else:
                outcome = _judge(
                    sel,
                    module,
                    mutant,
                    effective[sel.name],
                    seeds,
                    timeout_for(sel),
                    args.matrix,
                )
            row[sel.name] = asdict(outcome)
            if args.matrix:
                row[sel.name]["covering"] = effective[sel.name]
        with lock:
            with rows_file.open("a") as f:
                f.write(json.dumps(row) + "\n")
            done += 1
            verdicts = ", ".join(
                f"{sel.name} {row[sel.name]['status']}" for sel in selections
            )
            print(
                f"[{done}/{len(jobs)}] {row['module']}:{mutant.line} {mutant.operator} `{mutant.description}`: {verdicts}",
                file=sys.stderr,
            )
        return row

    run_id = uuid.uuid4().hex[:12]
    os.environ["SWITCH_TESTCONTAINER_RUN_ID"] = run_id
    try:
        with ThreadPoolExecutor(max_workers=args.jobs) as pool:
            results = list(pool.map(judge, jobs))
    finally:
        _cleanup_leaked_containers(run_id)
        for sel in selections:
            if sel._skipped_stale:
                print(
                    f"[{sel.name}] skipped {len(sel._skipped_stale)} stale test id(s) absent from disk",
                    file=sys.stderr,
                )

    scores: dict[str, dict] = {}
    for sel in selections:
        statuses = [r[sel.name]["status"] for r in results]
        skipped = {"unaffected", "not-by-dropped", "not-needed"}
        if args.drop:
            # Only the mutants a dropped test kills say anything about the drop.
            statuses = [
                r[sel.name]["status"] if r["old"]["status"] in KILLED else "unaffected"
                for r in results
            ]
        counted = [s for s in statuses if s not in skipped]
        killed = sum(s in KILLED for s in counted)
        scores[sel.name] = {
            "killed": killed,
            "total": len(counted),
            "no_tests": counted.count("no-tests"),
            "unaffected": len(statuses) - len(counted),
            "percent": 100.0 * killed / len(counted) if counted else 0.0,
        }
    parity_failures = []
    errors = []
    for r in results:
        for sel in selections:
            status = r[sel.name]["status"]
            if status.startswith("error") or status == "not-loaded":
                errors.append({**r, "selection": sel.name, "status": status})
        if (
            len(selections) == 2
            and r["old"]["status"] in KILLED
            and r["new"]["status"] not in KILLED
        ):
            parity_failures.append(
                {
                    **r,
                    "old": r["old"]["status"],
                    "new": r["new"]["status"],
                    "new_seeds": r["new"].get("seeds", {}),
                }
            )

    report = {
        "modules": [str(m) for m in modules],
        "selections": {
            s.name: {
                "project": str(s.project_dir),
                "paths": s.paths,
                "dropped": s.dropped,
                "hypothesis": s.hypothesis,
                "baseline_seconds": s.baseline_seconds,
            }
            for s in selections
        },
        "coverage": args.coverage,
        "drop": bool(args.drop),
        "seeds": seeds,
        "scores": scores,
        "parity_failures": parity_failures,
        "errors": errors,
        "mutants": results,
    }
    if args.matrix:
        report["matrix"] = _matrix_report(results, out)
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
