#!/usr/bin/env python3
"""Manifest-driven Quint runner: TLC model checking, mutant checks, and ITF export.

    python3 properties/specs/run.py verify
    python3 properties/specs/run.py mutants
    python3 properties/specs/run.py all
    python3 properties/specs/run.py export-itf --out-dir <dir>
"""

from __future__ import annotations

import argparse
import json
import os
import queue
import subprocess
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any

SPECS = Path(__file__).resolve().parent
MANIFEST_PATH = SPECS / "manifest.json"
_BASE_SERVER_PORT = 19822


def load_manifest() -> dict[str, Any]:
    data = json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))
    if not isinstance(data.get("checks"), list) or not isinstance(data.get("mutants"), list):
        raise ValueError(f"{MANIFEST_PATH}: 'checks' and 'mutants' must be lists")
    return data


def typecheck_all() -> int:
    failures = 0
    for spec in sorted(SPECS.glob("*.qnt")):
        proc = subprocess.run(
            ["quint", "typecheck", str(spec)],
            capture_output=True,
            text=True,
            check=False,
        )
        if proc.returncode == 0:
            print(f"ok     typecheck {spec.name}", flush=True)
        else:
            failures += 1
            print(f"FAILED typecheck {spec.name}", file=sys.stderr, flush=True)
            print((proc.stdout + proc.stderr)[-4000:], file=sys.stderr, flush=True)
    return failures


