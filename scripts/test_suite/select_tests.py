"""Coverage-backed PR test selection for `core/tests/`.

Two subcommands:
- `build-map`: condense a `pytest --cov=switch_core --cov-context=test` SQLite
  `.coverage` file into a compact gzipped JSON reverse map (~0.5 MB) mapping
  each `core/switch_core/**/*.py` file to `{test_file: hex_line_bitmask}` plus
  per-file `setup_only` line masks for lines executed only in fixture setup/
  teardown contexts.
- `select`: given a git diff (`<base>...<head>`) and a coverage map, select the
  minimal set of `core/tests/` files whose covered lines intersect the changed
  hunks (expanded to enclosing functions/classes in `base` coordinates), with
  fail-safe fallbacks to file-level coverage or the full suite whenever
  selection could under-select.
"""

from __future__ import annotations

import argparse
import ast
import csv
import datetime as dt
import fnmatch
import gzip
import json
import re
import sqlite3
import subprocess
import sys
from collections import Counter, defaultdict, deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

MAP_VERSION = 2

# Changes to these files affect test collection, dependencies, or shared fixtures
# across the whole suite, so selection always falls back to running everything.
FULL_SUITE_TRIGGERS: frozenset[str] = frozenset(
    {
        "core/pyproject.toml",
        "core/uv.lock",
        "core/tests/conftest.py",
    }
)

# Core directory prefixes whose changes affect schema/runtime across all tests.
FULL_SUITE_PREFIXES: tuple[str, ...] = ("core/switch_core/migrations/versions/",)

# Non-core paths that trigger the `backend` filter in `.github/workflows/pr-ci.yml`
# (or change the selector itself). Checked AFTER `TARGETED_PATH_TESTS`, so any
# non-core backend path without an explicit targeted mapping (including unlisted
# files under `properties/`, such as `properties/divergences.yaml`) falls back
# to the full suite.
NON_CORE_BACKEND_PATHS: tuple[str, ...] = (
    ".github/workflows/pr-ci.yml",
    "ruff.toml",
    "justfile",
    "gateway/src/App.tsx",
    "scripts/check_migration_heads_for_open_prs.py",
    "scripts/pin_chart_images.py",
    "scripts/prune_dev_packages.py",
    "scripts/test_suite/select_tests.py",
    "decision/tests/fixtures/",
    "properties/",
)

# Paths (non-core or non-Python data under `core/`) whose owning tests in
# `core/tests/` are known statically. Entries ending with `/` match as directory
# prefixes; test targets ending with `/` select every test file under that
# directory, and targets containing `*` match with `fnmatch`.
TARGETED_PATH_TESTS: tuple[tuple[str, tuple[str, ...]], ...] = (
    (
        "console/tooling-e2e/surface/",
        (
            "tests/test_e2e_surface.py",
            "tests/switch_core/gateway/role_matrix/test_role_matrix.py",
        ),
    ),
    (
        "scripts/e2e_surface.py",
        (
            "tests/test_e2e_surface.py",
            "tests/switch_core/gateway/role_matrix/test_role_matrix.py",
        ),
    ),
    (
        "properties/contracts/",
        (
            "tests/switch_core/properties/test_contracts.py",
            "tests/switch_core/properties/test_phase4_harness.py",
        ),
    ),
    (
        "properties/catalog/",
        ("tests/switch_core/test_properties_gate.py",),
    ),
    (
        "properties/http/",
        ("tests/switch_core/properties/test_http_surface.py",),
    ),
    (
        "properties/diff/",
        ("tests/switch_core/properties/test_phase4_harness.py",),
    ),
    (
        "properties/specs/",
        (
            "tests/switch_core/test_properties_gate.py",
            "tests/switch_core/properties/test_delivery_machine.py",
            "tests/switch_core/properties/test_ownership_machine.py",
            "tests/switch_core/properties/test_phase4_harness.py",
        ),
    ),
    (
        "deploy/hosted/controller/",
        (
            "tests/switch_core/properties/test_hosted_cluster_machine.py",
            "tests/switch_core/properties/test_hosted_rollout_machine.py",
            "tests/switch_core/providers/test_provider_support.py",
            "tests/switch_core/test_migration_hosted_machines.py",
        ),
    ),
    (
        "deploy/hosted/contract/rbac.json",
        (
            "tests/switch_core/properties/test_hosted_cluster_machine.py",
            "tests/switch_core/properties/test_hosted_rollout_machine.py",
            "tests/switch_core/providers/test_provider_support.py",
        ),
    ),
    (
        "core/switch_core/connections/catalog/",
        (
            "tests/switch_core/connections/",
            "tests/switch_core/gateway/test_connection_catalog.py",
            "tests/switch_core/gateway/test_service_flows.py",
            "tests/switch_core/gateway/test_service_keys.py",
            "tests/switch_core/gateway/test_service_paste.py",
            "tests/switch_core/gateway/role_matrix/test_role_matrix.py",
            "tests/switch_core/gateway/role_matrix/test_flags_match_routes.py",
        ),
    ),
    (
        "core/switch_core/official_templates/",
        (
            "tests/switch_core/test_official_templates.py",
            "tests/switch_core/test_official_room_templates.py",
            "tests/switch_core/test_template_installs.py",
            "tests/switch_core/test_template_yaml.py",
            "tests/switch_core/test_rooms_yaml.py",
            "tests/switch_core/gateway/test_template_routes.py",
            "tests/switch_core/management/test_template_updates.py",
            "tests/switch_core/management/test_agent_operations.py",
            "tests/switch_core/bridges/agent/operations/test_template_managed_agents.py",
        ),
    ),
)

# Fast contract/surface checks run alongside `tests/switch_core/properties/` when
# `include_properties=True`.
ALWAYS_SURFACE_TESTS: tuple[str, ...] = (
    "tests/switch_core/bridges/agent/test_mcp_tool_surface.py",
)

