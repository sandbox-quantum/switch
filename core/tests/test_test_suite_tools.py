"""The test suite consolidation tools in scripts/test_suite/.

Mutation parity decides which tests a cleanup PR may delete, so a mutator
that skips a change, or a runner that counts a survivor as killed, would let
a test go that still caught something. These pin what each mutation operator
does and leaves alone, that every mutant of a real module compiles, and,
end to end on a small project, that the runner reports a mutant only the old
tests kill as a parity failure.
"""

from __future__ import annotations

import ast
import csv
import json
import os
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest
from coverage import CoverageData

REPO_ROOT = Path(__file__).resolve().parents[2]
TOOLS_DIR = REPO_ROOT / "scripts" / "test_suite"
sys.path.insert(0, str(TOOLS_DIR))

import inventory  # noqa: E402
import mutation_parity  # noqa: E402
from mutants import apply_mutant, enumerate_mutants  # noqa: E402


def _mutated(source: str) -> list[tuple[str, str]]:
    """Each mutant of `source` as (operator, the mutated source)."""
    source = textwrap.dedent(source)
    return [
        (m.operator, ast.unparse(apply_mutant(source, m.index)))
        for m in enumerate_mutants(source)
    ]


@pytest.mark.parametrize(
    ("source", "operator", "expected"),
    [
        ("x = a >= b", "compare", "x = a < b"),
        ("x = a is None", "compare", "x = a is not None"),
        ("x = a in b", "compare", "x = a not in b"),
        ("x = a and b", "boolean", "x = a or b"),
        ("x = not a", "drop-not", "x = a"),
        ("x = a + b", "arithmetic", "x = a - b"),
        ("x += a", "arithmetic", "x -= a"),
        ("x = True", "constant", "x = False"),
        ("x = 18", "constant", "x = 19"),
        ("def f():\n    return a", "drop-return", "def f():\n    return"),
        ("def f():\n    save()", "drop-call", "def f():\n    pass"),
        ("async def f():\n    await save()", "drop-call", "async def f():\n    pass"),
        ("def f():\n    raise ValueError()", "drop-raise", "def f():\n    pass"),
        ("if ready:\n    go()", "negate-condition", "if not ready:\n    go()"),
    ],
)
def test_each_operator_makes_its_change(
    source: str, operator: str, expected: str
) -> None:
    assert (operator, expected) in _mutated(source)


@pytest.mark.parametrize(
    "source",
    [
        "def f(a: int = 0) -> int:\n    ...",  # only the default is mutated, not the annotations
        "x: Literal[1, 2] = y",
        "if TYPE_CHECKING:\n    import a\n    flag = True",
        "logger.info('x %s', 1 + 2)",
        "f'{a + b}'",
        "def f():\n    'docstring'\n    return",
        "@dataclass(frozen=True)\nclass A:\n    pass",
        "def f():\n    return None",
        "x = 'text'",
    ],
)
def test_what_is_not_behaviour_is_left_alone(source: str) -> None:
    mutated = _mutated(source)
    if source.startswith("def f(a: int = 0)"):
        assert [m for _, m in mutated] == ["def f(a: int=1) -> int:\n    ..."]
    else:
        assert mutated == []


def test_a_falsy_return_keeps_only_its_constant_mutant() -> None:
    assert _mutated("def f():\n    return False") == [
        ("constant", "def f():\n    return True")
    ]


def test_numbering_is_stable_and_every_mutant_of_a_real_module_compiles() -> None:
    path = REPO_ROOT / "core" / "switch_core" / "delivery" / "addressing.py"
    source = path.read_text()
    found = enumerate_mutants(source)
    assert found == enumerate_mutants(source)
    assert len(found) > 50
    original = ast.unparse(ast.parse(source))
    for mutant in found:
        tree = apply_mutant(source, mutant.index)
        compile(tree, str(path), "exec")
        assert ast.unparse(tree) != original, mutant
    with pytest.raises(ValueError, match="does not exist"):
        apply_mutant(source, len(found))


def _small_project(root: Path) -> None:
    (root / "pkg").mkdir()
    (root / "pkg" / "__init__.py").write_text("")
    (root / "pkg" / "age.py").write_text(
        "def is_adult(age):\n    return age >= 18\n\n\ndef unused(a, b):\n    return a + b\n"
    )
    (root / "tests").mkdir()
    (root / "tests" / "test_boundary.py").write_text(
        "from pkg.age import is_adult\n\ndef test_boundary():\n    assert is_adult(18)\n    assert not is_adult(17)\n"
    )
    (root / "tests" / "test_far_from_boundary.py").write_text(
        "from pkg.age import is_adult\n\ndef test_far():\n    assert is_adult(30)\n    assert not is_adult(5)\n"
    )


