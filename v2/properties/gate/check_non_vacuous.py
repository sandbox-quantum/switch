#!/usr/bin/env python3
"""Red->green non-vacuity check for Phase 2 property-tagged Rust tests.

Runs newly added or modified property-tagged Rust test files against `<base_sha>`
in an isolated temporary git worktree and requires `cargo test --workspace` to fail
before the Phase 2 implementation is applied.
"""

from __future__ import annotations

import argparse
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

V2_ROOT = Path(__file__).resolve().parents[2]
REPO_ROOT = V2_ROOT.parent


def _changed_property_test_files(base_sha: str) -> tuple[list[str], list[str]]:
    tracked = subprocess.run(
        ["git", "diff", "--name-only", "--diff-filter=AM", base_sha, "--", "v2/crates"],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        check=True,
    )
    untracked = subprocess.run(
        ["git", "ls-files", "--others", "--exclude-standard", "--", "v2/crates"],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        check=True,
    )
    candidates = sorted(
        {
            line.strip()
            for line in (tracked.stdout + "\n" + untracked.stdout).splitlines()
            if line.strip().endswith(".rs")
        }
    )
    selected: list[str] = []
    unisolatable: list[str] = []
    for rel in candidates:
        full = REPO_ROOT / rel
        if not full.is_file():
            continue
        if "// property:" not in full.read_text(encoding="utf-8"):
            continue
        if "/tests/" in rel:
            selected.append(rel)
        else:
            unisolatable.append(rel)
    return selected, unisolatable


def main() -> int:
    parser = argparse.ArgumentParser(description="Verify new property tests fail on base SHA")
    parser.add_argument("base_sha", help="Approved Phase 1 spec SHA")
    args = parser.parse_args()

    test_files, unisolatable = _changed_property_test_files(args.base_sha)
    if unisolatable:
        print(
            "ERROR: Found property-tagged Rust tests outside tests/ that cannot be isolated against base SHA:",
            file=sys.stderr,
        )
        for rel in unisolatable:
            print(f"  - {rel}", file=sys.stderr)
        print("Move property tests under v2/crates/<crate>/tests/.", file=sys.stderr)
        return 1

    if not test_files:
        print(f"OK: No new or modified property-tagged Rust tests since {args.base_sha}.")
        return 0

    tmp_dir = Path(tempfile.mkdtemp(prefix="switch-v2-nonvacuous-"))
    try:
        subprocess.run(
            ["git", "worktree", "add", "--detach", str(tmp_dir), args.base_sha],
            cwd=REPO_ROOT,
            check=True,
            capture_output=True,
            text=True,
        )
        for rel in test_files:
            dst = tmp_dir / rel
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(REPO_ROOT / rel, dst)

        run = subprocess.run(
            ["cargo", "test", "--workspace"],
            cwd=tmp_dir / "v2",
            capture_output=True,
            text=True,
            check=False,
        )
        if run.returncode == 0:
            print(
                f"ERROR: Non-vacuity check failed: tests {test_files} PASSED on base SHA {args.base_sha}!",
                file=sys.stderr,
            )
            print(run.stdout[-4000:], file=sys.stderr)
            return 1

        print(
            f"OK: Non-vacuity verified ({len(test_files)} test file(s) failed against {args.base_sha})."
        )
        return 0
    finally:
        subprocess.run(
            ["git", "worktree", "remove", "--force", str(tmp_dir)],
            cwd=REPO_ROOT,
            check=False,
            capture_output=True,
        )
        shutil.rmtree(tmp_dir, ignore_errors=True)


if __name__ == "__main__":
    raise SystemExit(main())