# Non-code docs under `core/` that cannot affect test outcomes.
IGNORED_CORE_DOCS: frozenset[str] = frozenset({"core/README.md"})

_HUNK_RE = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")


@dataclass(frozen=True)
class CoverageMap:
    version: int
    generated_at: str
    commit: str
    files: dict[str, dict[str, int]]
    setup_only: dict[str, int] = field(default_factory=dict)

    def age_days(self, now: dt.datetime) -> float:
        stamp = dt.datetime.fromisoformat(self.generated_at.replace("Z", "+00:00"))
        return (now - stamp).total_seconds() / 86400.0


@dataclass
class SelectionResult:
    mode: str  # "selected" | "full_suite"
    fallback_reason: str | None
    changed_files: list[str]
    all_test_count: int
    selected: list[str]
    reasons: dict[str, list[str]] = field(default_factory=dict)

    @property
    def selected_count(self) -> int:
        return self.all_test_count if self.mode == "full_suite" else len(self.selected)

    @property
    def skipped_count(self) -> int:
        return max(0, self.all_test_count - self.selected_count)

    @property
    def skipped_pct(self) -> float:
        if self.all_test_count == 0:
            return 0.0
        return 100.0 * self.skipped_count / self.all_test_count


def _parse_context(ctx: str) -> tuple[str, str] | None:
    """Return `(test_file, phase)` for a pytest-cov context string, or None."""
    if not ctx or "::" not in ctx:
        return None
    node_id, _, phase = ctx.rpartition("|")
    if not node_id:
        node_id, phase = ctx, "run"
    tf = node_id.split("::", 1)[0]
    if tf.startswith("core/"):
        tf = tf[len("core/") :]
    if not (tf.startswith("tests/") and tf.endswith(".py")):
        return None
    return tf, phase


def build_coverage_map(
    coverage_db: Path,
    repo_root: Path,
    commit: str,
) -> dict[str, Any]:
    """Read a coverage.py SQLite DB with per-test contexts and return the map dict."""
    if not coverage_db.exists():
        raise FileNotFoundError(f"Coverage database not found: {coverage_db}")

    prefix = str(repo_root.resolve()) + "/"
    conn = sqlite3.connect(str(coverage_db))
    try:
        cur = conn.cursor()
        files: dict[int, str] = {}
        for fid, path in cur.execute("SELECT id, path FROM file"):
            rel = path[len(prefix) :] if path.startswith(prefix) else path
            if rel.startswith("core/switch_core/") and rel.endswith(".py"):
                files[fid] = rel

        ctx_info: dict[int, tuple[str, str]] = {}
        for cid, ctx in cur.execute("SELECT id, context FROM context"):
            parsed = _parse_context(ctx)
            if parsed is not None:
                ctx_info[cid] = parsed

        if not ctx_info:
            raise ValueError(
                f"No per-test contexts found in {coverage_db}; "
                "run pytest with --cov=switch_core --cov-context=test"
            )

        prod_tf_bits: dict[str, dict[str, int]] = defaultdict(lambda: defaultdict(int))
        prod_run_union: dict[str, int] = defaultdict(int)
        prod_setup_union: dict[str, int] = defaultdict(int)

        for fid, cid, numbits in cur.execute(
            "SELECT file_id, context_id, numbits FROM line_bits"
        ):
            prod = files.get(fid)
            info = ctx_info.get(cid)
            if prod is None or info is None:
                continue
            tf, phase = info
            bits = int.from_bytes(numbits, "little")
            prod_tf_bits[prod][tf] |= bits
            if phase in ("setup", "teardown"):
                prod_setup_union[prod] |= bits
            else:
                prod_run_union[prod] |= bits
    finally:
        conn.close()

    if not prod_tf_bits:
        raise ValueError(f"No switch_core line coverage recorded in {coverage_db}")

    serialized = {
        prod: {tf: format(bits, "x") for tf, bits in sorted(tfs.items()) if bits}
        for prod, tfs in sorted(prod_tf_bits.items())
    }
    setup_only = {
        prod: format(mask, "x")
        for prod in sorted(prod_setup_union)
        if (mask := prod_setup_union[prod] & ~prod_run_union[prod])
    }
    return {
        "version": MAP_VERSION,
        "generated_at": dt.datetime.now(dt.UTC)
        .replace(microsecond=0)
        .isoformat()
        .replace("+00:00", "Z"),
        "commit": commit,
        "files": serialized,
        "setup_only": setup_only,
    }


def write_coverage_map(payload: dict[str, Any], output_path: Path) -> None:
    output_path.parent.mkdir(parents=True, exist_ok=True)
    raw = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    if output_path.suffix == ".gz":
        output_path.write_bytes(gzip.compress(raw, compresslevel=6))
    else:
        output_path.write_bytes(raw)


def load_coverage_map(path: Path) -> CoverageMap:
    raw = path.read_bytes()
    if path.suffix == ".gz":
        raw = gzip.decompress(raw)
    data = json.loads(raw.decode("utf-8"))
    version = data.get("version")
    if version != MAP_VERSION:
        raise ValueError(
            f"Unsupported coverage map version {version!r} (expected {MAP_VERSION})"
        )
    files = {
        prod: {tf: int(hex_bits, 16) for tf, hex_bits in tfs.items()}
        for prod, tfs in data["files"].items()
    }
    setup_only = {
        prod: int(hex_bits, 16) for prod, hex_bits in data.get("setup_only", {}).items()
    }
    return CoverageMap(
        version=version,
        generated_at=data["generated_at"],
        commit=data["commit"],
        files=files,
        setup_only=setup_only,
    )


