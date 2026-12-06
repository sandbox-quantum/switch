"""Inventory of the core test suites, one row per file, for the consolidation plan.

`docs/design/test-suite-consolidation.md` works through the suites area by
area. This writes what each test file costs and what it is worth, so a phase
starts from numbers:

* from the source: lines, uses of mocks and `monkeypatch`, and which other
  test files import it (a file a property checker imports is a harness, not a
  candidate for deletion);
* from collection (`collect_plugin.py`): tests, tests that reach the database,
  Hypothesis tests, property tags, tests kept out of the default run;
* from a measured run, when there is one (`just test-baseline` writes it):
  seconds per file from JUnit XML, and lines of product code that only this
  file's tests run, from coverage with per-test contexts;
* with `--ci-runs N`, from GitHub: how many of the last N failed PR CI runs on
  main failed in this file.

Usage, from the repository root:

    just test-inventory                  # or: uv run --project core scripts/test_suite/inventory.py
    just test-inventory --ci-runs 30

It writes `files.csv`, `areas.csv` and `summary.md` to `--out` (default
`build/test-suite/inventory/`) and prints the summary. Nothing it writes is
meant to be committed.
"""

from __future__ import annotations

import argparse
import ast
import csv
import json
import os
import re
import subprocess
import sys
import tempfile
import xml.etree.ElementTree as ET
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from fnmatch import fnmatch
from pathlib import Path

from coverage import CoverageData

REPO_ROOT = Path(__file__).resolve().parents[2]
TOOLS_DIR = Path(__file__).resolve().parent
MEASURED = REPO_ROOT / "build" / "test-suite"


@dataclass(frozen=True)
class Project:
    key: str
    directory: Path
    extras: tuple[str, ...]

    @property
    def tests(self) -> Path:
        return self.directory / "tests"


PROJECTS = (
    Project("core", REPO_ROOT / "core", ()),
    Project(
        "controller",
        REPO_ROOT / "deploy" / "hosted" / "controller",
        ("--extra", "test"),
    ),
)
PROJECT_BY_KEY = {p.key: p for p in PROJECTS}

# Areas follow the phases in docs/design/test-suite-consolidation.md. Patterns
# are matched against the path under core/tests/switch_core/, first match wins.
CORE_AREAS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("properties", ("properties/*",)),
    (
        "hosted",
        (
            "gateway/test_hosted_*",
            "gateway/test_cloud_controller*",
            "visibility/test_hosted_*",
            "visibility/test_box_*",
            "db/stores/test_hosted_*",
            "accounts/test_organization_purge.py",
            "test_box_*",
            "test_hosted*",
        ),
    ),
    (
        "delivery-bus",
        (
            "delivery/*",
            "transport/*",
            "messages/*",
            "db/stores/test_message_store.py",
            "db/stores/test_delivery_cursor_store.py",
        ),
    ),
    (
        "ownership",
        (
            "test_ownership.py",
            "test_process_lease*",
            "test_room_schedule_ownership.py",
            "clients/*_ownership.py",
            "session_activity/*_ownership.py",
            "bridges/*_ownership.py",
            "bridges/*/*_ownership.py",
            "bridges/agent/protocol/test_controller_presence.py",
            "management/*lease*",
            "management/*ownership*",
        ),
    ),
    ("bridges/collaboration", ("bridges/collaboration/*",)),
    ("bridges/agent", ("bridges/agent/*",)),
    ("bridges/resource", ("bridges/resource/*",)),
    ("gateway", ("gateway/*",)),
    ("connections", ("connections/*",)),
    ("config", ("test_config_*",)),
)

MOCK_PATTERN = re.compile(
    r"\b(MagicMock|AsyncMock|NonCallableMock|Mock|patch|monkeypatch)\b"
)
CI_FAILED_PATTERN = re.compile(
    r"FAILED (?:core/|deploy/hosted/controller/)?(tests/\S+?\.py)::"
)


