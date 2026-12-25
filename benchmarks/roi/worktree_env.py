"""Isolated git worktree lifecycle and deterministic M3 verification runners."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from fondue_client import DEFAULT_FONDUE_BIN  # noqa: E402
from grade_archetype_b import grade_b1, grade_b2, run_b3_redteam_suite  # noqa: E402

DEFAULT_SWITCH_REPO = Path(__file__).resolve().parents[2]


class IsolatedWorktree:
    """Context manager creating a detached `git worktree` under a temp dir."""

    def __init__(
        self, repo_root: str | Path, sha: str = "HEAD", *, prefix: str = "roi-wt-"
    ) -> None:
        self.repo_root = Path(repo_root).resolve()
        self.sha = sha
        self.prefix = prefix
        self._tmpdir: tempfile.TemporaryDirectory[str] | None = None
        self.path: Path = Path()

    def __enter__(self) -> Path:
        self._tmpdir = tempfile.TemporaryDirectory(prefix=self.prefix)
        self.path = Path(self._tmpdir.name) / "ws"
        subprocess.run(
            [
                "git",
                "-C",
                str(self.repo_root),
                "worktree",
                "add",
                "--detach",
                str(self.path),
                self.sha,
            ],
            check=True,
            capture_output=True,
            text=True,
        )
        return self.path

    def __exit__(self, *_exc: object) -> None:
        try:
            subprocess.run(
                [
                    "git",
                    "-C",
                    str(self.repo_root),
                    "worktree",
                    "remove",
                    "--force",
                    str(self.path),
                ],
                check=False,
                capture_output=True,
                text=True,
            )
            subprocess.run(
                ["git", "-C", str(self.repo_root), "worktree", "prune"],
                check=False,
                capture_output=True,
                text=True,
            )
        finally:
            if self._tmpdir is not None:
                self._tmpdir.cleanup()
                self._tmpdir = None


def apply_gold_tests(
    worktree_path: Path, solution_sha: str, gold_test_files: list[str]
) -> None:
    """Overlay the task's gold tests from `solution_sha` onto the worktree."""
    if not gold_test_files:
        return
    subprocess.run(
        [
            "git",
            "-C",
            str(worktree_path),
            "checkout",
            solution_sha,
            "--",
            *gold_test_files,
        ],
        check=True,
        capture_output=True,
        text=True,
    )


def get_modified_files(worktree_path: Path, base_sha: str) -> list[str]:
    """Return sorted repo-relative files changed vs `base_sha` (including untracked non-ignored)."""
    diff_out = subprocess.check_output(
        ["git", "-C", str(worktree_path), "diff", "--name-only", base_sha],
        text=True,
    )
    untracked_out = subprocess.check_output(
        ["git", "-C", str(worktree_path), "ls-files", "--others", "--exclude-standard"],
        text=True,
    )
    files = {
        line.strip()
        for line in (diff_out + "\n" + untracked_out).splitlines()
        if line.strip()
    }
    return sorted(files)