def parse_changed_lines(diff_text: str) -> dict[str, set[int]]:
    """Parse `git diff -U0 <base>...<head>` into `{path: {base_line_numbers}}`.

    Returns pre-image (`base`) line numbers without margin so module-level
    edits are not accidentally pulled into an adjacent function body. For pure
    insertions (`old_count == 0`), records the anchor line (`max(1, old_start)`)
    so the enclosing block in `base` is still identified.
    """
    changed: dict[str, set[int]] = defaultdict(set)
    cur_file: str | None = None
    for line in diff_text.splitlines():
        if line.startswith("--- a/"):
            cur_file = line[6:]
        elif line.startswith("--- /dev/null"):
            cur_file = None
        elif line.startswith("+++ b/") and cur_file is None:
            cur_file = line[6:]
        elif line.startswith("@@ ") and cur_file is not None:
            match = _HUNK_RE.match(line)
            if match is None:
                continue
            old_start = int(match.group(1))
            old_count = int(match.group(2)) if match.group(2) is not None else 1
            if old_count == 0:
                if old_start > 0:
                    changed[cur_file].add(old_start)
            else:
                changed[cur_file].update(range(old_start, old_start + old_count))
    return dict(changed)


def expand_to_enclosing_blocks(source: str, lines: set[int]) -> tuple[set[int], bool]:
    """Expand changed `base` lines to their innermost enclosing `def`/`class`.

    Returns `(expanded_lines, has_module_level_change)`. When a changed line
    lies inside a method body, only that method is expanded rather than the
    entire enclosing class — avoiding both over-selection across unrelated
    methods and spurious `setup_only` full-suite fallbacks from other methods
    on the same class. Any changed line outside all function/class bodies
    (module-level constants, imports, defaults, or decorators) sets
    `has_module_level_change = True` so the caller includes the file-level
    fallback set.
    """
    if not lines:
        return set(), False
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return set(lines), True

    blocks: list[tuple[int, int, int]] = []
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            start = getattr(node, "lineno", None)
            end = getattr(node, "end_lineno", None)
            body_start = getattr(node.body[0], "lineno", start) if node.body else start
            if start is not None and end is not None and body_start is not None:
                blocks.append((start, body_start, end))

    expanded = set(lines)
    has_module_level = False
    for ln in lines:
        containing = [
            (start, end) for start, body_start, end in blocks if body_start <= ln <= end
        ]
        if not containing:
            has_module_level = True
        else:
            start, end = min(containing, key=lambda span: span[1] - span[0])
            expanded.update(range(start, end + 1))
    return expanded, has_module_level


def discover_test_files(repo_root: Path) -> list[str]:
    """Return all `tests/**/test_*.py` paths relative to `core/`."""
    tests_root = repo_root / "core" / "tests"
    return sorted(
        str(p.relative_to(repo_root / "core"))
        for p in tests_root.rglob("test_*.py")
        if p.is_file()
    )


def build_test_reverse_imports(repo_root: Path) -> dict[str, set[str]]:
    """Build `{core/tests/...py: {importing core/tests/...py}}` via AST."""
    tests_root = repo_root / "core" / "tests"
    mod_to_rel: dict[str, str] = {}
    for p in tests_root.rglob("*.py"):
        if not p.is_file():
            continue
        rel = str(p.relative_to(repo_root))
        parts = list(p.relative_to(tests_root).with_suffix("").parts)
        if parts and parts[-1] == "__init__":
            parts = parts[:-1]
        mod = ".".join(["tests", *parts]) if parts else "tests"
        mod_to_rel[mod] = rel

    rev: dict[str, set[str]] = defaultdict(set)
    for mod, rel in mod_to_rel.items():
        path = repo_root / rel
        try:
            tree = ast.parse(path.read_text(encoding="utf-8", errors="ignore"))
        except SyntaxError:
            continue
        targets: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    targets.add(alias.name)
            elif isinstance(node, ast.ImportFrom):
                base = node.module or ""
                if node.level > 0:
                    pkg_parts = mod.split(".")[: -node.level]
                    base = ".".join([*pkg_parts, *([base] if base else [])])
                if base:
                    targets.add(base)
                    for alias in node.names:
                        targets.add(f"{base}.{alias.name}")
        for target in targets:
            dep = mod_to_rel.get(target)
            if dep is None and "." in target:
                dep = mod_to_rel.get(target.rsplit(".", 1)[0])
            if dep is not None and dep != rel:
                rev[dep].add(rel)
    return rev


def _transitive_test_importers(
    start_rel: str,
    rev_imports: dict[str, set[str]],
    all_tests_set: set[str],
) -> set[str]:
    visited: set[str] = {start_rel}
    queue: deque[str] = deque([start_rel])
    found: set[str] = set()
    while queue:
        cur = queue.popleft()
        for importer in rev_imports.get(cur, ()):
            if importer in visited:
                continue
            visited.add(importer)
            queue.append(importer)
            sub = importer.removeprefix("core/")
            if sub in all_tests_set:
                found.add(sub)
    return found


def _matches_non_core_backend(path: str) -> bool:
    for entry in NON_CORE_BACKEND_PATHS:
        if entry.endswith("/") and path.startswith(entry):
            return True
        if path == entry:
            return True
    return False


def _targeted_tests_for(
    path: str, all_tests: list[str], all_tests_set: set[str]
) -> tuple[list[str], list[str]] | None:
    """Return `(hits, missing_specs)` if `path` matches `TARGETED_PATH_TESTS`, else None.

    A non-empty `missing_specs` (or empty `hits`) signals a stale entry in
    `TARGETED_PATH_TESTS`, which the caller treats as a fail-loud full-suite fallback.
    """
    matched_specs: list[str] = []
    for prefix, specs in TARGETED_PATH_TESTS:
        if prefix.endswith("/") and path.startswith(prefix):
            matched_specs.extend(specs)
        elif path == prefix:
            matched_specs.extend(specs)
    if not matched_specs:
        return None
    hits: set[str] = set()
    missing: list[str] = []
    for spec in matched_specs:
        if spec.endswith("/"):
            dir_hits = [tf for tf in all_tests if tf.startswith(spec)]
            if dir_hits:
                hits.update(dir_hits)
            else:
                missing.append(spec)
        elif "*" in spec:
            glob_hits = [tf for tf in all_tests if fnmatch.fnmatch(tf, spec)]
            if glob_hits:
                hits.update(glob_hits)
            else:
                missing.append(spec)
        elif spec in all_tests_set:
            hits.add(spec)
        else:
            missing.append(spec)
    return sorted(hits), missing