@dataclass
class Row:
    project: str
    file: str  # relative to the project directory
    area: str
    kind: str  # test | helper
    lines: int = 0
    mock_refs: int = 0
    tests: int = 0
    database_tests: int = 0
    hypothesis_tests: int = 0
    excluded_tests: int = 0
    properties: set[str] = field(default_factory=set)
    seconds: float = 0.0
    unique_lines: int = 0
    ci_failures: int = 0
    imported_by: set[str] = field(default_factory=set)
    imported_by_checker: bool = False


def area_of(project: str, path_in_project: str) -> str:
    if project == "controller":
        return "hosted"
    prefix = "tests/switch_core/"
    if not path_in_project.startswith(prefix):
        return "tooling"
    rest = path_in_project[len(prefix) :]
    for area, patterns in CORE_AREAS:
        if any(fnmatch(rest, p) for p in patterns):
            return area
    if "/" not in rest:
        return "top-level"
    return rest.split("/", 1)[0]


def _source_rows(project: Project) -> dict[str, Row]:
    rows: dict[str, Row] = {}
    for path in sorted(project.tests.rglob("*.py")):
        if (
            "__pycache__" in path.parts
            or "fixtures" in path.relative_to(project.tests).parts[:1]
        ):
            continue
        rel = str(path.relative_to(project.directory))
        text = path.read_text()
        rows[rel] = Row(
            project=project.key,
            file=rel,
            area=area_of(project.key, rel),
            kind="test" if path.name.startswith("test_") else "helper",
            lines=text.count("\n"),
            mock_refs=len(MOCK_PATTERN.findall(text)),
        )
    return rows


def _resolve_module(name: str, roots: list[Path]) -> Path | None:
    relative = Path(*name.split("."))
    for root in roots:
        for candidate in (
            root / relative.with_suffix(".py"),
            root / relative / "__init__.py",
        ):
            if candidate.is_file():
                return candidate
    return None


def imports_of(path: Path, roots: list[Path]) -> set[Path]:
    """Files under the test trees that `path` imports."""
    found: set[Path] = set()
    tree = ast.parse(path.read_text())
    for node in ast.walk(tree):
        names: list[str] = []
        if isinstance(node, ast.Import):
            names = [alias.name for alias in node.names]
        elif isinstance(node, ast.ImportFrom):
            if node.level:
                base = path.parent
                for _ in range(node.level - 1):
                    base = base.parent
                stem = Path(*node.module.split(".")) if node.module else Path()
                targets = [base / stem] if node.module else []
                targets += [base / stem / alias.name for alias in node.names]
                for target in targets:
                    for candidate in (
                        target.with_suffix(".py"),
                        target / "__init__.py",
                    ):
                        if candidate.is_file():
                            found.add(candidate.resolve())
                continue
            if node.module:
                names = [node.module] + [
                    f"{node.module}.{alias.name}" for alias in node.names
                ]
        for name in names:
            resolved = _resolve_module(name, roots)
            if resolved is not None:
                found.add(resolved.resolve())
    found.discard(path.resolve())
    return found


def _link_imports(rows: dict[tuple[str, str], Row]) -> None:
    by_path = {(PROJECT_BY_KEY[p].directory / f).resolve(): (p, f) for p, f in rows}
    roots = [
        root for project in PROJECTS for root in (project.directory, project.tests)
    ]
    for (project_key, file), row in rows.items():
        path = PROJECT_BY_KEY[project_key].directory / file
        for target in imports_of(path, roots):
            target_key = by_path.get(target)
            if target_key is None or target_key == (project_key, file):
                continue
            target_row = rows[target_key]
            target_row.imported_by.add(f"{project_key}:{file}")
            if row.area == "properties" or row.properties:
                target_row.imported_by_checker = True