def check_tlc(
    configs_file: Path,
    module: str,
    properties: list[str],
    *,
    is_temporal: bool,
    port: int,
) -> tuple[str, str]:
    """Run `quint verify --backend=tlc` in an isolated temp dir and parse report.json."""
    flag = "--temporal" if is_temporal else "--invariant"
    with tempfile.TemporaryDirectory() as work:
        report = Path(work) / "report.json"
        run = subprocess.run(
            [
                "quint",
                "verify",
                "--backend=tlc",
                f"--server-endpoint=127.0.0.1:{port}",
                f"--main={module}",
                "--init=init",
                "--step=step",
                f"{flag}={','.join(properties)}",
                f"--out={report}",
                str(configs_file),
            ],
            capture_output=True,
            text=True,
            cwd=work,
            check=False,
        )
        said = run.stdout + run.stderr
        try:
            result = json.loads(report.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as error:
            return "error", f"no report: {error}\n{said}"
    status = result.get("status")
    if result.get("stage") != "verifying":
        return (
            "error",
            f"stopped at {result.get('stage')}: {result.get('errors')}\n{said}",
        )
    if status == "ok" and run.returncode == 0:
        return "ok", said
    if status == "violation" and run.returncode != 0:
        return "violation", said
    return "error", f"status {status!r}, exit {run.returncode}\n{said}"


def _parse_shard(spec: str) -> tuple[int, int]:
    parts = spec.split("/")
    if len(parts) != 2 or not parts[0].isdigit() or not parts[1].isdigit():
        raise argparse.ArgumentTypeError(f"shard must be K/N (got {spec!r})")
    index, total = int(parts[0]), int(parts[1])
    if total < 1 or not (1 <= index <= total):
        raise argparse.ArgumentTypeError(f"shard index must satisfy 1 <= K <= N (got {spec!r})")
    return index, total


def _take_shard[T](items: list[T], shard: tuple[int, int] | None) -> list[T]:
    if shard is None:
        return items
    index, total = shard
    return items[index - 1 :: total]


def _default_jobs() -> int:
    return max(1, min(os.cpu_count() or 1, 4))


def _port_pool(jobs: int) -> queue.Queue[int]:
    ports: queue.Queue[int] = queue.Queue()
    for offset in range(jobs):
        ports.put(_BASE_SERVER_PORT + offset)
    return ports


def _run_task(
    ports: queue.Queue[int],
    configs_file: Path,
    module: str,
    properties: list[str],
    is_temporal: bool,
) -> tuple[str, str, float]:
    port = ports.get()
    started = time.monotonic()
    try:
        status, said = check_tlc(
            configs_file,
            module,
            properties,
            is_temporal=is_temporal,
            port=port,
        )
        return status, said, time.monotonic() - started
    finally:
        ports.put(port)


def verify(configs_file: Path, entries: list[dict[str, Any]], *, jobs: int) -> int:
    failures = typecheck_all()
    if failures:
        return failures

    tasks: list[tuple[str, list[str], bool]] = []
    for entry in entries:
        invs = list(entry.get("invariants", []))
        temps = list(entry.get("temporal", []))
        if invs:
            tasks.append((entry["module"], invs, False))
        if temps:
            tasks.append((entry["module"], temps, True))

    if not tasks:
        return 0

    ports = _port_pool(jobs)
    with ThreadPoolExecutor(max_workers=jobs) as pool:
        futures = {
            pool.submit(_run_task, ports, configs_file, module, props, is_temporal): (
                module,
                props,
                is_temporal,
            )
            for module, props, is_temporal in tasks
        }
        for future in as_completed(futures):
            module, props, is_temporal = futures[future]
            status, said, elapsed = future.result()
            kind = "temporal" if is_temporal else "invariant"
            if status == "ok":
                print(f"ok     {module} ({elapsed:.1f}s) [{kind}]: {', '.join(props)}", flush=True)
                continue
            failures += 1
            print(f"FAILED {module} ({elapsed:.1f}s) [{kind}]: {status}", file=sys.stderr, flush=True)
            print(said[-4000:], file=sys.stderr, flush=True)
    return failures


def mutants(configs_file: Path, entries: list[dict[str, Any]], *, jobs: int) -> int:
    if not entries:
        return 0

    failures = 0
    ports = _port_pool(jobs)
    with ThreadPoolExecutor(max_workers=jobs) as pool:
        futures = {
            pool.submit(
                _run_task,
                ports,
                configs_file,
                entry["module"],
                [entry["invariant"]],
                bool(entry.get("is_temporal", False)),
            ): entry
            for entry in entries
        }
        for future in as_completed(futures):
            entry = futures[future]
            module = entry["module"]
            inv = entry["invariant"]
            status, said, elapsed = future.result()
            if status == "violation":
                print(f"ok     {module} ({elapsed:.1f}s) violates {inv}", flush=True)
                continue
            failures += 1
            reason = (
                f"{inv} held, so it cannot see this bug"
                if status == "ok"
                else "the check did not run to a conclusion"
            )
            print(f"FAILED {module} ({elapsed:.1f}s): {reason}", file=sys.stderr, flush=True)
            print(said[-4000:], file=sys.stderr, flush=True)
    return failures


def export_itf(configs_file: Path, entries: list[dict[str, Any]], out_dir: Path, max_steps: int) -> int:
    out_dir.mkdir(parents=True, exist_ok=True)
    failures = 0
    for entry in entries:
        module = entry["module"]
        out_path = out_dir / f"{module}.itf.json"
        proc = subprocess.run(
            [
                "quint",
                "run",
                f"--main={module}",
                "--init=init",
                "--step=step",
                f"--max-steps={max_steps}",
                "--max-samples=1",
                f"--out-itf={out_path}",
                str(configs_file),
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        if proc.returncode != 0 or not out_path.is_file():
            failures += 1
            print(f"FAILED export-itf {module}", file=sys.stderr, flush=True)
            print((proc.stdout + proc.stderr)[-4000:], file=sys.stderr, flush=True)
        else:
            print(f"ok     export-itf {module} -> {out_path}", flush=True)
    return failures


def main() -> int:
    parser = argparse.ArgumentParser(description="Manifest-driven Quint runner for Switch Base v2")
    parser.add_argument(
        "mode",
        nargs="?",
        choices=["verify", "mutants", "all", "export-itf"],
        default="all",
    )
    parser.add_argument(
        "--out-dir",
        type=Path,
        default=None,
        help="Output directory for export-itf",
    )
    parser.add_argument(
        "--max-steps",
        type=int,
        default=20,
        help="Maximum trace steps for export-itf (default: 20)",
    )
    parser.add_argument(
        "--shard",
        type=_parse_shard,
        default=None,
        help="Run only shard K/N (1-indexed round-robin)",
    )
    parser.add_argument(
        "-j",
        "--jobs",
        type=int,
        default=_default_jobs(),
        help="Number of parallel TLC checks (default: min(cpus, 4))",
    )
    args = parser.parse_args()

    manifest = load_manifest()
    configs_file = SPECS / manifest.get("configs_file", "configs.qnt")
    if not configs_file.is_file():
        print(f"ERROR: Missing configs file: {configs_file}", file=sys.stderr)
        return 1

    jobs = max(1, args.jobs)
    failures = 0

    if args.mode == "export-itf":
        if args.out_dir is None:
            parser.error("export-itf requires --out-dir <dir>")
        return export_itf(configs_file, manifest["checks"], args.out_dir, args.max_steps)

    if args.mode in ("verify", "all"):
        failures += verify(configs_file, _take_shard(manifest["checks"], args.shard), jobs=jobs)
    if args.mode in ("mutants", "all"):
        failures += mutants(configs_file, _take_shard(manifest["mutants"], args.shard), jobs=jobs)

    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