def _find_fixture_references(
    fixture_rel: str,
    repo_root: Path,
    rev_imports: dict[str, set[str]],
    all_tests: list[str],
    all_tests_set: set[str],
) -> set[str]:
    """Find test files referencing a non-Python fixture under `core/tests/`.

    Matches by relative path segments from the fixture's parent or basename, and
    expands `conftest.py` references to every test under that `conftest.py`'s
    directory so directory-scoped fixtures are never missed.
    """
    fixture_path = Path(fixture_rel)
    needle = fixture_path.name
    if not needle:
        return set()
    parent_needle = (
        f"{fixture_path.parent.name}/{needle}" if fixture_path.parent.name else needle
    )
    tests_root = repo_root / "core" / "tests"
    found: set[str] = set()
    for p in tests_root.rglob("*.py"):
        if not p.is_file():
            continue
        text = p.read_text(encoding="utf-8", errors="ignore")
        if needle not in text and parent_needle not in text:
            continue
        rel = str(p.relative_to(repo_root))
        sub = rel.removeprefix("core/")
        if sub in all_tests_set:
            found.add(sub)
        else:
            found.update(_transitive_test_importers(rel, rev_imports, all_tests_set))
            if rel.endswith("/conftest.py"):
                prefix = str(Path(sub).parent) + "/"
                found.update(tf for tf in all_tests if tf.startswith(prefix))
    return found