def _collect(project: Project, rows: dict[tuple[str, str], Row]) -> None:
    with tempfile.NamedTemporaryFile(suffix=".jsonl") as out:
        cmd = [
            "uv", "run", "--frozen", "--project", str(project.directory), *project.extras,
            "pytest", "--collect-only", "-q", "-p", "collect_plugin", "-p", "no:cacheprovider",
            "-m", "", "--rootdir", str(project.directory), "-c", str(project.directory / "pyproject.toml"),
            str(project.tests),
        ]  # fmt: skip
        env = dict(os.environ)
        env["PYTHONPATH"] = os.pathsep.join(
            filter(None, [str(TOOLS_DIR), env.get("PYTHONPATH", "")])
        )
        env["SWITCH_COLLECT_OUT"] = out.name
        print(f"[{project.key}] collecting", file=sys.stderr)
        result = subprocess.run(
            cmd, cwd=project.directory, env=env, capture_output=True, text=True
        )
        if result.returncode != 0:
            tail = "\n".join((result.stdout + result.stderr).splitlines()[-40:])
            raise SystemExit(
                f"[{project.key}] collection failed (exit {result.returncode}):\n{tail}"
            )
        for line in Path(out.name).read_text().splitlines():
            item = json.loads(line)
            row = rows.get((project.key, item["file"]))
            if row is None:
                raise SystemExit(
                    f"[{project.key}] collected {item['nodeid']} from {item['file']}, which the source scan did not find"
                )
            row.tests += 1
            row.database_tests += item["database"]
            row.hypothesis_tests += item["hypothesis"]
            row.excluded_tests += bool(item["excluded_by"])
            row.properties.update(item["properties"])


def file_of_testcase(classname: str, project_dir: Path) -> str | None:
    """The file a JUnit `classname` (`tests.switch_core.x.test_y[.Class]`) came from."""
    parts = classname.split(".")
    for end in range(len(parts), 0, -1):
        candidate = Path(*parts[:end]).with_suffix(".py")
        if (project_dir / candidate).is_file():
            return str(candidate)
    return None


def _junit(project: Project, path: Path, rows: dict[tuple[str, str], Row]) -> None:
    for case in ET.parse(path).getroot().iter("testcase"):
        file = case.get("file") or file_of_testcase(
            case.get("classname", ""), project.directory
        )
        row = rows.get((project.key, file)) if file else None
        if row is None:
            print(
                f"[{project.key}] {path.name}: no file for {case.get('classname')}::{case.get('name')}",
                file=sys.stderr,
            )
            continue
        row.seconds += float(case.get("time") or 0)


def unique_lines_by_file(data: CoverageData) -> Counter[str]:
    """For each test file, the product lines run by its tests and by no other file's."""
    unique: Counter[str] = Counter()
    for measured in data.measured_files():
        for contexts in (data.contexts_by_lineno(measured) or {}).values():
            files = {c.split("::", 1)[0] for c in contexts if "::" in c}
            if len(files) == 1:
                unique[files.pop()] += 1
    return unique


def _coverage(project: Project, path: Path, rows: dict[tuple[str, str], Row]) -> None:
    data = CoverageData(basename=str(path))
    data.read()
    if not data.measured_contexts() - {""}:
        raise SystemExit(
            f"{path} has no per-test contexts; measure with --cov-context=test"
        )
    for file, count in unique_lines_by_file(data).items():
        row = rows.get((project.key, file))
        if row is not None:
            row.unique_lines = count


def _ci_failures(runs: int, rows: dict[tuple[str, str], Row]) -> None:
    listed = subprocess.run(
        ["gh", "run", "list", "--workflow", "pr-ci.yml", "--branch", "main", "--status", "failure",
         "--limit", str(runs), "--json", "databaseId"],
        cwd=REPO_ROOT, capture_output=True, text=True, check=True,
    )  # fmt: skip
    for run in json.loads(listed.stdout):
        log = subprocess.run(
            ["gh", "run", "view", str(run["databaseId"]), "--log-failed"],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
        )
        if log.returncode != 0:
            print(
                f"run {run['databaseId']}: could not read the failed log: {log.stderr.strip()}",
                file=sys.stderr,
            )
            continue
        failed = set(CI_FAILED_PATTERN.findall(log.stdout))
        for file in failed:
            for project in PROJECTS:
                row = rows.get((project.key, file))
                if row is not None:
                    row.ci_failures += 1
                    break


AREA_COLUMNS = (
    "area",
    "files",
    "lines",
    "tests",
    "database_tests",
    "files_with_mocks",
    "seconds",
    "unique_lines",
    "ci_failures",
    "checkers",
)


