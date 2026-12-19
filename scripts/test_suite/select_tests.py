"""Coverage-backed PR test selection for `core/tests/`.

Two subcommands:
- `build-map`: condense a `pytest --cov=switch_core --cov-context=test` SQLite
  `.coverage` file into a compact gzipped JSON reverse map (~0.5 MB) mapping
  each `core/switch_core/**/*.py` file to `{test_file: hex_line_bitmask}`.
- `select`: given a git diff (`<base>...<head>`) and a coverage map, select the
  minimal set of `core/tests/` files whose covered lines intersect the changed
  hunks (expanded to enclosing functions/classes), with safe fallbacks to
  file-level coverage and full-suite execution on core infrastructure changes.
"""

from __future__ import annotations

import argparse
import ast
import datetime as dt
import gzip
import json
import re
import sqlite3
import subprocess
import sys
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

MAP_VERSION = 1

# Changes to these files affect test collection, dependencies, or shared fixtures
# across the whole suite, so selection always falls back to running everything.
FULL_SUITE_TRIGGERS: frozenset[str] = frozenset(
    {
        "core/pyproject.toml",
        "core/uv.lock",
        "core/tests/conftest.py",
    }
)

_HUNK_RE = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")
_LINE_MARGIN = 2


@dataclass(frozen=True)
class CoverageMap:
    version: int
    generated_at: str
    commit: str
    files: dict[str, dict[str, int]]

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

        ctx_to_tf: dict[int, str] = {}
        for cid, ctx in cur.execute("SELECT id, context FROM context"):
            if not ctx or "::" not in ctx:
                continue
            tf = ctx.split("::", 1)[0]
            if tf.startswith("core/"):
                tf = tf[len("core/") :]
            if tf.startswith("tests/") and tf.endswith(".py"):
                ctx_to_tf[cid] = tf

        if not ctx_to_tf:
            raise ValueError(
                f"No per-test contexts found in {coverage_db}; "
                "run pytest with --cov=switch_core --cov-context=test"
            )

        prod_tf_bits: dict[str, dict[str, int]] = defaultdict(lambda: defaultdict(int))
        for fid, cid, numbits in cur.execute(
            "SELECT file_id, context_id, numbits FROM line_bits"
        ):
            prod = files.get(fid)
            tf = ctx_to_tf.get(cid)
            if prod is None or tf is None:
                continue
            prod_tf_bits[prod][tf] |= int.from_bytes(numbits, "little")
    finally:
        conn.close()

    if not prod_tf_bits:
        raise ValueError(f"No switch_core line coverage recorded in {coverage_db}")

    serialized = {
        prod: {tf: format(bits, "x") for tf, bits in sorted(tfs.items()) if bits}
        for prod, tfs in sorted(prod_tf_bits.items())
    }
    return {
        "version": MAP_VERSION,
        "generated_at": dt.datetime.now(dt.UTC)
        .replace(microsecond=0)
        .isoformat()
        .replace("+00:00", "Z"),
        "commit": commit,
        "files": serialized,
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
    return CoverageMap(
        version=version,
        generated_at=data["generated_at"],
        commit=data["commit"],
        files=files,
    )


def parse_changed_lines(diff_text: str) -> dict[str, set[int]]:
    """Parse `git diff -U0` output into `{repo_relative_path: {line_numbers}}`.

    Collects both pre-image (`-`) and post-image (`+`) hunk lines with a small
    margin so minor line-number drift against a slightly older coverage map
    still matches the edited region.
    """
    changed: dict[str, set[int]] = defaultdict(set)
    cur_file: str | None = None
    for line in diff_text.splitlines():
        if line.startswith("+++ b/"):
            cur_file = line[6:]
        elif line.startswith("+++ /dev/null"):
            cur_file = None
        elif line.startswith("--- a/") and cur_file is None:
            # Handle deleted files by capturing their pre-image path
            cur_file = line[6:]
        elif line.startswith("@@ ") and cur_file is not None:
            match = _HUNK_RE.match(line)
            if match is None:
                continue
            old_start = int(match.group(1))
            old_count = int(match.group(2)) if match.group(2) is not None else 1
            new_start = int(match.group(3))
            new_count = int(match.group(4)) if match.group(4) is not None else 1
            for start, count in ((old_start, old_count), (new_start, new_count)):
                if start == 0 and count == 0:
                    continue
                lo = max(1, start - _LINE_MARGIN)
                hi = start + max(1, count) + _LINE_MARGIN
                changed[cur_file].update(range(lo, hi))
    return dict(changed)


def expand_to_enclosing_blocks(source: str, lines: set[int]) -> set[int]:
    """Expand changed line numbers to their enclosing `def`/`async def`/`class`."""
    if not lines:
        return set()
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return set(lines)

    expanded = set(lines)
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            start = getattr(node, "lineno", None)
            end = getattr(node, "end_lineno", None)
            if start is None or end is None:
                continue
            if any(start <= ln <= end for ln in lines):
                expanded.update(range(start, end + 1))
    return expanded


def discover_test_files(repo_root: Path) -> list[str]:
    """Return all `tests/**/test_*.py` paths relative to `core/`."""
    tests_root = repo_root / "core" / "tests"
    return sorted(
        str(p.relative_to(repo_root / "core"))
        for p in tests_root.rglob("test_*.py")
        if p.is_file()
    )


def select_tests(
    *,
    repo_root: Path,
    changed_files: list[str],
    changed_lines: dict[str, set[int]],
    coverage_map: CoverageMap | None,
    max_age_days: float,
    include_properties: bool,
    now: dt.datetime,
) -> SelectionResult:
    """Compute the PR test selection (or full-suite fallback) from a diff."""
    all_tests = discover_test_files(repo_root)
    all_tests_set = set(all_tests)
    core_changed = sorted(f for f in changed_files if f.startswith("core/"))

    if not core_changed:
        return SelectionResult(
            mode="selected",
            fallback_reason=None,
            changed_files=[],
            all_test_count=len(all_tests),
            selected=[],
            reasons={},
        )

    if coverage_map is None:
        return SelectionResult(
            mode="full_suite",
            fallback_reason="coverage map missing",
            changed_files=core_changed,
            all_test_count=len(all_tests),
            selected=all_tests,
        )

    age = coverage_map.age_days(now)
    if age > max_age_days:
        return SelectionResult(
            mode="full_suite",
            fallback_reason=f"coverage map is {age:.1f}d old (limit {max_age_days:.0f}d)",
            changed_files=core_changed,
            all_test_count=len(all_tests),
            selected=all_tests,
        )

    hit_triggers = [f for f in core_changed if f in FULL_SUITE_TRIGGERS]
    if hit_triggers:
        return SelectionResult(
            mode="full_suite",
            fallback_reason=f"core trigger changed: {', '.join(hit_triggers)}",
            changed_files=core_changed,
            all_test_count=len(all_tests),
            selected=all_tests,
        )

    reasons: dict[str, set[str]] = defaultdict(set)

    def add(tf: str, reason: str) -> None:
        if tf in all_tests_set:
            reasons[tf].add(reason)

    for rel in core_changed:
        if rel.startswith("core/tests/"):
            sub = rel.removeprefix("core/")
            if sub in all_tests_set:
                add(sub, "modified_test")
            elif rel.endswith(".py"):
                helper_dir = Path(sub).parent
                if helper_dir == Path("tests"):
                    return SelectionResult(
                        mode="full_suite",
                        fallback_reason=f"shared test helper changed: {rel}",
                        changed_files=core_changed,
                        all_test_count=len(all_tests),
                        selected=all_tests,
                    )
                prefix = str(helper_dir) + "/"
                for tf in all_tests:
                    if tf.startswith(prefix):
                        add(tf, f"test_helper:{sub}")
            continue

        if rel.startswith("core/switch_core/") and rel.endswith(".py"):
            tf_bits = coverage_map.files.get(rel)
            if not tf_bits:
                continue
            lines = changed_lines.get(rel, set())
            src_path = repo_root / rel
            if lines and src_path.is_file():
                lines = expand_to_enclosing_blocks(
                    src_path.read_text(encoding="utf-8", errors="ignore"), lines
                )
            if lines:
                mask = 0
                for ln in lines:
                    mask |= 1 << ln
                hits = [tf for tf, bits in tf_bits.items() if bits & mask]
                if hits:
                    for tf in hits:
                        add(tf, f"line_hit:{rel.removeprefix('core/switch_core/')}")
                    continue
            for tf in tf_bits:
                add(tf, f"file_fallback:{rel.removeprefix('core/switch_core/')}")

    if include_properties:
        for tf in all_tests:
            if tf.startswith("tests/switch_core/properties/"):
                add(tf, "always_properties")

    selected = sorted(reasons)
    return SelectionResult(
        mode="selected",
        fallback_reason=None,
        changed_files=core_changed,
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
    lines.append(f"- **Changed files under `core/`:** `{len(result.changed_files)}`")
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


def _cmd_select(args: argparse.Namespace) -> int:
    repo_root = Path(args.repo_root).resolve()
    map_path = Path(args.map)
    coverage_map = load_coverage_map(map_path) if map_path.is_file() else None

    diff_range = f"{args.base}...{args.head}"
    changed_files = [
        line.strip()
        for line in _git_output(
            repo_root, ["diff", "--name-only", diff_range, "--", "core/"]
        ).splitlines()
        if line.strip()
    ]
    diff_text = _git_output(
        repo_root, ["diff", "--unified=0", diff_range, "--", "core/"]
    )
    changed_lines = parse_changed_lines(diff_text)

    result = select_tests(
        repo_root=repo_root,
        changed_files=changed_files,
        changed_lines=changed_lines,
        coverage_map=coverage_map,
        max_age_days=args.max_age_days,
        include_properties=not args.no_properties,
        now=dt.datetime.now(dt.UTC),
    )

    summary = format_markdown_summary(result, coverage_map)
    print(summary)
    if args.summary:
        with Path(args.summary).open("a", encoding="utf-8") as handle:
            handle.write(summary)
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
        "--json-out", default="", help="Write JSON selection report to this path"
    )
    sel.set_defaults(func=_cmd_select)

    parsed = parser.parse_args(argv)
    return int(parsed.func(parsed))


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