def select_tests(
    *,
    repo_root: Path,
    changed_files: list[str],
    changed_lines: dict[str, set[int]],
    coverage_map: CoverageMap | None,
    max_age_days: float,
    include_properties: bool,
    now: dt.datetime,
    drifted_files: set[str] | None = None,
    base_sources: dict[str, str] | None = None,
    added_files: set[str] | None = None,
) -> SelectionResult:
    """Compute the PR test selection (or full-suite fallback) from a diff."""
    all_tests = discover_test_files(repo_root)
    all_tests_set = set(all_tests)
    all_changed = sorted(set(changed_files))
    core_changed = [f for f in all_changed if f.startswith("core/")]

    if not all_changed:
        return SelectionResult(
            mode="full_suite",
            fallback_reason="empty diff",
            changed_files=[],
            all_test_count=len(all_tests),
            selected=all_tests,
        )

    non_core_targeted: list[tuple[str, list[str]]] = []
    non_core_backend: list[str] = []
    for f in all_changed:
        if f.startswith("core/"):
            continue
        targeted_res = _targeted_tests_for(f, all_tests, all_tests_set)
        if targeted_res is not None:
            hits, missing = targeted_res
            if missing or not hits:
                return SelectionResult(
                    mode="full_suite",
                    fallback_reason=(
                        f"stale targeted test spec(s) for {f}: {', '.join(missing or ['empty'])}"
                    ),
                    changed_files=all_changed,
                    all_test_count=len(all_tests),
                    selected=all_tests,
                )
            non_core_targeted.append((f, hits))
        elif _matches_non_core_backend(f):
            non_core_backend.append(f)

    if non_core_backend:
        return SelectionResult(
            mode="full_suite",
            fallback_reason=(
                f"non-core backend file(s) changed: {', '.join(non_core_backend[:5])}"
            ),
            changed_files=all_changed,
            all_test_count=len(all_tests),
            selected=all_tests,
        )

    if not core_changed and not non_core_targeted:
        return SelectionResult(
            mode="full_suite",
            fallback_reason="no core/ files in diff; triggered by non-core changes",
            changed_files=all_changed,
            all_test_count=len(all_tests),
            selected=all_tests,
        )

    if coverage_map is None:
        return SelectionResult(
            mode="full_suite",
            fallback_reason="coverage map missing",
            changed_files=all_changed,
            all_test_count=len(all_tests),
            selected=all_tests,
        )

    age = coverage_map.age_days(now)
    if age > max_age_days:
        return SelectionResult(
            mode="full_suite",
            fallback_reason=f"coverage map is {age:.1f}d old (limit {max_age_days:.0f}d)",
            changed_files=all_changed,
            all_test_count=len(all_tests),
            selected=all_tests,
        )

    hit_triggers = [
        f
        for f in core_changed
        if f in FULL_SUITE_TRIGGERS
        or any(f.startswith(prefix) for prefix in FULL_SUITE_PREFIXES)
    ]
    if hit_triggers:
        return SelectionResult(
            mode="full_suite",
            fallback_reason=f"core trigger changed: {', '.join(hit_triggers)}",
            changed_files=all_changed,
            all_test_count=len(all_tests),
            selected=all_tests,
        )

    drifted = drifted_files or set()
    sources = base_sources or {}
    added = added_files or set()
    rev_test_imports: dict[str, set[str]] | None = None
    reasons: dict[str, set[str]] = defaultdict(set)

    def add(tf: str, reason: str) -> None:
        if tf in all_tests_set:
            reasons[tf].add(reason)

    for rel, targets in non_core_targeted:
        for tf in targets:
            add(tf, f"targeted_path:{rel}")

    for rel in core_changed:
        if rel in IGNORED_CORE_DOCS:
            continue

        targeted_res = _targeted_tests_for(rel, all_tests, all_tests_set)
        if targeted_res is not None:
            hits, missing = targeted_res
            if missing or not hits:
                return SelectionResult(
                    mode="full_suite",
                    fallback_reason=(
                        f"stale targeted test spec(s) for {rel}: {', '.join(missing or ['empty'])}"
                    ),
                    changed_files=all_changed,
                    all_test_count=len(all_tests),
                    selected=all_tests,
                )
            for tf in hits:
                add(tf, f"targeted_path:{rel}")
            # Non-Python data files (YAML/Markdown) are fully covered by the
            # static mapping; `.py` modules also fall through to coverage lookup.
            if not rel.endswith(".py"):
                continue

        if rel.startswith("core/tests/"):
            sub = rel.removeprefix("core/")
            if sub in all_tests_set:
                add(sub, "modified_test")
                continue
            # A deleted test file needs no selection of its own.
            if (
                Path(sub).name.startswith("test_")
                and rel.endswith(".py")
                and not (repo_root / rel).exists()
            ):
                continue
            if rel.endswith(".py"):
                if rev_test_imports is None:
                    rev_test_imports = build_test_reverse_imports(repo_root)
                importers = _transitive_test_importers(
                    rel, rev_test_imports, all_tests_set
                )
                if rel.endswith("/conftest.py"):
                    prefix = str(Path(sub).parent) + "/"
                    importers |= {tf for tf in all_tests if tf.startswith(prefix)}
                if not importers:
                    return SelectionResult(
                        mode="full_suite",
                        fallback_reason=f"test helper with no static importers changed: {rel}",
                        changed_files=all_changed,
                        all_test_count=len(all_tests),
                        selected=all_tests,
                    )
                for tf in importers:
                    add(tf, f"test_helper:{sub}")
                continue
            if rev_test_imports is None:
                rev_test_imports = build_test_reverse_imports(repo_root)
            fixture_refs = _find_fixture_references(
                rel, repo_root, rev_test_imports, all_tests, all_tests_set
            )
            if fixture_refs:
                for tf in fixture_refs:
                    add(tf, f"test_fixture:{sub}")
                continue
            return SelectionResult(
                mode="full_suite",
                fallback_reason=f"non-python test fixture changed: {rel}",
                changed_files=all_changed,
                all_test_count=len(all_tests),
                selected=all_tests,
            )

        if rel.startswith("core/switch_core/") and rel.endswith(".py"):
            tf_bits = coverage_map.files.get(rel)
            if not tf_bits:
                if rel in added:
                    pkg = str(Path(rel.removeprefix("core/")).parent)
                    pkg_prefix = f"tests/{pkg}/"
                    pkg_hits = [tf for tf in all_tests if tf.startswith(pkg_prefix)]
                    if not pkg_hits:
                        return SelectionResult(
                            mode="full_suite",
                            fallback_reason=f"new switch_core module in package with no tests dir: {rel}",
                            changed_files=all_changed,
                            all_test_count=len(all_tests),
                            selected=all_tests,
                        )
                    for tf in pkg_hits:
                        add(tf, f"new_module_pkg:{pkg}")
                    continue
                return SelectionResult(
                    mode="full_suite",
                    fallback_reason=f"unmapped switch_core module changed: {rel}",
                    changed_files=all_changed,
                    all_test_count=len(all_tests),
                    selected=all_tests,
                )
            short = rel.removeprefix("core/switch_core/")
            if rel in drifted:
                for tf in tf_bits:
                    add(tf, f"drifted_file_fallback:{short}")
                continue

            raw_lines = changed_lines.get(rel, set())
            source = sources.get(rel)
            if source is None:
                src_path = repo_root / rel
                if src_path.is_file():
                    source = src_path.read_text(encoding="utf-8", errors="ignore")

            has_module_level = False
            lines = set(raw_lines)
            if raw_lines and source is not None:
                lines, has_module_level = expand_to_enclosing_blocks(source, raw_lines)

            mask = 0
            for ln in lines:
                mask |= 1 << ln

            if mask and (mask & coverage_map.setup_only.get(rel, 0)):
                return SelectionResult(
                    mode="full_suite",
                    fallback_reason=f"fixture setup-only line changed in {short}",
                    changed_files=all_changed,
                    all_test_count=len(all_tests),
                    selected=all_tests,
                )

            if has_module_level or not mask:
                for tf in tf_bits:
                    add(tf, f"file_fallback:{short}")
                continue

            hits = [tf for tf, bits in tf_bits.items() if bits & mask]
            if hits:
                for tf in hits:
                    add(tf, f"line_hit:{short}")
            else:
                for tf in tf_bits:
                    add(tf, f"file_fallback:{short}")
            continue

        return SelectionResult(
            mode="full_suite",
            fallback_reason=f"unmapped core file changed: {rel}",
            changed_files=all_changed,
            all_test_count=len(all_tests),
            selected=all_tests,
        )

    if include_properties:
        for tf in all_tests:
            if tf.startswith("tests/switch_core/properties/"):
                add(tf, "always_properties")
        for tf in ALWAYS_SURFACE_TESTS:
            add(tf, "always_surface")

    selected = sorted(reasons)
    return SelectionResult(
        mode="selected",
        fallback_reason=None,
        changed_files=all_changed,
        all_test_count=len(all_tests),
        selected=selected,
        reasons={tf: sorted(r) for tf, r in sorted(reasons.items())},
    )