def _parity(project: Path, old: str, new: str, out: Path) -> tuple[int, dict]:
    return _run_tool(
        project, out, "--old", str(project / old), "--new", str(project / new)
    )


def _run_tool(project: Path, out: Path, *selection: str) -> tuple[int, dict]:
    env = {
        k: v
        for k, v in os.environ.items()
        if not k.startswith(("PYTEST_", "COV_CORE_", "COVERAGE_"))
    }
    result = subprocess.run(
        [
            sys.executable, str(TOOLS_DIR / "mutation_parity.py"), "--python", sys.executable,
            "--module", str(project / "pkg" / "age.py"), *selection,
            "--old-project", str(project), "--workers", "0", "--jobs", "2",
            "--seeds", "0", "--out", str(out),
        ],
        cwd=project, env=env, capture_output=True, text=True, timeout=300,
    )  # fmt: skip
    report_file = out / "report.json"
    assert report_file.exists(), result.stdout + result.stderr
    return result.returncode, json.loads(report_file.read_text())


def test_a_mutant_only_the_old_tests_kill_is_a_parity_failure(tmp_path: Path) -> None:
    project = tmp_path / "project"
    project.mkdir()
    _small_project(project)

    code, report = _parity(
        project,
        "tests/test_boundary.py",
        "tests/test_far_from_boundary.py",
        tmp_path / "weaker",
    )
    assert code == 1, report
    assert [(f["operator"], f["description"]) for f in report["parity_failures"]] == [
        ("constant", "18 -> 19")
    ]
    assert report["errors"] == []
    unused = [r for r in report["mutants"] if r["line"] == 6]
    assert {r["operator"] for r in unused} == {"drop-return", "arithmetic"}
    assert (
        {r["old"]["status"] for r in unused}
        == {r["new"]["status"] for r in unused}
        == {"no-tests"}
    )

    code, report = _parity(
        project,
        "tests/test_far_from_boundary.py",
        "tests/test_boundary.py",
        tmp_path / "stronger",
    )
    assert code == 0, report
    assert report["parity_failures"] == []
    assert (
        report["scores"]["new"]["killed"]
        == report["scores"]["new"]["total"] - report["scores"]["new"]["no_tests"]
    )


def test_dropping_the_boundary_test_is_the_same_parity_failure(tmp_path: Path) -> None:
    project = tmp_path / "project"
    project.mkdir()
    _small_project(project)

    code, report = _run_tool(
        project, tmp_path / "drop",
        "--old", str(project / "tests"), "--drop", str(project / "tests" / "test_boundary.py"),
        "--skip-unaffected",
    )  # fmt: skip
    assert code == 1, report
    assert [f["description"] for f in report["parity_failures"]] == ["18 -> 19"]
    # The unused function's mutants are run by no test in either selection, so
    # nothing about them differs and they are not run.
    unused = [r for r in report["mutants"] if r["line"] == 6]
    assert {r["new"]["status"] for r in unused} == {"unaffected"}


def test_the_matrix_names_the_test_only_it_kills_with(tmp_path: Path) -> None:
    project = tmp_path / "project"
    project.mkdir()
    _small_project(project)

    code, report = _run_tool(
        project, tmp_path / "matrix", "--old", str(project / "tests"), "--matrix"
    )
    assert code == 0, report
    killers = {
        r["description"]: r["old"]["killers"]
        for r in report["mutants"]
        if r["line"] == 2
    }
    assert killers["18 -> 19"] == ["tests/test_boundary.py::test_boundary"]
    assert killers["return age >= 18 -> return None"] == [
        "tests/test_boundary.py::test_boundary",
        "tests/test_far_from_boundary.py::test_far",
    ]
    rows = {
        row["test"]: row
        for row in csv.DictReader((tmp_path / "matrix" / "tests.csv").open())
    }
    assert rows["tests/test_boundary.py::test_boundary"]["needed"] == "True"
    assert rows["tests/test_far_from_boundary.py::test_far"]["needed"] == "False"


def _counting_project(root: Path) -> None:
    (root / "pkg").mkdir()
    (root / "pkg" / "__init__.py").write_text("")
    (root / "pkg" / "count.py").write_text(
        "def count_down(n):\n    steps = 0\n    while n > 0:\n        n -= 1\n        steps += 1\n    return steps\n"
    )
    (root / "tests").mkdir()
    (root / "tests" / "test_count.py").write_text(
        "from pkg.count import count_down\n\ndef test_count():\n    assert count_down(3) == 3\n"
    )


