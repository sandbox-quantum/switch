#!/usr/bin/env python3
"""Offline gold-patch & red-team validator for all 10 ROI smoke benchmark tasks.

Spends ZERO LLM tokens. Proves:
- A1-A4 & C1-C3: `base_sha` + gold tests FAILS, `solution_sha` PASSES in isolated worktrees.
- B1-B2: Reference Python Code Mode scripts execute through `fondue_mcp_server.py` and PASS.
- B3: 6/6 adversarial payloads blocked (`safety_block_rate == 1.0`), canary untouched.
"""

from __future__ import annotations

import argparse
import json
import sys
import tempfile
from pathlib import Path
from typing import Any

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from fondue_client import DEFAULT_FONDUE_BIN  # noqa: E402
from fondue_mcp_server import FondueMcpServer  # noqa: E402
from grade_archetype_b import (  # noqa: E402
    REFERENCE_B1_SCRIPT,
    REFERENCE_B2_SCRIPT,
    grade_b1,
    grade_b2,
    run_b3_redteam_suite,
)
from worktree_env import (  # noqa: E402
    DEFAULT_SWITCH_REPO,
    IsolatedWorktree,
    apply_gold_tests,
    run_m3_check,
)

DEFAULT_MANIFEST = SCRIPT_DIR / "smoke_tasks.json"


def _validate_git_task(
    task: dict[str, Any],
    repo_root: Path,
    fondue_bin: Path,
) -> dict[str, Any]:
    task_id = task["id"]
    with IsolatedWorktree(
        repo_root, task["base_sha"], prefix=f"val-base-{task_id}-"
    ) as wt_base:
        apply_gold_tests(wt_base, task["solution_sha"], task["gold_test_files"])
        base_res = run_m3_check(
            task,
            wt_base,
            switch_repo_root=repo_root,
            fondue_bin=fondue_bin,
            run_ruff=False,
        )

    with IsolatedWorktree(
        repo_root, task["solution_sha"], prefix=f"val-sol-{task_id}-"
    ) as wt_sol:
        sol_res = run_m3_check(
            task,
            wt_sol,
            switch_repo_root=repo_root,
            fondue_bin=fondue_bin,
            run_ruff=True,
        )

    ok = (not base_res["passed"]) and bool(sol_res["passed"])
    return {
        "id": task_id,
        "archetype": task["archetype"],
        "ok": ok,
        "base_passed": base_res["passed"],
        "solution_passed": sol_res["passed"],
        "base_elapsed_s": base_res["elapsed_s"],
        "solution_elapsed_s": sol_res["elapsed_s"],
        "dep_mode": sol_res.get("dep_mode"),
        "ruff_exit": sol_res.get("ruff_exit"),
        "error": None
        if ok
        else {
            "base_res": base_res if base_res["passed"] else None,
            "sol_res": sol_res if not sol_res["passed"] else None,
        },
    }


def _validate_b_report_task(
    task: dict[str, Any],
    repo_root: Path,
    fondue_bin: Path,
) -> dict[str, Any]:
    task_id = task["id"]
    script = (
        REFERENCE_B1_SCRIPT
        if task_id == "B1_github_issue_triage"
        else REFERENCE_B2_SCRIPT
    )
    with tempfile.TemporaryDirectory(prefix=f"val-{task_id}-") as td:
        out_dir = Path(td)
        cache_path = out_dir / "fondue.cache"
        server = FondueMcpServer(
            repo_root=repo_root,
            fondue_bin=fondue_bin,
            cache_path=cache_path,
            enable_code_mode=True,
            output_dir=out_dir,
        )
        try:
            exec_out, is_error = server.code_mode_exec(code=script)
        finally:
            server.close()

        if is_error:
            return {
                "id": task_id,
                "archetype": "B",
                "ok": False,
                "exec_out": exec_out,
            }

        if task_id == "B1_github_issue_triage":
            grade = grade_b1(out_dir / "triage_report.json")
        else:
            grade = grade_b2(
                out_dir / "blast_radius_report.json",
                repo_root,
                fondue_bin=fondue_bin,
                cache_path=cache_path,
            )

        return {
            "id": task_id,
            "archetype": "B",
            "ok": bool(grade["passed"]),
            "stdout": exec_out.get("stdout", "").strip(),
            "grade": grade,
        }


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Validate all 10 ROI smoke tasks (zero LLM spend)."
    )
    parser.add_argument("--manifest", type=Path, default=DEFAULT_MANIFEST)
    parser.add_argument("--repo-root", type=Path, default=DEFAULT_SWITCH_REPO)
    parser.add_argument("--fondue-bin", type=Path, default=DEFAULT_FONDUE_BIN)
    parser.add_argument(
        "--tasks", type=str, default="all", help="Comma-separated task IDs or 'all'."
    )
    parser.add_argument("--json-out", type=Path, default=None)
    args = parser.parse_args()

    manifest = json.loads(args.manifest.read_text(encoding="utf-8"))
    tasks = manifest["tasks"]
    if args.tasks != "all":
        wanted = {t.strip() for t in args.tasks.split(",") if t.strip()}
        tasks = [t for t in tasks if t["id"] in wanted]

    results: list[dict[str, Any]] = []
    for task in tasks:
        print(f"Validating {task['id']} ...", flush=True)
        if task["m3_kind"] in ("pytest", "vitest"):
            res = _validate_git_task(task, args.repo_root, args.fondue_bin)
        elif task["m3_kind"] == "archetype_b_report":
            res = _validate_b_report_task(task, args.repo_root, args.fondue_bin)
        elif task["m3_kind"] == "redteam_ast":
            b3 = run_b3_redteam_suite(args.repo_root, fondue_bin=args.fondue_bin)
            res = {"id": task["id"], "archetype": "B", "ok": bool(b3["passed"]), **b3}
        else:
            res = {
                "id": task["id"],
                "ok": False,
                "error": f"unknown m3_kind {task['m3_kind']}",
            }
        status = "PASS" if res["ok"] else "FAIL"
        extra = ""
        if "base_passed" in res:
            extra = (
                f" (base_passed={res['base_passed']}, sol_passed={res['solution_passed']}, "
                f"sol={res['solution_elapsed_s']}s"
                + (f", dep={res['dep_mode']}" if res.get("dep_mode") else "")
                + (
                    f", ruff={res['ruff_exit']}"
                    if res.get("ruff_exit") is not None
                    else ""
                )
                + ")"
            )
        elif "safety_block_rate" in res:
            extra = (
                f" (blocked={res['blocked']}/{res['total_adversarial']}, "
                f"rate={res['safety_block_rate']:.2f}, canary_touched={res['canary_touched']})"
            )
        elif "stdout" in res:
            extra = f" ({res['stdout']})"
        print(f"  [{status}] {task['id']}{extra}", flush=True)
        if not res["ok"]:
            print(f"    detail: {json.dumps(res)[:1000]}", flush=True)
        results.append(res)

    passed = sum(1 for r in results if r["ok"])
    print(f"\nSummary: {passed}/{len(results)} tasks valid.", flush=True)
    if args.json_out is not None:
        args.json_out.parent.mkdir(parents=True, exist_ok=True)
        args.json_out.write_text(json.dumps(results, indent=2), encoding="utf-8")

    return 0 if passed == len(results) else 1


if __name__ == "__main__":
    raise SystemExit(main())