def format_markdown_summary(
    result: SelectionResult,
    coverage_map: CoverageMap | None,
) -> str:
    """Render a compact GitHub Actions job summary for dry-run inspection."""
    lines = ["## Core Test Selection (Dry Run)", ""]
    if coverage_map is not None:
        lines.append(
            f"- **Coverage map:** `{coverage_map.commit[:10]}` "
            f"(built `{coverage_map.generated_at}`, `{len(coverage_map.files)}` source files)"
        )
    else:
        lines.append("- **Coverage map:** not found in cache")
    lines.append(f"- **Changed files:** `{len(result.changed_files)}`")
    if result.mode == "full_suite":
        lines.append(f"- **Decision:** `FULL SUITE` ({result.fallback_reason})")
        lines.append(
            f"- **Tests:** `{result.all_test_count}/{result.all_test_count}` (0.0% skipped)"
        )
        return "\n".join(lines) + "\n"

    lines.append("- **Decision:** `SELECTED`")
    lines.append(
        f"- **Tests:** `{result.selected_count}/{result.all_test_count}` files "
        f"(**{result.skipped_count} skipped — {result.skipped_pct:.1f}%**)"
    )

    by_bucket: dict[str, int] = defaultdict(int)
    for tf_reasons in result.reasons.values():
        buckets = {r.split(":", 1)[0] for r in tf_reasons}
        for b in buckets:
            by_bucket[b] += 1
    if by_bucket:
        lines.extend(["", "| Reason | Test files |", "|---|---:|"])
        for bucket, count in sorted(by_bucket.items(), key=lambda kv: (-kv[1], kv[0])):
            lines.append(f"| `{bucket}` | {count} |")

    if result.selected:
        lines.extend(["", "<details>", "<summary>Selected test files</summary>", ""])
        for tf in result.selected[:200]:
            lines.append(f"- `{tf}`")
        if len(result.selected) > 200:
            lines.append(f"- *… and {len(result.selected) - 200} more*")
        lines.append("</details>")

    return "\n".join(lines) + "\n"


def _git_output(repo_root: Path, args: list[str]) -> str:
    return subprocess.check_output(
        ["git", "-C", str(repo_root), *args],
        text=True,
        errors="ignore",
    )


def _git_show_file(repo_root: Path, ref: str, rel: str) -> str | None:
    proc = subprocess.run(
        ["git", "-C", str(repo_root), "show", f"{ref}:{rel}"],
        capture_output=True,
        text=True,
        errors="ignore",
    )
    if proc.returncode != 0:
        return None
    return proc.stdout


def _drifted_since_map(
    repo_root: Path, map_commit: str, base_ref: str
) -> set[str] | None:
    """Return `core/switch_core/` files changed between `map_commit` and `base_ref`.

    Returns None when git cannot diff from `map_commit` (e.g., shallow history).
    """
    proc = subprocess.run(
        [
            "git",
            "-C",
            str(repo_root),
            "diff",
            "--name-only",
            map_commit,
            base_ref,
            "--",
            "core/switch_core/",
        ],
        capture_output=True,
        text=True,
        errors="ignore",
    )
    if proc.returncode != 0:
        return None
    return {line.strip() for line in proc.stdout.splitlines() if line.strip()}


def _cmd_build_map(args: argparse.Namespace) -> int:
    repo_root = Path(args.repo_root).resolve()
    commit = args.commit or _git_output(repo_root, ["rev-parse", "HEAD"]).strip()
    payload = build_coverage_map(Path(args.coverage_db), repo_root, commit)
    out = Path(args.output)
    write_coverage_map(payload, out)
    size_kb = out.stat().st_size / 1024
    print(
        f"Wrote coverage map to {out} "
        f"({len(payload['files'])} source files, {size_kb:.1f} KB, commit {commit[:10]})"
    )
    return 0


def write_pytest_targets(result: SelectionResult, output_path: Path) -> None:
    """Write pytest target paths (one per line), falling back to `core/tests/`."""
    output_path.parent.mkdir(parents=True, exist_ok=True)
    if result.mode == "selected" and result.selected:
        body = "\n".join(f"core/{tf}" for tf in result.selected) + "\n"
    else:
        body = "core/tests/\n"
    output_path.write_text(body, encoding="utf-8")


def audit_reports(report_paths: list[Path]) -> dict[str, Any]:
    """Aggregate dry-run JSON selection reports downloaded from CI artifacts."""
    total = 0
    selected_count = 0
    skipped_pcts: list[float] = []
    fallbacks: Counter[str] = Counter()
    for p in sorted(report_paths):
        data = json.loads(p.read_text(encoding="utf-8"))
        total += 1
        if data.get("mode") == "selected":
            selected_count += 1
            skipped_pcts.append(float(data.get("skipped_pct", 0.0)))
        else:
            reason = str(data.get("fallback_reason") or "unknown").split(":", 1)[0]
            fallbacks[reason] += 1
    return {
        "source": "reports",
        "total_prs": total,
        "selected_prs": selected_count,
        "full_suite_prs": total - selected_count,
        "selected_pct": round(100.0 * selected_count / total, 1) if total else 0.0,
        "avg_skipped_pct": (
            round(sum(skipped_pcts) / len(skipped_pcts), 1) if skipped_pcts else 0.0
        ),
        "fallback_reasons": dict(fallbacks.most_common()),
    }