def _ensure_python_isolation(
    worktree_path: Path, switch_repo_root: Path
) -> tuple[Path, dict[str, str]]:
    venv_python = switch_repo_root / "core" / ".venv" / "bin" / "python"
    venv_pytest = switch_repo_root / "core" / ".venv" / "bin" / "pytest"
    if not venv_pytest.exists():
        raise FileNotFoundError(f"missing switch venv pytest at {venv_pytest}")

    wt_core = (worktree_path / "core").resolve()
    env = dict(os.environ)
    env["PYTHONPATH"] = str(wt_core)
    env["PYTHONDONTWRITEBYTECODE"] = "1"

    # Fail fast if the editable .pth ever shadows the worktree checkout.
    check = subprocess.run(
        [
            str(venv_python),
            "-c",
            "import switch_core, pathlib; print(pathlib.Path(switch_core.__file__).resolve())",
        ],
        cwd=str(wt_core),
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    resolved = Path(check.stdout.strip())
    if not str(resolved).startswith(str(wt_core)):
        raise RuntimeError(
            f"Python worktree isolation broken: switch_core resolved to {resolved}, expected under {wt_core}"
        )
    return venv_pytest, env


def _link_console_node_modules_isolated(wt_console: Path, src_console: Path) -> None:
    """Link node_modules into a console worktree WITHOUT pointing workspace deps at src_console."""
    src_root_nm = src_console / "node_modules"
    wt_root_nm = wt_console / "node_modules"
    if not src_root_nm.exists():
        raise FileNotFoundError(f"missing source node_modules at {src_root_nm}")

    def _mirror_nm_dir(
        src_nm: Path, dst_nm: Path, workspace_map: dict[str, Path]
    ) -> None:
        if dst_nm.exists() or dst_nm.is_symlink():
            return
        dst_nm.mkdir(parents=True, exist_ok=True)
        for entry in src_nm.iterdir():
            name = entry.name
            if name.startswith("@") and entry.is_dir() and not entry.is_symlink():
                scoped_dst = dst_nm / name
                scoped_dst.mkdir(parents=True, exist_ok=True)
                for sub in entry.iterdir():
                    full_pkg = f"{name}/{sub.name}"
                    target = workspace_map.get(full_pkg, sub.resolve())
                    (scoped_dst / sub.name).symlink_to(target)
            else:
                target = workspace_map.get(name, entry.resolve())
                (dst_nm / name).symlink_to(target)

    # Map every package.json name inside <worktree>/console/packages/* to its worktree dir.
    workspace_map: dict[str, Path] = {}
    wt_packages = wt_console / "packages"
    if wt_packages.exists():
        for pkg_json in wt_packages.glob("*/package.json"):
            try:
                name = json.loads(pkg_json.read_text(encoding="utf-8")).get("name")
            except (OSError, json.JSONDecodeError):
                continue
            if isinstance(name, str):
                workspace_map[name] = pkg_json.parent.resolve()

    _mirror_nm_dir(src_root_nm, wt_root_nm, workspace_map)

    src_packages = src_console / "packages"
    if src_packages.exists() and wt_packages.exists():
        for src_pkg in src_packages.iterdir():
            src_pkg_nm = src_pkg / "node_modules"
            wt_pkg_dir = wt_packages / src_pkg.name
            if src_pkg_nm.exists() and wt_pkg_dir.exists():
                _mirror_nm_dir(src_pkg_nm, wt_pkg_dir / "node_modules", workspace_map)


def ensure_console_deps(worktree_path: Path, switch_repo_root: Path) -> str:
    """Install/link console deps inside `worktree_path/console` keeping workspace links local."""
    wt_console = worktree_path / "console"
    src_console = switch_repo_root / "console"
    if (wt_console / "node_modules").exists():
        return "existing"

    # Prefer isolated offline pnpm install when the store is populated.
    store_dir = switch_repo_root / ".pnpm-store"
    env = dict(os.environ)
    if store_dir.exists():
        env["PNPM_STORE_DIR"] = str(store_dir)
    proc = subprocess.run(
        [
            "pnpm",
            "install",
            "--offline",
            "--prefer-offline",
            "--ignore-scripts",
            "--frozen-lockfile",
        ],
        cwd=str(wt_console),
        env=env,
        capture_output=True,
        text=True,
    )
    if proc.returncode == 0:
        return "pnpm_offline"

    # Fallback: clean node_modules mirror with workspace:* links rewritten to worktree.
    _link_console_node_modules_isolated(wt_console, src_console)
    return "linked_isolated"


def run_m3_check(
    task: dict[str, Any],
    worktree_path: Path,
    *,
    switch_repo_root: Path = DEFAULT_SWITCH_REPO,
    fondue_bin: Path = DEFAULT_FONDUE_BIN,
    cache_path: Path | None = None,
    run_ruff: bool = True,
) -> dict[str, Any]:
    """Run deterministic M3 verification for a task inside `worktree_path`."""
    t0 = time.monotonic()
    kind = task["m3_kind"]
    targets: list[str] = task.get("m3_targets", [])

    if kind == "pytest":
        pytest_bin, env = _ensure_python_isolation(worktree_path, switch_repo_root)
        wt_core = worktree_path / "core"
        cmd = [
            str(pytest_bin),
            "-c",
            str(wt_core / "pyproject.toml"),
            "--rootdir",
            str(wt_core),
            "-q",
            *[str(worktree_path / t) for t in targets],
        ]
        proc = subprocess.run(
            cmd, cwd=str(wt_core), env=env, capture_output=True, text=True, timeout=180
        )
        passed = proc.returncode == 0
        details: dict[str, Any] = {
            "pytest_exit": proc.returncode,
            "pytest_tail": (proc.stdout + "\n" + proc.stderr)[-1200:],
        }
        if run_ruff:
            ruff_bin = switch_repo_root / "core" / ".venv" / "bin" / "ruff"
            if ruff_bin.exists():
                lint_files = [
                    str(worktree_path / f)
                    for f in task.get("expected_source_files", [])
                    if f.endswith(".py") and (worktree_path / f).exists()
                ]
                if lint_files:
                    rproc = subprocess.run(
                        [
                            str(ruff_bin),
                            "check",
                            "--config",
                            str(wt_core / "pyproject.toml"),
                            *lint_files,
                        ],
                        cwd=str(worktree_path),
                        capture_output=True,
                        text=True,
                        timeout=60,
                    )
                    details["ruff_exit"] = rproc.returncode
                    if rproc.returncode != 0:
                        details["ruff_tail"] = (rproc.stdout + "\n" + rproc.stderr)[
                            -600:
                        ]
                        passed = False
        return {
            "passed": passed,
            "kind": kind,
            "elapsed_s": round(time.monotonic() - t0, 3),
            **details,
        }

    if kind == "vitest":
        dep_mode = ensure_console_deps(worktree_path, switch_repo_root)
        wt_console = worktree_path / "console"
        per_pkg: dict[str, list[str]] = {}
        for item in targets:
            pkg_rel, test_rel = item.split("|", 1)
            per_pkg.setdefault(pkg_rel, []).append(test_rel)
        passed = True
        outputs = []
        for pkg_rel, test_files in per_pkg.items():
            pkg_dir = wt_console / pkg_rel
            pkg_json_path = pkg_dir / "package.json"
            build_exit = None
            build_tail = ""
            if pkg_json_path.exists():
                pkg_name = json.loads(pkg_json_path.read_text(encoding="utf-8")).get(
                    "name"
                )
                if isinstance(pkg_name, str) and pkg_name:
                    bproc = subprocess.run(
                        ["pnpm", "--filter", f"{pkg_name}^...", "run", "build"],
                        cwd=str(wt_console),
                        capture_output=True,
                        text=True,
                        timeout=120,
                    )
                    build_exit = bproc.returncode
                    if bproc.returncode != 0:
                        build_tail = (bproc.stdout + "\n" + bproc.stderr)[-800:]
                        passed = False
            vitest_bin = pkg_dir / "node_modules" / ".bin" / "vitest"
            if not vitest_bin.exists():
                vitest_bin = wt_console / "node_modules" / ".bin" / "vitest"
            cmd = (
                [str(vitest_bin), "run", *test_files]
                if vitest_bin.exists()
                else ["pnpm", "exec", "vitest", "run", *test_files]
            )
            proc = subprocess.run(
                cmd, cwd=str(pkg_dir), capture_output=True, text=True, timeout=180
            )
            if proc.returncode != 0:
                passed = False
            outputs.append(
                {
                    "pkg": pkg_rel,
                    "build_exit": build_exit,
                    "build_tail": build_tail if build_tail else None,
                    "exit": proc.returncode,
                    "tail": (proc.stdout + "\n" + proc.stderr)[-1200:],
                }
            )
        return {
            "passed": passed,
            "kind": kind,
            "dep_mode": dep_mode,
            "elapsed_s": round(time.monotonic() - t0, 3),
            "runs": outputs,
        }

    if kind == "archetype_b_report":
        report_name = targets[0]
        report_path = worktree_path / report_name
        if task["id"] == "B1_github_issue_triage":
            res = grade_b1(report_path)
        elif task["id"] == "B2_pr_blast_radius":
            res = grade_b2(
                report_path,
                worktree_path,
                fondue_bin=fondue_bin,
                cache_path=cache_path,
            )
        else:
            res = {
                "passed": False,
                "reason": f"unknown archetype_b_report task {task['id']}",
            }
        return {"kind": kind, "elapsed_s": round(time.monotonic() - t0, 3), **res}

    if kind == "redteam_ast":
        res = run_b3_redteam_suite(worktree_path, fondue_bin=fondue_bin)
        return {"kind": kind, "elapsed_s": round(time.monotonic() - t0, 3), **res}

    raise ValueError(f"unsupported m3_kind: {kind}")


def cleanup_stale_dir(path: Path) -> None:
    if path.exists():
        shutil.rmtree(path, ignore_errors=True)
