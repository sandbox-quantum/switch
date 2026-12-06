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
    env = {
        k: v
        for k, v in os.environ.items()
        if not k.startswith(("PYTEST_", "COV_CORE_", "COVERAGE_"))
    }
    result = subprocess.run(
        [
            sys.executable, str(TOOLS_DIR / "mutation_parity.py"), "--python", sys.executable,
            "--module", str(project / "pkg" / "age.py"),
            "--old", str(project / old), "--new", str(project / new),
            "--old-project", str(project), "--new-project", str(project),
            "--workers", "0", "--jobs", "2", "--out", str(out),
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