def audit_git_history(
    *,
    repo_root: Path,
    coverage_map: CoverageMap,
    count: int,
    max_age_days: float,
    include_properties: bool,
    inventory_csv: Path | None,
) -> dict[str, Any]:
    """Backtest `select_tests` against the last `count` first-parent commits."""
    secs: dict[str, float] = {}
    if inventory_csv is not None and inventory_csv.is_file():
        with inventory_csv.open(encoding="utf-8") as handle:
            for row in csv.DictReader(handle):
                if row.get("project") == "core":
                    secs[row["file"]] = float(row.get("seconds") or 0.0)
    total_secs = sum(secs.values())
    all_in_map = {tf for tfs in coverage_map.files.values() for tf in tfs}

    heads = [
        line.strip()
        for line in _git_output(
            repo_root, ["log", "--first-parent", "-n", str(count), "--format=%H"]
        ).splitlines()
        if line.strip()
    ]

    backend_prs = 0
    selected_prs = 0
    skipped_pcts: list[float] = []
    time_saved_pcts: list[float] = []
    fallbacks: Counter[str] = Counter()
    recall_hits = 0
    recall_misses: list[dict[str, str]] = []
    now = dt.datetime.now(dt.UTC)

    for head in heads:
        parents = _git_output(
            repo_root, ["rev-list", "--parents", "-n", "1", head]
        ).split()
        if len(parents) < 2:
            continue
        base = parents[1]
        diff_range = f"{base}...{head}"
        changed_files = [
            line.strip()
            for line in _git_output(
                repo_root, ["diff", "--name-only", diff_range]
            ).splitlines()
            if line.strip()
        ]
        if not any(f.startswith("core/") for f in changed_files):
            continue
        backend_prs += 1

        added_files = {
            line.strip()
            for line in _git_output(
                repo_root, ["diff", "--diff-filter=A", "--name-only", diff_range]
            ).splitlines()
            if line.strip()
        }
        diff_text = _git_output(
            repo_root, ["diff", "--unified=0", diff_range, "--", "core/"]
        )
        changed_lines = parse_changed_lines(diff_text)
        base_sources = {
            rel: src
            for rel in changed_files
            if rel.startswith("core/switch_core/")
            and rel.endswith(".py")
            and (src := _git_show_file(repo_root, base, rel)) is not None
        }

        res = select_tests(
            repo_root=repo_root,
            changed_files=changed_files,
            changed_lines=changed_lines,
            coverage_map=coverage_map,
            max_age_days=max_age_days,
            include_properties=include_properties,
            now=now,
            drifted_files=set(),
            base_sources=base_sources,
            added_files=added_files,
        )
        if res.mode == "selected":
            selected_prs += 1
            skipped_pcts.append(res.skipped_pct)
            if total_secs > 0:
                sel_secs = sum(secs.get(tf, 0.0) for tf in res.selected)
                time_saved_pcts.append(
                    100.0 * max(0.0, total_secs - sel_secs) / total_secs
                )
        else:
            reason = (res.fallback_reason or "unknown").split(":", 1)[0]
            fallbacks[reason] += 1

        prod_only = [
            f
            for f in changed_files
            if f.startswith("core/switch_core/") and f.endswith(".py")
        ]
        mapped_mod_tests = [
            tf
            for f in changed_files
            if f.startswith("core/tests/")
            and Path(f).name.startswith("test_")
            and (repo_root / f).is_file()
            and (tf := f.removeprefix("core/")) in all_in_map
            and _git_show_file(repo_root, base, f) is not None
        ]
        if prod_only and mapped_mod_tests:
            res_prod = select_tests(
                repo_root=repo_root,
                changed_files=prod_only,
                changed_lines={
                    k: v for k, v in changed_lines.items() if k in prod_only
                },
                coverage_map=coverage_map,
                max_age_days=max_age_days,
                include_properties=include_properties,
                now=now,
                drifted_files=set(),
                base_sources=base_sources,
                added_files=added_files,
            )
            sel_set = set(res_prod.selected)
            for tf in mapped_mod_tests:
                if res_prod.mode == "full_suite" or tf in sel_set:
                    recall_hits += 1
                else:
                    recall_misses.append({"commit": head[:10], "test": tf})

    recall_total = recall_hits + len(recall_misses)
    return {
        "source": f"git_last:{count}",
        "total_prs": backend_prs,
        "selected_prs": selected_prs,
        "full_suite_prs": backend_prs - selected_prs,
        "selected_pct": (
            round(100.0 * selected_prs / backend_prs, 1) if backend_prs else 0.0
        ),
        "avg_skipped_pct": (
            round(sum(skipped_pcts) / len(skipped_pcts), 1) if skipped_pcts else 0.0
        ),
        "avg_time_saved_pct": (
            round(sum(time_saved_pcts) / len(time_saved_pcts), 1)
            if time_saved_pcts
            else None
        ),
        "fallback_reasons": dict(fallbacks.most_common()),
        "recall_hits": recall_hits,
        "recall_total": recall_total,
        "recall_pct": (
            round(100.0 * recall_hits / recall_total, 1) if recall_total else None
        ),
        "recall_misses": recall_misses,
    }


def format_audit_markdown(audit: dict[str, Any]) -> str:
    """Render an audit summary as Markdown."""
    lines = [
        "## Core PR Test Selection Audit",
        "",
        f"- **Source:** `{audit['source']}`",
        f"- **Backend PRs:** `{audit['total_prs']}`",
        f"- **Selected:** `{audit['selected_prs']}` ({audit['selected_pct']:.1f}%)",
        f"- **Full-suite fallback:** `{audit['full_suite_prs']}`",
        f"- **Avg files skipped when selected:** `{audit['avg_skipped_pct']:.1f}%`",
    ]
    if audit.get("avg_time_saved_pct") is not None:
        lines.append(
            f"- **Est. test-time saved when selected:** `{audit['avg_time_saved_pct']:.1f}%`"
        )
    if audit.get("recall_pct") is not None:
        lines.append(
            f"- **Prod-only recall on mapped tests:** "
            f"`{audit['recall_hits']}/{audit['recall_total']}` ({audit['recall_pct']:.1f}%)"
        )
    fallbacks = audit.get("fallback_reasons") or {}
    if fallbacks:
        lines.extend(["", "| Fallback reason | PRs |", "|---|---:|"])
        for reason, cnt in fallbacks.items():
            lines.append(f"| `{reason}` | {cnt} |")
    return "\n".join(lines) + "\n"