def summarise(rows: list[Row]) -> list[dict]:
    areas: dict[str, dict] = defaultdict(lambda: dict.fromkeys(AREA_COLUMNS[1:], 0))
    for row in rows:
        if row.kind != "test":
            continue
        a = areas[row.area]
        a["files"] += 1
        a["lines"] += row.lines
        a["tests"] += row.tests
        a["database_tests"] += row.database_tests
        a["files_with_mocks"] += row.mock_refs > 0
        a["seconds"] += row.seconds
        a["unique_lines"] += row.unique_lines
        a["ci_failures"] += row.ci_failures
        a["checkers"] += bool(row.properties)
    return sorted(
        ({"area": k, **v} for k, v in areas.items()), key=lambda a: -a["lines"]
    )


def render(areas: list[dict], measured: bool, ci: bool) -> str:
    columns = [
        "area",
        "files",
        "lines",
        "tests",
        "database_tests",
        "files_with_mocks",
        "checkers",
    ]
    if measured:
        columns += ["seconds", "unique_lines"]
    if ci:
        columns.append("ci_failures")
    out = [
        "# Test suite inventory",
        "",
        "| " + " | ".join(columns) + " |",
        "|" + " --- |" * len(columns),
    ]
    for a in areas:
        out.append(
            "| "
            + " | ".join(
                f"{a[c]:.0f}" if isinstance(a[c], float) else str(a[c]) for c in columns
            )
            + " |"
        )
    totals = {c: sum(a[c] for a in areas) for c in columns[1:]}
    out.append(
        "| **total** | "
        + " | ".join(
            f"{totals[c]:.0f}" if isinstance(totals[c], float) else str(totals[c])
            for c in columns[1:]
        )
        + " |"
    )
    return "\n".join(out)


def main() -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument(
        "--ci-runs",
        type=int,
        default=0,
        help="read the last N failed PR CI runs on main (needs gh)",
    )
    parser.add_argument(
        "--measured",
        default=str(MEASURED),
        help="where `just test-baseline` wrote <project>.junit.xml and <project>.coverage",
    )
    parser.add_argument(
        "--out", default=str(MEASURED / "inventory"), help="report directory"
    )
    args = parser.parse_args()

    rows: dict[tuple[str, str], Row] = {}
    for project in PROJECTS:
        for file, row in _source_rows(project).items():
            rows[(project.key, file)] = row
    for project in PROJECTS:
        _collect(project, rows)
    _link_imports(rows)

    measured = Path(args.measured)
    any_measured = False
    for project in PROJECTS:
        junit = measured / f"{project.key}.junit.xml"
        cov = measured / f"{project.key}.coverage"
        if junit.is_file():
            _junit(project, junit, rows)
            any_measured = True
        if cov.is_file():
            _coverage(project, cov, rows)
            any_measured = True
    if not any_measured:
        print(
            f"No measured run in {measured}; seconds and unique lines are left out (run `just test-baseline`).",
            file=sys.stderr,
        )
    if args.ci_runs:
        _ci_failures(args.ci_runs, rows)

    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    ordered = sorted(rows.values(), key=lambda r: (r.area, r.project, r.file))
    with open(out / "files.csv", "w", newline="") as f:
        writer = csv.writer(f)
        writer.writerow(["project", "file", "area", "kind", "lines", "tests", "database_tests", "hypothesis_tests", "excluded_tests",
                         "mock_refs", "properties", "seconds", "unique_lines", "ci_failures", "imported_by", "imported_by_checker"])  # fmt: skip
        for r in ordered:
            writer.writerow([r.project, r.file, r.area, r.kind, r.lines, r.tests, r.database_tests, r.hypothesis_tests, r.excluded_tests,
                             r.mock_refs, " ".join(sorted(r.properties)), f"{r.seconds:.2f}", r.unique_lines, r.ci_failures,
                             " ".join(sorted(r.imported_by)), r.imported_by_checker])  # fmt: skip
    areas = summarise(ordered)
    with open(out / "areas.csv", "w", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=AREA_COLUMNS)
        writer.writeheader()
        writer.writerows(areas)
    rendered = render(areas, any_measured, bool(args.ci_runs))
    (out / "summary.md").write_text(rendered + "\n")
    print(rendered)
    print(f"\nWritten to {out}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
