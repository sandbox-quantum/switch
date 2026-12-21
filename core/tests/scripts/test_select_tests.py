"""Unit tests for `scripts/test_suite/select_tests.py`."""

from __future__ import annotations

import datetime as dt
import importlib.util
import sqlite3
import sys
from pathlib import Path
from typing import Any

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[3]
_SCRIPT_PATH = _REPO_ROOT / "scripts" / "test_suite" / "select_tests.py"


def _load_module() -> Any:
    spec = importlib.util.spec_from_file_location("select_tests", _SCRIPT_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules["select_tests"] = module
    spec.loader.exec_module(module)
    return module


select_tests_mod = _load_module()


def _bitmask(*lines: int) -> bytes:
    mask = 0
    for ln in lines:
        mask |= 1 << ln
    length = max(1, (mask.bit_length() + 7) // 8)
    return mask.to_bytes(length, "little")


def _make_coverage_db(
    db_path: Path,
    repo_root: Path,
    rows: list[tuple[str, str, tuple[int, ...]]],
) -> None:
    conn = sqlite3.connect(str(db_path))
    cur = conn.cursor()
    cur.execute("CREATE TABLE file (id INTEGER PRIMARY KEY, path TEXT)")
    cur.execute("CREATE TABLE context (id INTEGER PRIMARY KEY, context TEXT)")
    cur.execute(
        "CREATE TABLE line_bits (file_id INTEGER, context_id INTEGER, numbits BLOB)"
    )
    file_ids: dict[str, int] = {}
    ctx_ids: dict[str, int] = {}
    for rel_src, ctx, lines in rows:
        full_src = str((repo_root / rel_src).resolve())
        if full_src not in file_ids:
            fid = len(file_ids) + 1
            file_ids[full_src] = fid
            cur.execute("INSERT INTO file (id, path) VALUES (?, ?)", (fid, full_src))
        if ctx not in ctx_ids:
            cid = len(ctx_ids) + 1
            ctx_ids[ctx] = cid
            cur.execute("INSERT INTO context (id, context) VALUES (?, ?)", (cid, ctx))
        cur.execute(
            "INSERT INTO line_bits (file_id, context_id, numbits) VALUES (?, ?, ?)",
            (file_ids[full_src], ctx_ids[ctx], _bitmask(*lines)),
        )
    conn.commit()
    conn.close()


def _seed_repo(tmp_path: Path) -> Path:
    (tmp_path / "core" / "switch_core" / "alpha").mkdir(parents=True)
    (tmp_path / "core" / "tests" / "switch_core" / "alpha").mkdir(parents=True)
    (tmp_path / "core" / "tests" / "switch_core" / "beta").mkdir(parents=True)
    (tmp_path / "core" / "tests" / "switch_core" / "properties").mkdir(parents=True)

    (tmp_path / "core" / "switch_core" / "alpha" / "mod.py").write_text(
        "LIMIT = 10\n"
        "\n"
        "def first():\n"
        "    x = 1\n"
        "    return x\n"
        "\n"
        "def second():\n"
        "    y = 2\n"
        "    return y\n",
        encoding="utf-8",
    )
    (tmp_path / "core" / "tests" / "switch_core" / "alpha" / "harness.py").write_text(
        "VALUE = 1\n", encoding="utf-8"
    )
    (
        tmp_path / "core" / "tests" / "switch_core" / "alpha" / "test_first.py"
    ).write_text(
        "from .harness import VALUE\ndef test_ok(): assert VALUE == 1\n",
        encoding="utf-8",
    )
    (
        tmp_path / "core" / "tests" / "switch_core" / "alpha" / "test_second.py"
    ).write_text("def test_ok(): pass\n", encoding="utf-8")
    (tmp_path / "core" / "tests" / "switch_core" / "beta" / "test_other.py").write_text(
        "from tests.switch_core.alpha.harness import VALUE\n"
        "def test_ok(): assert VALUE == 1\n",
        encoding="utf-8",
    )
    (
        tmp_path / "core" / "tests" / "switch_core" / "properties" / "test_prop.py"
    ).write_text("def test_ok(): pass\n", encoding="utf-8")
    return tmp_path


def test_build_and_load_coverage_map_round_trip_and_setup_only(tmp_path: Path) -> None:
    repo = _seed_repo(tmp_path)
    db = tmp_path / "core.coverage"
    _make_coverage_db(
        db,
        repo,
        [
            (
                "core/switch_core/alpha/mod.py",
                "tests/switch_core/alpha/test_first.py::test_a|setup",
                (1, 4),
            ),
            (
                "core/switch_core/alpha/mod.py",
                "tests/switch_core/alpha/test_first.py::test_a|run",
                (4, 5),
            ),
            (
                "core/switch_core/alpha/mod.py",
                "tests/switch_core/alpha/test_second.py::test_b|run",
                (8, 9),
            ),
        ],
    )
    payload = select_tests_mod.build_coverage_map(db, repo, commit="abc1234567")
    out = tmp_path / "coverage-map.json.gz"
    select_tests_mod.write_coverage_map(payload, out)
    loaded = select_tests_mod.load_coverage_map(out)

    assert loaded.version == select_tests_mod.MAP_VERSION
    assert loaded.commit == "abc1234567"
    mod_map = loaded.files["core/switch_core/alpha/mod.py"]
    assert mod_map["tests/switch_core/alpha/test_first.py"] == (
        (1 << 1) | (1 << 4) | (1 << 5)
    )
    assert mod_map["tests/switch_core/alpha/test_second.py"] == (1 << 8) | (1 << 9)
    # Line 1 ran only in |setup (never |run); line 4 ran in both.
    assert loaded.setup_only["core/switch_core/alpha/mod.py"] == (1 << 1)


def test_build_coverage_map_fails_loud_without_test_contexts(tmp_path: Path) -> None:
    repo = _seed_repo(tmp_path)
    db = tmp_path / "empty.coverage"
    _make_coverage_db(
        db,
        repo,
        [("core/switch_core/alpha/mod.py", "", (1, 2))],
    )
    with pytest.raises(ValueError, match="No per-test contexts"):
        select_tests_mod.build_coverage_map(db, repo, commit="abc123")


def test_parse_changed_lines_uses_exact_base_coordinates() -> None:
    diff = (
        "diff --git a/core/switch_core/a.py b/core/switch_core/a.py\n"
        "--- a/core/switch_core/a.py\n"
        "+++ b/core/switch_core/a.py\n"
        "@@ -10,2 +25,4 @@ def foo():\n"
        "-old1\n"
        "-old2\n"
        "+new1\n"
    )
    parsed = select_tests_mod.parse_changed_lines(diff)
    assert parsed["core/switch_core/a.py"] == {10, 11}


def test_select_tests_uses_line_level_inside_function_body(tmp_path: Path) -> None:
    repo = _seed_repo(tmp_path)
    now = dt.datetime(2026, 12, 19, 12, 0, 0, tzinfo=dt.UTC)
    cov_map = select_tests_mod.CoverageMap(
        version=2,
        generated_at="2026-12-19T10:00:00Z",
        commit="deadbeef",
        files={
            "core/switch_core/alpha/mod.py": {
                "tests/switch_core/alpha/test_first.py": (1 << 4) | (1 << 5),
                "tests/switch_core/alpha/test_second.py": (1 << 8) | (1 << 9),
            }
        },
    )

    # Line 4 is inside `def first():` body -> selects test_first only.
    res = select_tests_mod.select_tests(
        repo_root=repo,
        changed_files=["core/switch_core/alpha/mod.py"],
        changed_lines={"core/switch_core/alpha/mod.py": {4}},
        coverage_map=cov_map,
        max_age_days=14.0,
        include_properties=False,
        now=now,
    )
    assert res.mode == "selected"
    assert res.selected == ["tests/switch_core/alpha/test_first.py"]


def test_module_level_change_triggers_file_fallback(tmp_path: Path) -> None:
    repo = _seed_repo(tmp_path)
    now = dt.datetime(2026, 12, 19, 12, 0, 0, tzinfo=dt.UTC)
    cov_map = select_tests_mod.CoverageMap(
        version=2,
        generated_at="2026-12-19T10:00:00Z",
        commit="deadbeef",
        files={
            "core/switch_core/alpha/mod.py": {
                "tests/switch_core/alpha/test_first.py": (1 << 4) | (1 << 5),
                "tests/switch_core/alpha/test_second.py": (1 << 8) | (1 << 9),
            }
        },
    )

    # Line 1 is module-level `LIMIT = 10` (even if line 4 also changed) -> file fallback.
    res = select_tests_mod.select_tests(
        repo_root=repo,
        changed_files=["core/switch_core/alpha/mod.py"],
        changed_lines={"core/switch_core/alpha/mod.py": {1, 4}},
        coverage_map=cov_map,
        max_age_days=14.0,
        include_properties=False,
        now=now,
    )
    assert res.mode == "selected"
    assert res.selected == [
        "tests/switch_core/alpha/test_first.py",
        "tests/switch_core/alpha/test_second.py",
    ]


def test_drifted_file_falls_back_to_file_level(tmp_path: Path) -> None:
    repo = _seed_repo(tmp_path)
    now = dt.datetime(2026, 12, 19, 12, 0, 0, tzinfo=dt.UTC)
    cov_map = select_tests_mod.CoverageMap(
        version=2,
        generated_at="2026-12-19T10:00:00Z",
        commit="older",
        files={
            "core/switch_core/alpha/mod.py": {
                "tests/switch_core/alpha/test_first.py": 1 << 4,
                "tests/switch_core/alpha/test_second.py": 1 << 8,
            }
        },
    )

    res = select_tests_mod.select_tests(
        repo_root=repo,
        changed_files=["core/switch_core/alpha/mod.py"],
        changed_lines={"core/switch_core/alpha/mod.py": {4}},
        coverage_map=cov_map,
        max_age_days=14.0,
        include_properties=False,
        now=now,
        drifted_files={"core/switch_core/alpha/mod.py"},
    )
    assert res.mode == "selected"
    assert res.selected == [
        "tests/switch_core/alpha/test_first.py",
        "tests/switch_core/alpha/test_second.py",
    ]
    assert (
        "drifted_file_fallback:alpha/mod.py"
        in res.reasons["tests/switch_core/alpha/test_second.py"]
    )


def test_setup_only_line_change_triggers_full_suite(tmp_path: Path) -> None:
    repo = _seed_repo(tmp_path)
    now = dt.datetime(2026, 12, 19, 12, 0, 0, tzinfo=dt.UTC)
    cov_map = select_tests_mod.CoverageMap(
        version=2,
        generated_at="2026-12-19T10:00:00Z",
        commit="deadbeef",
        files={
            "core/switch_core/alpha/mod.py": {
                "tests/switch_core/alpha/test_first.py": 1 << 4,
            }
        },
        setup_only={"core/switch_core/alpha/mod.py": 1 << 4},
    )

    res = select_tests_mod.select_tests(
        repo_root=repo,
        changed_files=["core/switch_core/alpha/mod.py"],
        changed_lines={"core/switch_core/alpha/mod.py": {4}},
        coverage_map=cov_map,
        max_age_days=14.0,
        include_properties=False,
        now=now,
    )
    assert res.mode == "full_suite"
    assert "setup-only" in (res.fallback_reason or "")


def test_non_core_backend_and_unmapped_core_files_trigger_full_suite(
    tmp_path: Path,
) -> None:
    repo = _seed_repo(tmp_path)
    now = dt.datetime(2026, 12, 19, 12, 0, 0, tzinfo=dt.UTC)
    fresh = select_tests_mod.CoverageMap(
        version=2,
        generated_at="2026-12-19T10:00:00Z",
        commit="deadbeef",
        files={},
    )

    for changed, expected_substr in [
        (["gateway/src/App.tsx"], "non-core backend"),
        (["scripts/test_suite/select_tests.py"], "non-core backend"),
        (["core/switch_core/alpha/new_module.py"], "unmapped switch_core module"),
        (["core/tests/switch_core/alpha/fixture.yaml"], "non-python test fixture"),
        (["core/alembic.ini"], "unmapped core file"),
    ]:
        res = select_tests_mod.select_tests(
            repo_root=repo,
            changed_files=changed,
            changed_lines={},
            coverage_map=fresh,
            max_age_days=14.0,
            include_properties=True,
            now=now,
        )
        assert res.mode == "full_suite", changed
        assert expected_substr in (res.fallback_reason or ""), changed


def test_cross_directory_test_helper_selects_all_importers(tmp_path: Path) -> None:
    repo = _seed_repo(tmp_path)
    now = dt.datetime(2026, 12, 19, 12, 0, 0, tzinfo=dt.UTC)
    fresh = select_tests_mod.CoverageMap(
        version=2,
        generated_at="2026-12-19T10:00:00Z",
        commit="deadbeef",
        files={},
    )

    # `alpha/harness.py` is imported by both `alpha/test_first.py` and `beta/test_other.py`.
    res = select_tests_mod.select_tests(
        repo_root=repo,
        changed_files=["core/tests/switch_core/alpha/harness.py"],
        changed_lines={},
        coverage_map=fresh,
        max_age_days=14.0,
        include_properties=False,
        now=now,
    )
    assert res.mode == "selected"
    assert res.selected == [
        "tests/switch_core/alpha/test_first.py",
        "tests/switch_core/beta/test_other.py",
    ]

    # An unimported helper falls back to full_suite rather than selecting nothing.
    (tmp_path / "core" / "tests" / "orphan_helper.py").write_text(
        "X = 1\n", encoding="utf-8"
    )
    orphan = select_tests_mod.select_tests(
        repo_root=repo,
        changed_files=["core/tests/orphan_helper.py"],
        changed_lines={},
        coverage_map=fresh,
        max_age_days=14.0,
        include_properties=False,
        now=now,
    )
    assert orphan.mode == "full_suite"
    assert "no static importers" in (orphan.fallback_reason or "")


def test_targeted_non_core_and_data_paths_select_owning_tests(tmp_path: Path) -> None:
    repo = _seed_repo(tmp_path)
    (repo / "core" / "tests" / "test_e2e_surface.py").write_text(
        "def test_ok(): pass\n", encoding="utf-8"
    )
    (repo / "core" / "tests" / "switch_core" / "gateway" / "role_matrix").mkdir(
        parents=True
    )
    (
        repo
        / "core"
        / "tests"
        / "switch_core"
        / "gateway"
        / "role_matrix"
        / "test_role_matrix.py"
    ).write_text("def test_ok(): pass\n", encoding="utf-8")
    (repo / "core" / "tests" / "switch_core" / "test_properties_gate.py").write_text(
        "def test_ok(): pass\n", encoding="utf-8"
    )
    (
        repo / "core" / "tests" / "switch_core" / "properties" / "test_contracts.py"
    ).write_text("def test_ok(): pass\n", encoding="utf-8")
    (
        repo
        / "core"
        / "tests"
        / "switch_core"
        / "properties"
        / "test_phase4_harness.py"
    ).write_text("def test_ok(): pass\n", encoding="utf-8")
    now = dt.datetime(2026, 12, 19, 12, 0, 0, tzinfo=dt.UTC)
    fresh = select_tests_mod.CoverageMap(
        version=2,
        generated_at="2026-12-19T10:00:00Z",
        commit="deadbeef",
        files={},
    )

    res = select_tests_mod.select_tests(
        repo_root=repo,
        changed_files=[
            "console/tooling-e2e/surface/server-surface.json",
            "properties/contracts/mcp-tools.json",
            "properties/catalog/skills.yaml",
        ],
        changed_lines={},
        coverage_map=fresh,
        max_age_days=14.0,
        include_properties=False,
        now=now,
    )
    assert res.mode == "selected"
    assert res.selected == [
        "tests/switch_core/gateway/role_matrix/test_role_matrix.py",
        "tests/switch_core/properties/test_contracts.py",
        "tests/switch_core/properties/test_phase4_harness.py",
        "tests/switch_core/test_properties_gate.py",
        "tests/test_e2e_surface.py",
    ]

    # Migrations remain a full-suite trigger.
    mig_res = select_tests_mod.select_tests(
        repo_root=repo,
        changed_files=["core/switch_core/migrations/versions/abc123_add_col.py"],
        changed_lines={},
        coverage_map=fresh,
        max_age_days=14.0,
        include_properties=False,
        now=now,
    )
    assert mig_res.mode == "full_suite"
    assert "core trigger" in (mig_res.fallback_reason or "")

    # Unlisted properties/ files (e.g. divergences.yaml) still trigger full suite,
    # even in mixed PRs that also edit core/ files.
    div_res = select_tests_mod.select_tests(
        repo_root=repo,
        changed_files=[
            "properties/divergences.yaml",
            "core/tests/switch_core/alpha/test_first.py",
        ],
        changed_lines={},
        coverage_map=fresh,
        max_age_days=14.0,
        include_properties=False,
        now=now,
    )
    assert div_res.mode == "full_suite"
    assert "non-core backend" in (div_res.fallback_reason or "")

    # A stale/missing spec in TARGETED_PATH_TESTS fails loud to full_suite.
    (repo / "core" / "tests" / "switch_core" / "test_properties_gate.py").unlink()
    stale_res = select_tests_mod.select_tests(
        repo_root=repo,
        changed_files=["properties/catalog/skills.yaml"],
        changed_lines={},
        coverage_map=fresh,
        max_age_days=14.0,
        include_properties=False,
        now=now,
    )
    assert stale_res.mode == "full_suite"
    assert "stale targeted test spec" in (stale_res.fallback_reason or "")


def test_added_switch_core_module_selects_package_tests_not_full_suite(
    tmp_path: Path,
) -> None:
    repo = _seed_repo(tmp_path)
    now = dt.datetime(2026, 12, 19, 12, 0, 0, tzinfo=dt.UTC)
    fresh = select_tests_mod.CoverageMap(
        version=2,
        generated_at="2026-12-19T10:00:00Z",
        commit="deadbeef",
        files={},
    )

    res = select_tests_mod.select_tests(
        repo_root=repo,
        changed_files=["core/switch_core/alpha/brand_new.py"],
        changed_lines={},
        coverage_map=fresh,
        max_age_days=14.0,
        include_properties=False,
        now=now,
        added_files={"core/switch_core/alpha/brand_new.py"},
    )
    assert res.mode == "selected"
    assert res.selected == [
        "tests/switch_core/alpha/test_first.py",
        "tests/switch_core/alpha/test_second.py",
    ]

    # A new module in a package with no tests directory falls back to full suite.
    no_pkg = select_tests_mod.select_tests(
        repo_root=repo,
        changed_files=["core/switch_core/gamma/brand_new.py"],
        changed_lines={},
        coverage_map=fresh,
        max_age_days=14.0,
        include_properties=False,
        now=now,
        added_files={"core/switch_core/gamma/brand_new.py"},
    )
    assert no_pkg.mode == "full_suite"
    assert "no tests dir" in (no_pkg.fallback_reason or "")


def test_targeted_python_module_unions_static_and_coverage_hits(
    tmp_path: Path,
) -> None:
    repo = _seed_repo(tmp_path)
    for rel in (
        "tests/switch_core/test_official_templates.py",
        "tests/switch_core/test_official_room_templates.py",
        "tests/switch_core/test_template_installs.py",
        "tests/switch_core/test_template_yaml.py",
        "tests/switch_core/test_rooms_yaml.py",
        "tests/switch_core/gateway/test_template_routes.py",
        "tests/switch_core/management/test_template_updates.py",
        "tests/switch_core/management/test_agent_operations.py",
        "tests/switch_core/bridges/agent/operations/test_template_managed_agents.py",
    ):
        p = repo / "core" / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("def test_ok(): pass\n", encoding="utf-8")

    rev_py = repo / "core" / "switch_core" / "official_templates" / "revisions.py"
    rev_py.parent.mkdir(parents=True, exist_ok=True)
    rev_py.write_text("def current_rev():\n    return 1\n", encoding="utf-8")

    now = dt.datetime(2026, 12, 19, 12, 0, 0, tzinfo=dt.UTC)
    cov_map = select_tests_mod.CoverageMap(
        version=2,
        generated_at="2026-12-19T10:00:00Z",
        commit="deadbeef",
        files={
            "core/switch_core/official_templates/revisions.py": {
                "tests/switch_core/beta/test_other.py": 1 << 2,
            }
        },
    )

    res = select_tests_mod.select_tests(
        repo_root=repo,
        changed_files=["core/switch_core/official_templates/revisions.py"],
        changed_lines={"core/switch_core/official_templates/revisions.py": {2}},
        coverage_map=cov_map,
        max_age_days=14.0,
        include_properties=False,
        now=now,
    )
    assert res.mode == "selected"
    assert "tests/switch_core/test_official_templates.py" in res.selected
    assert "tests/switch_core/beta/test_other.py" in res.selected


def test_referenced_non_python_fixture_selects_referencing_test(
    tmp_path: Path,
) -> None:
    repo = _seed_repo(tmp_path)
    (repo / "core" / "tests" / "switch_core" / "alpha" / "sample.json").write_text(
        "{}\n", encoding="utf-8"
    )
    (repo / "core" / "tests" / "switch_core" / "alpha" / "test_first.py").write_text(
        "FIXTURE = 'sample.json'\ndef test_ok(): pass\n", encoding="utf-8"
    )
    now = dt.datetime(2026, 12, 19, 12, 0, 0, tzinfo=dt.UTC)
    fresh = select_tests_mod.CoverageMap(
        version=2,
        generated_at="2026-12-19T10:00:00Z",
        commit="deadbeef",
        files={},
    )

    res = select_tests_mod.select_tests(
        repo_root=repo,
        changed_files=["core/tests/switch_core/alpha/sample.json"],
        changed_lines={},
        coverage_map=fresh,
        max_age_days=14.0,
        include_properties=False,
        now=now,
    )
    assert res.mode == "selected"
    assert res.selected == ["tests/switch_core/alpha/test_first.py"]

    # Fixture loaded via conftest.py expands to every test under that directory.
    (repo / "core" / "tests" / "switch_core" / "alpha" / "conftest.py").write_text(
        "CFG = 'shared.json'\n", encoding="utf-8"
    )
    (repo / "core" / "tests" / "switch_core" / "alpha" / "shared.json").write_text(
        "{}\n", encoding="utf-8"
    )
    conf_res = select_tests_mod.select_tests(
        repo_root=repo,
        changed_files=["core/tests/switch_core/alpha/shared.json"],
        changed_lines={},
        coverage_map=fresh,
        max_age_days=14.0,
        include_properties=False,
        now=now,
    )
    assert conf_res.mode == "selected"
    assert conf_res.selected == [
        "tests/switch_core/alpha/test_first.py",
        "tests/switch_core/alpha/test_second.py",
    ]


def test_always_surface_tests_included_with_properties(tmp_path: Path) -> None:
    repo = _seed_repo(tmp_path)
    surface = (
        repo
        / "core"
        / "tests"
        / "switch_core"
        / "bridges"
        / "agent"
        / "test_mcp_tool_surface.py"
    )
    surface.parent.mkdir(parents=True)
    surface.write_text("def test_ok(): pass\n", encoding="utf-8")
    now = dt.datetime(2026, 12, 19, 12, 0, 0, tzinfo=dt.UTC)
    cov_map = select_tests_mod.CoverageMap(
        version=2,
        generated_at="2026-12-19T10:00:00Z",
        commit="deadbeef",
        files={
            "core/switch_core/alpha/mod.py": {
                "tests/switch_core/alpha/test_first.py": 1 << 4,
            }
        },
    )

    res = select_tests_mod.select_tests(
        repo_root=repo,
        changed_files=["core/switch_core/alpha/mod.py"],
        changed_lines={"core/switch_core/alpha/mod.py": {4}},
        coverage_map=cov_map,
        max_age_days=14.0,
        include_properties=True,
        now=now,
    )
    assert res.mode == "selected"
    assert "tests/switch_core/bridges/agent/test_mcp_tool_surface.py" in res.selected
    assert "tests/switch_core/properties/test_prop.py" in res.selected


def test_method_edit_expands_only_innermost_method_not_whole_class(
    tmp_path: Path,
) -> None:
    repo = _seed_repo(tmp_path)
    cls_mod = repo / "core" / "switch_core" / "alpha" / "service.py"
    cls_mod.write_text(
        "class Service:\n"
        "    TIMEOUT = 5\n"
        "\n"
        "    def setup_only_helper(self):\n"
        "        return 1\n"
        "\n"
        "    def handle_a(self):\n"
        "        return 2\n"
        "\n"
        "    def handle_b(self):\n"
        "        return 3\n",
        encoding="utf-8",
    )
    now = dt.datetime(2026, 12, 19, 12, 0, 0, tzinfo=dt.UTC)
    cov_map = select_tests_mod.CoverageMap(
        version=2,
        generated_at="2026-12-19T10:00:00Z",
        commit="deadbeef",
        files={
            "core/switch_core/alpha/service.py": {
                "tests/switch_core/alpha/test_first.py": (1 << 5) | (1 << 8),
                "tests/switch_core/alpha/test_second.py": 1 << 11,
            }
        },
        setup_only={"core/switch_core/alpha/service.py": 1 << 5},
    )

    # Editing line 11 (`handle_b`) must select only `test_second.py` and NOT
    # trigger a `setup_only` full-suite fallback from `setup_only_helper` (line 5).
    res = select_tests_mod.select_tests(
        repo_root=repo,
        changed_files=["core/switch_core/alpha/service.py"],
        changed_lines={"core/switch_core/alpha/service.py": {11}},
        coverage_map=cov_map,
        max_age_days=14.0,
        include_properties=False,
        now=now,
    )
    assert res.mode == "selected"
    assert res.selected == ["tests/switch_core/alpha/test_second.py"]

    # Editing class-body line 2 (`TIMEOUT = 5`) expands to the enclosing class.
    cls_res = select_tests_mod.select_tests(
        repo_root=repo,
        changed_files=["core/switch_core/alpha/service.py"],
        changed_lines={"core/switch_core/alpha/service.py": {2}},
        coverage_map=cov_map,
        max_age_days=14.0,
        include_properties=False,
        now=now,
    )
    assert cls_res.mode == "full_suite"
    assert "setup-only" in (cls_res.fallback_reason or "")


def test_write_pytest_targets_and_audit_reports(tmp_path: Path) -> None:
    sel_out = tmp_path / "selected.txt"
    sel_res = select_tests_mod.SelectionResult(
        mode="selected",
        fallback_reason=None,
        changed_files=["core/switch_core/a.py"],
        all_test_count=10,
        selected=["tests/switch_core/test_a.py", "tests/switch_core/test_b.py"],
    )
    select_tests_mod.write_pytest_targets(sel_res, sel_out)
    assert sel_out.read_text(encoding="utf-8") == (
        "core/tests/switch_core/test_a.py\ncore/tests/switch_core/test_b.py\n"
    )

    full_out = tmp_path / "full.txt"
    full_res = select_tests_mod.SelectionResult(
        mode="full_suite",
        fallback_reason="coverage map missing",
        changed_files=["core/switch_core/a.py"],
        all_test_count=10,
        selected=[],
    )
    select_tests_mod.write_pytest_targets(full_res, full_out)
    assert full_out.read_text(encoding="utf-8") == "core/tests/\n"

    r1 = tmp_path / "pr1.json"
    r1.write_text(
        '{"mode": "selected", "skipped_pct": 80.0, "fallback_reason": null}',
        encoding="utf-8",
    )
    r2 = tmp_path / "pr2.json"
    r2.write_text(
        '{"mode": "full_suite", "skipped_pct": 0.0, "fallback_reason": "core trigger changed: core/uv.lock"}',
        encoding="utf-8",
    )
    summary = select_tests_mod.audit_reports([r1, r2])
    assert summary["total_prs"] == 2
    assert summary["selected_prs"] == 1
    assert summary["full_suite_prs"] == 1
    assert summary["selected_pct"] == 50.0
    assert summary["avg_skipped_pct"] == 80.0
    assert summary["fallback_reasons"] == {"core trigger changed": 1}
    md = select_tests_mod.format_audit_markdown(summary)
    assert "Core PR Test Selection Audit" in md
    assert "core trigger changed" in md