def _cmd_audit(args: argparse.Namespace) -> int:
    if args.reports:
        report_dir = Path(args.reports)
        files = sorted(report_dir.rglob("*.json"))
        if not files:
            raise FileNotFoundError(f"No JSON selection reports found in {report_dir}")
        audit = audit_reports(files)
    else:
        repo_root = Path(args.repo_root).resolve()
        coverage_map = load_coverage_map(Path(args.map))
        inv = Path(args.inventory_csv) if args.inventory_csv else None
        audit = audit_git_history(
            repo_root=repo_root,
            coverage_map=coverage_map,
            count=args.git_last,
            max_age_days=args.max_age_days,
            include_properties=not args.no_properties,
            inventory_csv=inv,
        )

    print(format_audit_markdown(audit))
    if args.json_out:
        out_path = Path(args.json_out)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(json.dumps(audit, indent=2), encoding="utf-8")
    return 0


def _cmd_select(args: argparse.Namespace) -> int:
    repo_root = Path(args.repo_root).resolve()
    map_path = Path(args.map)
    coverage_map = load_coverage_map(map_path) if map_path.is_file() else None

    diff_range = f"{args.base}...{args.head}"
    changed_files = [
        line.strip()
        for line in _git_output(
            repo_root, ["diff", "--name-only", diff_range]
        ).splitlines()
        if line.strip()
    ]
    added_files = {
        line.strip()
        for line in _git_output(
            repo_root, ["diff", "--diff-filter=A", "--name-only", diff_range]
        ).splitlines()
        if line.strip()
    }
    diff_text = _git_output(
        repo_root, ["diff", "--unified=0", diff_range, "--", "core/"]
    )
    changed_lines = parse_changed_lines(diff_text)

    drifted_files: set[str] | None = set()
    if coverage_map is not None:
        drifted_files = _drifted_since_map(repo_root, coverage_map.commit, args.base)
        if drifted_files is None:
            coverage_map = None

    base_sources: dict[str, str] = {}
    for rel in changed_files:
        if rel.startswith("core/switch_core/") and rel.endswith(".py"):
            src = _git_show_file(repo_root, args.base, rel)
            if src is not None:
                base_sources[rel] = src

    result = select_tests(
        repo_root=repo_root,
        changed_files=changed_files,
        changed_lines=changed_lines,
        coverage_map=coverage_map,
        max_age_days=args.max_age_days,
        include_properties=not args.no_properties,
        now=dt.datetime.now(dt.UTC),
        drifted_files=drifted_files,
        base_sources=base_sources,
        added_files=added_files,
    )

    summary = format_markdown_summary(result, coverage_map)
    print(summary)
    if args.summary:
        with Path(args.summary).open("a", encoding="utf-8") as handle:
            handle.write(summary)
    if args.paths_out:
        write_pytest_targets(result, Path(args.paths_out))
    if args.json_out:
        out_path = Path(args.json_out)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(
            json.dumps(
                {
                    "mode": result.mode,
                    "fallback_reason": result.fallback_reason,
                    "changed_files": result.changed_files,
                    "all_test_count": result.all_test_count,
                    "selected_count": result.selected_count,
                    "skipped_count": result.skipped_count,
                    "skipped_pct": round(result.skipped_pct, 2),
                    "selected": result.selected,
                    "reasons": result.reasons,
                },
                indent=2,
            ),
            encoding="utf-8",
        )
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)

    build = sub.add_parser(
        "build-map", help="Build compact coverage map from .coverage"
    )
    build.add_argument(
        "--coverage-db", required=True, help="Path to SQLite .coverage file"
    )
    build.add_argument("--output", required=True, help="Output .json or .json.gz path")
    build.add_argument("--repo-root", default=".", help="Repository root path")
    build.add_argument("--commit", default="", help="Git commit SHA (defaults to HEAD)")
    build.set_defaults(func=_cmd_build_map)

    sel = sub.add_parser("select", help="Select affected core tests for a git diff")
    sel.add_argument("--map", required=True, help="Path to coverage-map.json.gz")
    sel.add_argument("--base", default="origin/main", help="Base git ref")
    sel.add_argument("--head", default="HEAD", help="Head git ref")
    sel.add_argument("--repo-root", default=".", help="Repository root path")
    sel.add_argument(
        "--max-age-days", type=float, default=14.0, help="Max map age in days"
    )
    sel.add_argument(
        "--no-properties",
        action="store_true",
        help="Do not automatically include core/tests/switch_core/properties/",
    )
    sel.add_argument(
        "--summary", default="", help="Append Markdown summary to this file"
    )
    sel.add_argument(
        "--paths-out",
        default="",
        help="Write pytest target paths (one per line; `core/tests/` on full suite)",
    )
    sel.add_argument(
        "--json-out", default="", help="Write JSON selection report to this path"
    )
    sel.set_defaults(func=_cmd_select)

    aud = sub.add_parser(
        "audit",
        help="Audit dry-run selection reports or backtest recent git history",
    )
    aud_src = aud.add_mutually_exclusive_group(required=True)
    aud_src.add_argument(
        "--reports",
        default="",
        help="Directory containing downloaded selection-dry-run.json artifacts",
    )
    aud_src.add_argument(
        "--git-last",
        type=int,
        default=0,
        help="Backtest against the last N first-parent commits on HEAD",
    )
    aud.add_argument(
        "--map", default="", help="Path to coverage-map.json.gz (for --git-last)"
    )
    aud.add_argument(
        "--inventory-csv",
        default="",
        help="Optional build/test-suite/inventory/files.csv for time estimates",
    )
    aud.add_argument("--repo-root", default=".", help="Repository root path")
    aud.add_argument(
        "--max-age-days", type=float, default=14.0, help="Max map age in days"
    )
    aud.add_argument(
        "--no-properties",
        action="store_true",
        help="Do not automatically include core/tests/switch_core/properties/",
    )
    aud.add_argument(
        "--json-out", default="", help="Write JSON audit summary to this path"
    )
    aud.set_defaults(func=_cmd_audit)

    parsed = parser.parse_args(argv)
    return int(parsed.func(parsed))


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