def _count_tool(project: Path, out: Path, *extra: str) -> subprocess.CompletedProcess:
    env = {
        k: v
        for k, v in os.environ.items()
        if not k.startswith(("PYTEST_", "COV_CORE_", "COVERAGE_"))
    }
    return subprocess.run(
        [
            sys.executable, str(TOOLS_DIR / "mutation_parity.py"), "--python", sys.executable,
            "--module", str(project / "pkg" / "count.py"), "--old", str(project / "tests"),
            "--old-project", str(project), "--workers", "0", "--jobs", "2",
            "--seeds", "0", "--operator", "arithmetic", "--out", str(out), *extra,
        ],
        cwd=project, env=env, capture_output=True, text=True, timeout=300,
    )  # fmt: skip


def test_a_mutant_that_hangs_a_test_is_killed_by_either_timeout(tmp_path: Path) -> None:
    project = tmp_path / "project"
    project.mkdir()
    _counting_project(project)

    # `n -= 1` becoming `n += 1` never ends. With a cap per test, that test
    # fails, which is a kill; without one, the run's own deadline stops it.
    _count_tool(project, tmp_path / "per-test", "--test-timeout", "1", "--lines", "4")
    [row] = json.loads((tmp_path / "per-test" / "report.json").read_text())["mutants"]
    assert row["old"]["status"] == "killed"

    _count_tool(
        project,
        tmp_path / "per-run",
        "--test-timeout",
        "0",
        "--timeout",
        "2",
        "--lines",
        "4",
    )
    [row] = json.loads((tmp_path / "per-run" / "report.json").read_text())["mutants"]
    assert row["old"]["status"] == "timeout"


def test_a_mutant_that_breaks_a_conftest_import_is_killed(tmp_path: Path) -> None:
    project = tmp_path / "project"
    project.mkdir()
    _counting_project(project)
    (project / "tests" / "conftest.py").write_text(
        "from pkg.count import count_down\n\nassert count_down(2) == 2\n"
    )

    # `steps += 1` becoming `steps -= 1` fails the conftest's own check, so
    # pytest stops before any test runs.
    _count_tool(project, tmp_path / "out", "--lines", "5")
    report = json.loads((tmp_path / "out" / "report.json").read_text())
    [row] = report["mutants"]
    assert row["old"]["status"] == "killed"
    assert report["errors"] == []


def test_a_resumed_run_keeps_what_was_judged(tmp_path: Path) -> None:
    project = tmp_path / "project"
    project.mkdir()
    _counting_project(project)
    out = tmp_path / "out"

    _count_tool(project, out, "--lines", "5")
    first = json.loads((out / "report.json").read_text())["mutants"]
    assert len((out / "rows.jsonl").read_text().splitlines()) == len(first) == 1

    resumed = _count_tool(project, out, "--resume", "--test-timeout", "2")
    assert "resuming: 1 mutants already judged" in resumed.stderr
    second = json.loads((out / "report.json").read_text())["mutants"]
    assert [r for r in second if r["line"] == 5] == first
    assert len(second) == 2


def test_failed_tests_reads_node_ids_from_the_short_summary() -> None:
    output = "\n".join(
        [
            "F.E",
            "FAILED tests/test_a.py::test_one - AssertionError: assert 1 == 2",
            "FAILED tests/test_a.py::test_two[a - b] - assert False",
            "ERROR tests/test_b.py::test_setup - RuntimeError",
            "FAILED tests/test_c.py::TestX::test_plain",
            "1 failed, 2 passed",
        ]
    )
    assert mutation_parity.failed_tests(output) == {
        "tests/test_a.py::test_one",
        "tests/test_a.py::test_two[a - b]",
        "tests/test_b.py::test_setup",
        "tests/test_c.py::TestX::test_plain",
    }


def test_greedy_cover_keeps_a_test_for_every_killed_mutant() -> None:
    kills = {
        "broad": {"m1", "m2", "m3"},
        "narrow": {"m1"},
        "only_m4": {"m4"},
        "subset": {"m2", "m3"},
    }
    assert mutation_parity.greedy_cover(kills) == ["broad", "only_m4"]
    assert mutation_parity.greedy_cover({}) == []


@pytest.mark.parametrize(
    ("project", "path", "area"),
    [
        ("core", "tests/switch_core/gateway/test_hosted_controller.py", "hosted"),
        ("core", "tests/switch_core/gateway/test_tenant_api_routes.py", "gateway"),
        ("core", "tests/switch_core/delivery/test_router.py", "delivery-bus"),
        ("core", "tests/switch_core/db/stores/test_message_store.py", "delivery-bus"),
        (
            "core",
            "tests/switch_core/bridges/collaboration/test_bridge_ownership.py",
            "ownership",
        ),
        (
            "core",
            "tests/switch_core/bridges/collaboration/test_slack_adapter.py",
            "bridges/collaboration",
        ),
        ("core", "tests/switch_core/accounts/test_ownership_transfer.py", "accounts"),
        ("core", "tests/switch_core/test_config_smtp.py", "config"),
        ("core", "tests/switch_core/test_rooms_yaml.py", "top-level"),
        ("core", "tests/switch_core/properties/test_delivery_machine.py", "properties"),
        ("core", "tests/test_e2e_surface.py", "tooling"),
        ("controller", "tests/test_reaper.py", "hosted"),
    ],
)
def test_area_of_follows_the_phases(project: str, path: str, area: str) -> None:
    assert inventory.area_of(project, path) == area


def test_imports_of_finds_absolute_and_relative_imports_in_the_test_trees(
    tmp_path: Path,
) -> None:
    tests = tmp_path / "tests"
    (tests / "pkg").mkdir(parents=True)
    (tests / "__init__.py").write_text("")
    (tests / "pkg" / "__init__.py").write_text("")
    (tests / "helpers.py").write_text("")
    (tests / "pkg" / "harness.py").write_text("")
    user = tests / "pkg" / "test_user.py"
    user.write_text(
        "import os\nfrom tests.helpers import thing\nfrom .harness import Harness\nfrom . import harness\n"
    )
    assert inventory.imports_of(user, [tmp_path]) == {
        (tests / "helpers.py").resolve(),
        (tests / "pkg" / "harness.py").resolve(),
    }


def test_file_of_testcase_drops_classes_from_the_junit_classname(
    tmp_path: Path,
) -> None:
    (tmp_path / "tests" / "a").mkdir(parents=True)
    (tmp_path / "tests" / "a" / "test_b.py").write_text("")
    assert inventory.file_of_testcase("tests.a.test_b", tmp_path) == "tests/a/test_b.py"
    assert (
        inventory.file_of_testcase("tests.a.test_b.TestThing", tmp_path)
        == "tests/a/test_b.py"
    )
    assert inventory.file_of_testcase("tests.a.test_missing", tmp_path) is None


def test_unique_lines_count_lines_only_one_file_runs() -> None:
    data = CoverageData(no_disk=True)
    data.set_context("tests/test_a.py::test_one|run")
    data.add_lines({"/src/m.py": [1, 2]})
    data.set_context("tests/test_a.py::test_two|run")
    data.add_lines({"/src/m.py": [4]})
    data.set_context("tests/test_b.py::test_one|run")
    data.add_lines({"/src/m.py": [2, 3]})
    data.set_context("")
    data.add_lines({"/src/m.py": [5]})
    assert inventory.unique_lines_by_file(data) == {
        "tests/test_a.py": 2,
        "tests/test_b.py": 1,
    }


def test_always_include_catches_mutants_missed_by_per_test_coverage(
    tmp_path: Path,
) -> None:
    project = tmp_path / "project"
    project.mkdir()
    _small_project(project)
    # Simulate an HTTP/contract suite that kills `18 -> 19` but is absent from
    # the pre-recorded coverage file (e.g. an in-process ASGI client).
    fallback = project / "tests" / "test_fallback.py"
    fallback.write_text(
        "from pkg.age import is_adult\n\ndef test_fallback():\n    assert is_adult(18)\n    assert not is_adult(17)\n"
    )
    cov_file = tmp_path / "baseline.coverage"
    data = CoverageData(basename=str(cov_file))
    age_path = str((project / "pkg" / "age.py").resolve())
    data.set_context("tests/test_boundary.py::test_boundary|run")
    data.add_lines({age_path: [2]})
    data.set_context("tests/test_far_from_boundary.py::test_far|run")
    data.add_lines({age_path: [2]})
    data.write()

    code, report = _run_tool(
        project,
        tmp_path / "without-always",
        "--coverage",
        str(cov_file),
        "--old",
        str(project / "tests"),
        "--drop",
        str(project / "tests" / "test_boundary.py"),
        "--skip-unaffected",
    )
    assert code == 1, report
    assert [f["description"] for f in report["parity_failures"]] == ["18 -> 19"]

    code, report = _run_tool(
        project,
        tmp_path / "with-always",
        "--coverage",
        str(cov_file),
        "--old",
        str(project / "tests"),
        "--drop",
        str(project / "tests" / "test_boundary.py"),
        "--always-include",
        str(fallback),
        "--skip-unaffected",
    )
    assert code == 0, report
    assert report["parity_failures"] == []

    # `--always-include` pointing at the whole tests directory must NOT re-run
    # the dropped boundary test (its `--ignore`/`--deselect` still applies).
    fallback.unlink()
    code, report = _run_tool(
        project,
        tmp_path / "always-dir-excludes-drop",
        "--coverage",
        str(cov_file),
        "--old",
        str(project / "tests"),
        "--drop",
        str(project / "tests" / "test_boundary.py"),
        "--always-include",
        str(project / "tests"),
        "--skip-unaffected",
    )
    assert code == 1, report
    assert [f["description"] for f in report["parity_failures"]] == ["18 -> 19"]


def test_render_groups_flaky_kills_for_fixed_scenario_triage() -> None:
    report = {
        "drop": True,
        "scores": {
            "old": {
                "killed": 2,
                "total": 2,
                "no_tests": 0,
                "unaffected": 0,
                "percent": 100.0,
            },
            "new": {
                "killed": 0,
                "total": 2,
                "no_tests": 0,
                "unaffected": 0,
                "percent": 0.0,
            },
        },
        "mutants": [
            {"old": {"status": "killed"}, "new": {"status": "flaky-kill"}},
            {"old": {"status": "killed"}, "new": {"status": "survived"}},
        ],
        "parity_failures": [
            {
                "module": "core/switch_core/b.py",
                "index": 1,
                "line": 20,
                "operator": "compare",
                "description": "a >= b -> a < b",
                "old": "killed",
                "new": "flaky-kill",
                "new_seeds": {"0": "killed", "1": "survived"},
            },
            {
                "module": "core/switch_core/a.py",
                "index": 0,
                "line": 10,
                "operator": "constant",
                "description": "1 -> 2",
                "old": "killed",
                "new": "survived",
                "new_seeds": {"0": "survived"},
            },
        ],
        "errors": [],
    }
    rendered = mutation_parity._render(report)
    assert "## Flaky kills to turn into fixed scenarios: 1" in rendered
    assert "`0=killed, 1=survived`" in rendered


def test_cleanup_leaked_containers_filters_by_run_label_and_checks_errors(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    calls: list[list[str]] = []

    def fake_run(cmd: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        calls.append(cmd)
        if cmd[:2] == ["docker", "ps"]:
            return subprocess.CompletedProcess(cmd, 0, "c-run-1\nc-run-2\n", "")
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(mutation_parity.subprocess, "run", fake_run)
    removed = mutation_parity._cleanup_leaked_containers("run123")
    assert removed == 2
    assert calls == [
        ["docker", "ps", "-aq", "--filter", "label=switch.parity_run=run123"],
        ["docker", "rm", "-f", "c-run-1", "c-run-2"],
    ]

    def fake_fail(
        cmd: list[str], **_kwargs: object
    ) -> subprocess.CompletedProcess[str]:
        if cmd[:2] == ["docker", "ps"]:
            return subprocess.CompletedProcess(cmd, 0, "c-run-3\n", "")
        return subprocess.CompletedProcess(cmd, 1, "", "permission denied")

    monkeypatch.setattr(mutation_parity.subprocess, "run", fake_fail)
    assert mutation_parity._cleanup_leaked_containers("run456") == 0
    assert "docker rm exited 1" in capsys.readouterr().err


def test_contains_skips_stale_deleted_files_and_functions(tmp_path: Path) -> None:
    tests = tmp_path / "tests"
    tests.mkdir()
    (tests / "test_live.py").write_text(
        "from other import test_imported\n"
        "test_bound = lambda: None\n"
        "def test_kept():\n    pass\n"
        "def test_other_fn():\n    pass\n\n"
        "class TestGroup:\n    def test_member(self):\n        pass\n"
    )
    sel = mutation_parity.Selection("new", tmp_path, [str(tests.resolve())], [], [], [])
    assert sel.contains("tests/test_live.py::test_kept")
    assert sel.contains("tests/test_live.py::test_kept[param-1]")
    assert sel.contains("tests/test_live.py::test_kept[a::b]")
    assert sel.contains("tests/test_live.py::test_bound")
    assert sel.contains("tests/test_live.py::test_imported")
    assert sel.contains("tests/test_live.py::TestGroup::test_member")
    # Method name defined at module scope does NOT match inside TestGroup.
    assert not sel.contains("tests/test_live.py::TestGroup::test_other_fn")
    assert not sel.contains("tests/test_live.py::test_deleted")
    assert not sel.contains("tests/test_deleted_file.py::test_anything")
