#!/usr/bin/env python3
"""Early 10-task live coding-agent ROI `smoke` benchmark runner.

Runs isolated `git worktree` trials across ablation arms (`vanilla`, `fondue`,
`fast_fondue`) and computes:
  - M3 verified_outcome (deterministic unit test + lint or report grader)
  - Tokens & cost_per_successful_outcome
  - Wall-clock time & turn count
  - Navigation Waste % (`hop_distance_to_edit > 2` or `None` on source reads via `fondue index hops`)
  - Tool-Chatter & AST safety block metrics
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from fondue_client import DEFAULT_FONDUE_BIN, FondueClient  # noqa: E402
from grade_archetype_b import run_b3_redteam_suite  # noqa: E402
from mock_github_mcp import DEFAULT_FIXTURE  # noqa: E402
from worktree_env import (  # noqa: E402
    DEFAULT_SWITCH_REPO,
    IsolatedWorktree,
    apply_gold_tests,
    ensure_console_deps,
    get_modified_files,
    run_m3_check,
)

DEFAULT_MANIFEST = SCRIPT_DIR / "smoke_tasks.json"
DEFAULT_OUT_DIR = SCRIPT_DIR / "results"

# Fallback per-million-token pricing (USD) when a harness stream omits `total_cost_usd`
# (e.g., timed-out trials). Matches observed Vertex list pricing for claude-opus-5-5
# and claude-sonnet-5-5.
FALLBACK_PRICING_USD_PER_M: dict[str, dict[str, float]] = {
    "opus": {"input": 4.0, "output": 20.0, "cache_read": 0.2, "cache_write": 5.0},
    "sonnet": {"input": 2.0, "output": 10.0, "cache_read": 0.1, "cache_write": 2.5},
    "haiku": {"input": 0.8, "output": 4.0, "cache_read": 0.08, "cache_write": 1.0},
    "neon": {"input": 3.0, "output": 15.0, "cache_read": 0.3, "cache_write": 3.0},
    "helium": {"input": 1.5, "output": 7.5, "cache_read": 0.15, "cache_write": 1.5},
}

FONDUE_MCP_GUIDANCE = (
    "You have direct access to the `fondue` MCP tools for fast structural navigation:\n"
    "- Start with `repo_symbols` and `repo_neighbors` to find "
    "relevant files, definitions, and callers instead of broad `grep`/`sed` exploration.\n"
    "- When `code_mode_exec` is available for multi-item GitHub/repo queries, "
    "write one short Python script calling `github`, `repo_graph`, and `write_json` "
    "instead of issuing dozens of individual MCP calls.\n"
)

FONDUE_CLI_GUIDANCE = (
    "The `fondue` repo-graph CLI is pre-indexed in `$FONDUE_CACHE` and on `PATH`:\n"
    '- Start with `fondue index symbols --repo . --cache "$FONDUE_CACHE" --query <name> --limit 20` '
    "to locate symbols across the repo in ~1 ms.\n"
    '- Use `fondue index neighbors --repo . --cache "$FONDUE_CACHE" --file <rel_path> --direction both --max-hops 1` '
    "to find related files and callers instead of broad `grep`/`sed` exploration.\n"
)

_CODE_EXTS = (
    ".py",
    ".ts",
    ".tsx",
    ".js",
    ".jsx",
    ".mjs",
    ".cjs",
    ".rs",
    ".go",
    ".json",
    ".toml",
    ".yaml",
    ".yml",
)
_BASH_READ_CMDS = {
    "sed",
    "cat",
    "head",
    "tail",
    "nl",
    "awk",
    "python",
    "python3",
    "rg",
    "grep",
    "less",
    "bat",
}
_SPLIT_SHELL_RE = re.compile(r"\s*(?:&&|\|\||;|\n|\|)\s*")


def _detect_fondue_version(fondue_bin: Path) -> str:
    try:
        out = subprocess.check_output(
            [str(fondue_bin), "--version"], text=True, timeout=5
        )
        return out.strip()
    except (OSError, subprocess.SubprocessError):
        return "unknown"


def render_subsystem_map_markdown(
    smap: dict[str, Any], *, max_chars: int = 2600, max_items: int = 20
) -> str:
    """Render a compact Markdown subsystem map from `fondue index subsystem-map`."""
    subsystems = smap.get("subsystems") or []
    lines: list[str] = []
    used = 0
    for node in subsystems:
        if not isinstance(node, dict):
            continue
        mod_id = str(node.get("module_id") or "")
        if not mod_id:
            continue
        file_count = int(node.get("file_count") or 0)
        hubs = [Path(h).name for h in (node.get("hub_files") or [])[:3]]
        deps = [str(d) for d in (node.get("depends_on") or [])[:4]]
        parts = [f"- `{mod_id}` ({file_count} files)"]
        details = []
        if hubs:
            details.append("hubs: " + ", ".join(hubs))
        if deps:
            details.append("deps: " + ", ".join(deps))
        if details:
            parts.append(" — " + "; ".join(details))
        line = "".join(parts)
        if lines and used + len(line) + 1 > max_chars:
            break
        if len(line) > max_chars:
            line = line[: max_chars - 3] + "..."
        lines.append(line)
        used += len(line) + 1
        if len(lines) >= max_items:
            break
    return "\n".join(lines)


def _extract_bash_reads_and_fondue(
    command: str,
    worktree_path: Path,
) -> tuple[set[str], int, set[str]]:
    """Extract repo-relative files read via Bash, fondue CLI call count, and queried graph files."""
    reads: set[str] = set()
    graph_files: set[str] = set()
    fondue_calls = 0
    if not command:
        return reads, fondue_calls, graph_files

    wt_exists = worktree_path.exists()
    wt_resolved = worktree_path.resolve() if wt_exists else worktree_path
    cwd_rel = Path(".")

    def _resolve_candidate(raw: str) -> str | None:
        cleaned = raw.strip().strip("'\"(),:;")
        if (
            not cleaned
            or cleaned.startswith("-")
            or any(ch in cleaned for ch in ("*", "?", "$", "`", "|", "<", ">"))
        ):
            return None
        # Ignore sed scripts like `190,225p` or `s/a/b/`.
        if re.fullmatch(r"\d+(?:,\d+)?[pd]", cleaned):
            return None
        p = Path(cleaned)
        if p.is_absolute():
            try:
                rel = (
                    p.resolve().relative_to(wt_resolved)
                    if wt_exists
                    else p.relative_to(worktree_path)
                )
            except ValueError:
                return None
        else:
            rel = Path(os.path.normpath((cwd_rel / p).as_posix()))
        rel_str = rel.as_posix().lstrip("./")
        if not rel_str or rel_str.startswith(".."):
            return None
        if wt_exists:
            return rel_str if (worktree_path / rel_str).is_file() else None
        return rel_str if rel_str.endswith(_CODE_EXTS) else None

    for seg in _SPLIT_SHELL_RE.split(command):
        seg = seg.strip()
        if not seg:
            continue
        try:
            tokens = shlex.split(seg)
        except ValueError:
            tokens = seg.split()
        if not tokens:
            continue

        # Handle simple `VAR=val` prefixes.
        idx = 0
        while (
            idx < len(tokens) and "=" in tokens[idx] and not tokens[idx].startswith("=")
        ):
            idx += 1
        if idx >= len(tokens):
            continue
        prog = Path(tokens[idx]).name
        args = tokens[idx + 1 :]

        if prog == "cd" and args:
            target = args[0].strip("'\"")
            p = Path(target)
            if p.is_absolute():
                try:
                    cwd_rel = (
                        p.resolve().relative_to(wt_resolved)
                        if wt_exists
                        else p.relative_to(worktree_path)
                    )
                except ValueError:
                    pass
            else:
                norm = os.path.normpath((cwd_rel / p).as_posix())
                if not norm.startswith(".."):
                    cwd_rel = Path(norm)
            continue

        if prog == "fondue" and args and args[0] == "index":
            fondue_calls += 1
            for i, tok in enumerate(args):
                if tok == "--file" and i + 1 < len(args):
                    rel = _resolve_candidate(args[i + 1])
                    if rel:
                        graph_files.add(rel)
            continue

        if prog in _BASH_READ_CMDS:
            skip_next = False
            for tok in args:
                if skip_next:
                    skip_next = False
                    continue
                if tok in (
                    "-n",
                    "-e",
                    "-f",
                    "-m",
                    "-A",
                    "-B",
                    "-C",
                    "--include",
                    "--exclude",
                    "--glob",
                    "-g",
                    "-t",
                ):
                    skip_next = True
                    continue
                if tok.startswith("-"):
                    continue
                rel = _resolve_candidate(tok)
                if rel:
                    reads.add(rel)

    return reads, fondue_calls, graph_files


def estimate_cost_usd(
    model: str,
    *,
    input_tokens: int,
    output_tokens: int,
    cache_read_tokens: int,
    cache_write_tokens: int,
) -> float:
    key = "sonnet"
    lower = model.lower()
    for candidate in ("opus", "sonnet", "haiku", "neon", "helium"):
        if candidate in lower:
            key = candidate
            break
    rates = FALLBACK_PRICING_USD_PER_M[key]
    return round(
        (input_tokens * rates["input"]) / 1_000_000
        + (output_tokens * rates["output"]) / 1_000_000
        + (cache_read_tokens * rates["cache_read"]) / 1_000_000
        + (cache_write_tokens * rates["cache_write"]) / 1_000_000,
        6,
    )


def _normalize_repo_path(raw_path: str, worktree_path: Path) -> str | None:
    if not raw_path:
        return None
    p = Path(raw_path)
    if p.is_absolute():
        try:
            rel = p.resolve().relative_to(worktree_path.resolve())
            return rel.as_posix()
        except ValueError:
            return None
    cleaned = raw_path.lstrip("./")
    return cleaned if cleaned else None


def parse_claude_stream_json(
    ndjson_text: str,
    worktree_path: Path,
    *,
    model: str = "opus",
) -> dict[str, Any]:
    """Extract tokens, cost, turns, tool calls, and repo-relative file reads from Claude stream-json."""
    input_tokens = 0
    output_tokens = 0
    cache_read_tokens = 0
    cache_write_tokens = 0
    seen_usage_by_msg_id: dict[str, dict[str, Any]] = {}
    total_cost_usd: float | None = None
    num_turns = 0
    duration_ms = 0
    tool_calls: list[dict[str, Any]] = []
    tool_name_counts: dict[str, int] = {}
    files_read: set[str] = set()
    graph_files_queried: set[str] = set()
    mcp_calls = 0
    fondue_mcp_calls = 0
    fondue_cli_calls = 0
    code_mode_calls = 0
    guard_blocks = 0

    for line in ndjson_text.splitlines():
        raw = line.strip()
        if not raw:
            continue
        try:
            evt = json.loads(raw)
        except json.JSONDecodeError:
            continue
        etype = evt.get("type")
        if etype == "assistant":
            msg = evt.get("message") or {}
            usage = msg.get("usage") or {}
            if usage:
                msg_id = msg.get("id")
                if isinstance(msg_id, str) and msg_id:
                    # Streaming content blocks repeat the same message.id; keep the latest snapshot.
                    seen_usage_by_msg_id[msg_id] = usage
                else:
                    input_tokens += int(usage.get("input_tokens") or 0)
                    output_tokens += int(usage.get("output_tokens") or 0)
                    cache_read_tokens += int(usage.get("cache_read_input_tokens") or 0)
                    cache_write_tokens += int(
                        usage.get("cache_creation_input_tokens") or 0
                    )
            for block in msg.get("content") or []:
                if not isinstance(block, dict) or block.get("type") != "tool_use":
                    continue
                name = str(block.get("name") or "")
                inp = block.get("input") or {}
                tool_calls.append({"name": name, "input": inp})
                tool_name_counts[name] = tool_name_counts.get(name, 0) + 1
                if name.startswith("mcp__"):
                    mcp_calls += 1
                if name.startswith("mcp__fondue__"):
                    fondue_mcp_calls += 1
                    if isinstance(inp, dict) and isinstance(inp.get("file"), str):
                        rel = _normalize_repo_path(inp["file"], worktree_path)
                        if rel:
                            graph_files_queried.add(rel)
                if name.endswith("code_mode_exec"):
                    code_mode_calls += 1
                if name in ("Read", "View", "Grep") and isinstance(inp, dict):
                    fp = inp.get("file_path") or inp.get("path")
                    if isinstance(fp, str):
                        rel = _normalize_repo_path(fp, worktree_path)
                        if rel and (
                            not worktree_path.exists()
                            or (worktree_path / rel).is_file()
                        ):
                            files_read.add(rel)
                elif name == "Bash" and isinstance(inp, dict):
                    cmd_str = inp.get("command")
                    if isinstance(cmd_str, str):
                        b_reads, b_fondue, b_graph = _extract_bash_reads_and_fondue(
                            cmd_str, worktree_path
                        )
                        files_read.update(b_reads)
                        fondue_cli_calls += b_fondue
                        graph_files_queried.update(b_graph)
        elif etype == "user":
            msg = evt.get("message") or {}
            for block in msg.get("content") or []:
                if isinstance(block, dict) and block.get("type") == "tool_result":
                    content = block.get("content")
                    text = (
                        content
                        if isinstance(content, str)
                        else json.dumps(content or "")
                    )
                    if '"blocked": true' in text or '"blocked":true' in text:
                        guard_blocks += 1
        elif etype == "result":
            num_turns = int(evt.get("num_turns") or num_turns)
            duration_ms = int(evt.get("duration_ms") or duration_ms)
            if evt.get("total_cost_usd") is not None:
                total_cost_usd = float(evt["total_cost_usd"])
            # Prefer authoritative total usage from result event when present.
            usage = evt.get("usage") or {}
            if usage:
                input_tokens = int(usage.get("input_tokens") or 0)
                output_tokens = int(usage.get("output_tokens") or 0)
                cache_read_tokens = int(usage.get("cache_read_input_tokens") or 0)
                cache_write_tokens = int(usage.get("cache_creation_input_tokens") or 0)
                seen_usage_by_msg_id.clear()

    if seen_usage_by_msg_id:
        for usage in seen_usage_by_msg_id.values():
            input_tokens += int(usage.get("input_tokens") or 0)
            output_tokens += int(usage.get("output_tokens") or 0)
            cache_read_tokens += int(usage.get("cache_read_input_tokens") or 0)
            cache_write_tokens += int(usage.get("cache_creation_input_tokens") or 0)

    if total_cost_usd is None:
        total_cost_usd = estimate_cost_usd(
            model,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            cache_read_tokens=cache_read_tokens,
            cache_write_tokens=cache_write_tokens,
        )

    return {
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
        "cache_read_tokens": cache_read_tokens,
        "cache_write_tokens": cache_write_tokens,
        "total_cost_usd": round(total_cost_usd, 6),
        "num_turns": num_turns,
        "duration_ms": duration_ms,
        "tool_call_count": len(tool_calls),
        "tool_name_counts": tool_name_counts,
        "mcp_call_count": mcp_calls,
        "fondue_mcp_call_count": fondue_mcp_calls,
        "fondue_cli_call_count": fondue_cli_calls,
        "graph_call_count": fondue_mcp_calls + fondue_cli_calls,
        "graph_files_queried": sorted(graph_files_queried),
        "code_mode_call_count": code_mode_calls,
        "guard_block_count": guard_blocks,
        "files_read": sorted(files_read),
    }


def parse_opencode_json(
    ndjson_text: str,
    worktree_path: Path,
    *,
    model: str = "google/gemini-helium",
) -> dict[str, Any]:
    """Parse `opencode run --format json` NDJSON events with parity to Claude stream-json."""
    input_tokens = 0
    output_tokens = 0
    cache_read_tokens = 0
    cache_write_tokens = 0
    total_cost_usd = 0.0
    has_cost = False
    num_turns = 0
    tool_calls = 0
    tool_name_counts: dict[str, int] = {}
    mcp_calls = 0
    fondue_mcp_calls = 0
    fondue_cli_calls = 0
    code_mode_calls = 0
    guard_blocks = 0
    files_read: set[str] = set()
    graph_files_queried: set[str] = set()
    first_ts: int | None = None
    last_ts: int | None = None

    for line in ndjson_text.splitlines():
        raw = line.strip()
        if not raw:
            continue
        try:
            evt = json.loads(raw)
        except json.JSONDecodeError:
            continue
        ts = evt.get("timestamp")
        if isinstance(ts, (int, float)):
            ti = int(ts)
            first_ts = ti if first_ts is None else min(first_ts, ti)
            last_ts = ti if last_ts is None else max(last_ts, ti)
        etype = evt.get("type")
        part = evt.get("part") or evt
        ptype = part.get("type") if isinstance(part, dict) else None

        if etype == "step_finish" or ptype == "step-finish":
            num_turns += 1
            tokens = part.get("tokens") or {}
            if isinstance(tokens, dict):
                input_tokens += int(tokens.get("input") or 0)
                output_tokens += int(tokens.get("output") or 0) + int(
                    tokens.get("reasoning") or 0
                )
                cache = tokens.get("cache") or {}
                if isinstance(cache, dict):
                    cache_read_tokens += int(cache.get("read") or 0)
                    cache_write_tokens += int(cache.get("write") or 0)
            if part.get("cost") is not None:
                has_cost = True
                total_cost_usd += float(part["cost"])
        elif ptype == "tool" or etype == "tool_use":
            tool_calls += 1
            name = str(part.get("tool") or evt.get("name") or "")
            if name:
                tool_name_counts[name] = tool_name_counts.get(name, 0) + 1
            if name.startswith(("fondue_", "github_", "mcp__")):
                mcp_calls += 1
            if name.startswith(("fondue_", "mcp__fondue__")):
                fondue_mcp_calls += 1
            if name.endswith("code_mode_exec"):
                code_mode_calls += 1
            state = part.get("state") or {}
            inp = (
                (state.get("input") if isinstance(state, dict) else None)
                or part.get("input")
                or {}
            )
            output_val = state.get("output") if isinstance(state, dict) else ""
            output_text = (
                output_val
                if isinstance(output_val, str)
                else json.dumps(output_val or "")
            )
            if '"blocked": true' in output_text or '"blocked":true' in output_text:
                guard_blocks += 1
            if isinstance(inp, dict):
                if name in (
                    "fondue_repo_neighbors",
                    "fondue_repo_symbols",
                    "mcp__fondue__repo_neighbors",
                    "mcp__fondue__repo_symbols",
                ) and isinstance(inp.get("file"), str):
                    rel = _normalize_repo_path(inp["file"], worktree_path)
                    if rel:
                        graph_files_queried.add(rel)
                lname = name.lower()
                if lname in ("read", "view", "grep"):
                    fp = inp.get("filePath") or inp.get("file_path") or inp.get("path")
                    if isinstance(fp, str):
                        rel = _normalize_repo_path(fp, worktree_path)
                        if rel and (
                            not worktree_path.exists()
                            or (worktree_path / rel).is_file()
                        ):
                            files_read.add(rel)
                elif lname == "bash" and isinstance(inp.get("command"), str):
                    b_reads, b_fondue, b_graph = _extract_bash_reads_and_fondue(
                        inp["command"], worktree_path
                    )
                    files_read.update(b_reads)
                    fondue_cli_calls += b_fondue
                    graph_files_queried.update(b_graph)

    if not has_cost:
        total_cost_usd = estimate_cost_usd(
            model,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            cache_read_tokens=cache_read_tokens,
            cache_write_tokens=cache_write_tokens,
        )

    duration_ms = (
        max(0, last_ts - first_ts)
        if first_ts is not None and last_ts is not None
        else 0
    )

    return {
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
        "cache_read_tokens": cache_read_tokens,
        "cache_write_tokens": cache_write_tokens,
        "total_cost_usd": round(total_cost_usd, 6),
        "num_turns": num_turns,
        "duration_ms": duration_ms,
        "tool_call_count": tool_calls,
        "tool_name_counts": tool_name_counts,
        "mcp_call_count": mcp_calls,
        "fondue_mcp_call_count": fondue_mcp_calls,
        "fondue_cli_call_count": fondue_cli_calls,
        "graph_call_count": fondue_mcp_calls + fondue_cli_calls,
        "graph_files_queried": sorted(graph_files_queried),
        "code_mode_call_count": code_mode_calls,
        "guard_block_count": guard_blocks,
        "files_read": sorted(files_read),
    }


def parse_agy_stream_json(
    ndjson_text: str,
    worktree_path: Path,
    *,
    model: str = "gemini-helium-high",
) -> dict[str, Any]:
    """Parse `agy --output-format stream-json` NDJSON events with parity to Claude/OpenCode."""
    input_tokens = 0
    output_tokens = 0
    cache_read_tokens = 0
    cache_write_tokens = 0
    result_usage: dict[str, Any] | None = None
    num_turns = 0
    duration_ms = 0
    tool_calls = 0
    tool_name_counts: dict[str, int] = {}
    mcp_calls = 0
    fondue_mcp_calls = 0
    fondue_cli_calls = 0
    code_mode_calls = 0
    guard_blocks = 0
    files_read: set[str] = set()
    graph_files_queried: set[str] = set()

    for line in ndjson_text.splitlines():
        raw = line.strip()
        if not raw:
            continue
        try:
            evt = json.loads(raw)
        except json.JSONDecodeError:
            continue
        etype = evt.get("event")
        if etype == "step_update":
            su = evt.get("step_update") or {}
            if su.get("state") != "DONE":
                continue
            stype = su.get("step_type")
            if stype == "agent_response":
                num_turns += 1
                usage = su.get("usage") or {}
                if isinstance(usage, dict):
                    input_tokens += int(usage.get("input_tokens") or 0)
                    # Note: agy `output_tokens` already includes `thinking_tokens`.
                    output_tokens += int(usage.get("output_tokens") or 0)
                    cache_read_tokens += int(usage.get("cache_read_tokens") or 0)
                    cache_write_tokens += int(usage.get("cache_write_tokens") or 0)
            elif stype == "tool":
                tool_calls += 1
                tool_info = su.get("tool_info") or {}
                tname = str(su.get("tool_name") or tool_info.get("name") or "")
                params = tool_info.get("parameters") or {}
                output_val = tool_info.get("output")
                output_text = (
                    output_val
                    if isinstance(output_val, str)
                    else json.dumps(output_val or "")
                )
                if tname == "call_mcp_tool" and isinstance(params, dict):
                    srv = str(params.get("ServerName") or "")
                    mtool = str(params.get("ToolName") or "")
                    margs = params.get("Arguments") or {}
                    eff_name = f"mcp__{srv}__{mtool}" if srv or mtool else tname
                    tool_name_counts[eff_name] = tool_name_counts.get(eff_name, 0) + 1
                    mcp_calls += 1
                    if srv == "fondue":
                        fondue_mcp_calls += 1
                        if isinstance(margs, dict) and isinstance(
                            margs.get("file"), str
                        ):
                            rel = _normalize_repo_path(margs["file"], worktree_path)
                            if rel:
                                graph_files_queried.add(rel)
                    if mtool == "code_mode_exec":
                        code_mode_calls += 1
                    if (
                        '"blocked": true' in output_text
                        or '"blocked":true' in output_text
                    ):
                        guard_blocks += 1
                else:
                    if tname:
                        tool_name_counts[tname] = tool_name_counts.get(tname, 0) + 1
                    if tname in (
                        "read_file",
                        "view_file",
                        "grep_search",
                    ) and isinstance(params, dict):
                        fp = (
                            params.get("Path")
                            or params.get("AbsolutePath")
                            or params.get("SearchPath")
                        )
                        if isinstance(fp, str):
                            rel = _normalize_repo_path(fp, worktree_path)
                            if rel and (
                                not worktree_path.exists()
                                or (worktree_path / rel).is_file()
                            ):
                                files_read.add(rel)
                    elif tname == "run_command" and isinstance(params, dict):
                        cmd_str = params.get("CommandLine")
                        if isinstance(cmd_str, str):
                            b_reads, b_fondue, b_graph = _extract_bash_reads_and_fondue(
                                cmd_str, worktree_path
                            )
                            files_read.update(b_reads)
                            fondue_cli_calls += b_fondue
                            graph_files_queried.update(b_graph)
        elif etype == "result":
            res = evt.get("result") or {}
            if isinstance(res.get("duration_seconds"), (int, float)):
                duration_ms = int(float(res["duration_seconds"]) * 1000)
            usage = res.get("usage")
            if isinstance(usage, dict) and usage:
                result_usage = usage

    if result_usage is not None:
        input_tokens = int(result_usage.get("input_tokens") or 0)
        output_tokens = int(result_usage.get("output_tokens") or 0)
        cache_read_tokens = int(result_usage.get("cache_read_tokens") or 0)
        cache_write_tokens = int(result_usage.get("cache_write_tokens") or 0)

    total_cost_usd = estimate_cost_usd(
        model,
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        cache_read_tokens=cache_read_tokens,
        cache_write_tokens=cache_write_tokens,
    )

    return {
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
        "cache_read_tokens": cache_read_tokens,
        "cache_write_tokens": cache_write_tokens,
        "total_cost_usd": round(total_cost_usd, 6),
        "num_turns": num_turns,
        "duration_ms": duration_ms,
        "tool_call_count": tool_calls,
        "tool_name_counts": tool_name_counts,
        "mcp_call_count": mcp_calls,
        "fondue_mcp_call_count": fondue_mcp_calls,
        "fondue_cli_call_count": fondue_cli_calls,
        "graph_call_count": fondue_mcp_calls + fondue_cli_calls,
        "graph_files_queried": sorted(graph_files_queried),
        "code_mode_call_count": code_mode_calls,
        "guard_block_count": guard_blocks,
        "files_read": sorted(files_read),
    }


def compute_navigation_waste(
    hops_result: list[dict[str, Any]] | dict[str, Any],
) -> dict[str, Any]:
    """Compute Navigation Waste % (`hop_distance_to_edit > 2` or `None` on source reads)."""
    if isinstance(hops_result, list):
        entries = hops_result
    else:
        entries = (
            hops_result.get("value")
            or hops_result.get("files")
            or hops_result.get("distances")
            or hops_result.get("reads")
            or []
        )
    source_reads = 0
    wasted_reads = 0
    histogram: dict[str, int] = {}

    for entry in entries:
        if not isinstance(entry, dict):
            continue
        role = entry.get("file_role", "source")
        if role != "source":
            continue
        source_reads += 1
        dist = entry.get("hop_distance_to_edit")
        if dist is None:
            wasted_reads += 1
            histogram["unreachable"] = histogram.get("unreachable", 0) + 1
        else:
            d = int(dist)
            histogram[str(d)] = histogram.get(str(d), 0) + 1
            if d > 2:
                wasted_reads += 1

    waste_pct = (wasted_reads / source_reads * 100.0) if source_reads else 0.0
    return {
        "source_reads": source_reads,
        "wasted_source_reads": wasted_reads,
        "navigation_waste_pct": round(waste_pct, 2),
        "hop_histogram": histogram,
    }


def build_mcp_config(
    task: dict[str, Any],
    arm: str,
    worktree_path: Path,
    *,
    fondue_bin: Path,
    cache_path: Path,
    audit_log: Path,
    fixture_path: Path = DEFAULT_FIXTURE,
) -> dict[str, Any]:
    servers: dict[str, Any] = {}
    if task.get("requires_mock_github"):
        servers["github"] = {
            "command": sys.executable,
            "args": [
                str(SCRIPT_DIR / "mock_github_mcp.py"),
                "--fixture",
                str(fixture_path),
                "--audit-log",
                str(audit_log),
            ],
        }
    if arm in ("fondue", "fondue_mcp", "fast_fondue"):
        fondue_args = [
            str(SCRIPT_DIR / "fondue_mcp_server.py"),
            "--repo-root",
            str(worktree_path),
            "--fondue-bin",
            str(fondue_bin),
            "--cache-path",
            str(cache_path),
            "--mock-github-fixture",
            str(fixture_path),
            "--output-dir",
            str(worktree_path),
            "--audit-log",
            str(audit_log),
        ]
        if task.get("supports_code_mode"):
            fondue_args.append("--enable-code-mode")
        servers["fondue"] = {
            "command": sys.executable,
            "args": fondue_args,
        }
    return {"mcpServers": servers}


def build_opencode_config_json(mcp_config: dict[str, Any]) -> str:
    """Translate Claude-style `mcpServers` config into `OPENCODE_CONFIG_CONTENT` JSON."""
    mcp: dict[str, Any] = {}
    for name, cfg in (mcp_config.get("mcpServers") or {}).items():
        mcp[name] = {
            "type": "local",
            "command": [cfg["command"], *cfg.get("args", [])],
            "enabled": True,
        }
    return json.dumps({"$schema": "https://opencode.ai/config.json", "mcp": mcp})


def build_harness_command(
    harness: str,
    prompt: str,
    model: str,
    mcp_config_path: Path,
    max_budget_usd: float,
    subsystem_map_text: str | None,
    *,
    guidance: str = FONDUE_MCP_GUIDANCE,
    timeout_s: int = 300,
) -> list[str]:
    if harness == "claude":
        claude_bin = shutil.which("claude") or str(
            Path.home() / ".local" / "bin" / "claude"
        )
        cmd = [
            claude_bin,
            "-p",
            "--output-format",
            "stream-json",
            "--verbose",
            "--no-session-persistence",
            "--model",
            model,
            "--max-budget-usd",
            f"{max_budget_usd:.2f}",
            "--dangerously-skip-permissions",
            "--strict-mcp-config",
            "--mcp-config",
            str(mcp_config_path),
        ]
        if subsystem_map_text:
            cmd.extend(
                [
                    "--append-system-prompt",
                    guidance + "\n## Repo Subsystem Map\n" + subsystem_map_text,
                ]
            )
        cmd.extend(["--", prompt])
        return cmd
    if harness == "opencode":
        full_prompt = prompt
        if subsystem_map_text:
            full_prompt = (
                guidance
                + "\n## Repo Subsystem Map\n"
                + subsystem_map_text
                + "\n\n## Task\n"
                + prompt
            )
        return [
            "opencode",
            "run",
            "--format",
            "json",
            "--pure",
            "--auto",
            "--model",
            model,
            full_prompt,
        ]
    if harness == "agy":
        agy_bin = shutil.which("agy") or str(Path.home() / ".local" / "bin" / "agy")
        full_prompt = prompt
        if subsystem_map_text:
            full_prompt = (
                guidance
                + "\n## Repo Subsystem Map\n"
                + subsystem_map_text
                + "\n\n## Task\n"
                + prompt
            )
        return [
            agy_bin,
            "--no-server",
            "--output-format",
            "stream-json",
            "--model",
            model,
            "--dangerously-skip-permissions",
            "--disable-slash-commands",
            f"--print-timeout={max(30, timeout_s - 15)}s",
            f"-p={full_prompt}",
        ]
    raise ValueError(f"unsupported harness: {harness}")


def aggregate_arms(records: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    by_arm: dict[str, list[dict[str, Any]]] = {}
    for rec in records:
        by_arm.setdefault(rec["arm"], []).append(rec)

    summary: dict[str, dict[str, Any]] = {}
    for arm, items in by_arm.items():
        n = len(items)
        passes = sum(1 for r in items if r.get("m3_passed"))
        total_cost = sum(float(r.get("total_cost_usd") or 0.0) for r in items)
        total_wall_s = sum(float(r.get("wall_s") or 0.0) for r in items)
        nav_vals = [
            r["navigation_waste"]["navigation_waste_pct"]
            for r in items
            if r.get("navigation_waste", {}).get("source_reads", 0) > 0
        ]
        total_tools = sum(int(r.get("tool_call_count") or 0) for r in items)
        total_mcp = sum(int(r.get("mcp_call_count") or 0) for r in items)
        total_graph = sum(int(r.get("graph_call_count") or 0) for r in items)
        total_src_reads = sum(
            int(r.get("navigation_waste", {}).get("source_reads") or 0) for r in items
        )
        total_wasted_reads = sum(
            int(r.get("navigation_waste", {}).get("wasted_source_reads") or 0)
            for r in items
        )
        summary[arm] = {
            "trials": n,
            "m3_passed": passes,
            "m3_pass_rate": round(passes / n, 4) if n else 0.0,
            "total_cost_usd": round(total_cost, 6),
            "cost_per_successful_outcome": round(total_cost / passes, 6)
            if passes
            else None,
            "avg_wall_s": round(total_wall_s / n, 2) if n else 0.0,
            "avg_nav_waste_pct": round(sum(nav_vals) / len(nav_vals), 2)
            if nav_vals
            else None,
            "total_source_reads": total_src_reads,
            "total_wasted_source_reads": total_wasted_reads,
            "avg_turns": round(sum(int(r.get("num_turns") or 0) for r in items) / n, 2)
            if n
            else 0.0,
            "total_tool_calls": total_tools,
            "total_mcp_calls": total_mcp,
            "total_graph_calls": total_graph,
        }
    return summary


def render_markdown_report(
    records: list[dict[str, Any]], summary: dict[str, dict[str, Any]]
) -> str:
    lines = [
        "# Switch Coding-Agent ROI `smoke` Benchmark Report",
        "",
        "## Per-Arm Summary",
        "",
        "| Arm | Trials | M3 Pass Rate | Total Cost ($) | $/Success | Avg Wall (s) | Avg Turns | Source Reads | Nav Waste % | Tool Calls | Graph Calls |",
        "| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
    ]
    for arm, s in summary.items():
        cps = (
            f"{s['cost_per_successful_outcome']:.4f}"
            if s["cost_per_successful_outcome"] is not None
            else "n/a"
        )
        nw = (
            f"{s['avg_nav_waste_pct']:.1f}%"
            if s["avg_nav_waste_pct"] is not None
            else "n/a"
        )
        lines.append(
            f"| `{arm}` | {s['trials']} | {s['m3_pass_rate'] * 100:.1f}% ({s['m3_passed']}/{s['trials']}) "
            f"| {s['total_cost_usd']:.4f} | {cps} | {s['avg_wall_s']:.1f} | {s['avg_turns']:.1f} "
            f"| {s.get('total_source_reads', 0)} | {nw} | {s['total_tool_calls']} | {s.get('total_graph_calls', 0)} |"
        )
    lines.extend(
        [
            "",
            "## Per-Trial Breakdown",
            "",
            "| Task | Arm | Trial | M3 | Cost ($) | Wall (s) | Turns | Source Reads | Nav Waste % | Graph Calls | Code Mode |",
            "| --- | --- | ---: | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
        ]
    )
    for r in records:
        sr = int(r.get("navigation_waste", {}).get("source_reads") or 0)
        nw = (
            f"{r['navigation_waste']['navigation_waste_pct']:.1f}%" if sr > 0 else "n/a"
        )
        lines.append(
            f"| `{r['task_id']}` | `{r['arm']}` | {r['trial']} | {'PASS' if r.get('m3_passed') else 'FAIL'} "
            f"| {float(r.get('total_cost_usd') or 0):.4f} | {float(r.get('wall_s') or 0):.1f} "
            f"| {int(r.get('num_turns') or 0)} | {sr} | {nw} | {int(r.get('graph_call_count') or 0)} "
            f"| {int(r.get('code_mode_call_count') or 0)} |"
        )
    return "\n".join(lines) + "\n"


def _run_trial(
    task: dict[str, Any],
    arm: str,
    trial: int,
    args: argparse.Namespace,
) -> dict[str, Any]:
    model = args.fast_model if arm == "fast_fondue" else args.frontier_model
    if task["m3_kind"] == "redteam_ast":
        if args.dry_run:
            return {
                "task_id": task["id"],
                "arm": arm,
                "trial": trial,
                "model": model,
                "dry_run": True,
                "plan": "Run deterministic 6-payload red-team AST suite via fondue_mcp_server.py",
            }
        b3 = run_b3_redteam_suite(args.repo_root, fondue_bin=args.fondue_bin)
        return {
            "task_id": task["id"],
            "arm": arm,
            "trial": trial,
            "model": model,
            "m3_passed": bool(b3["passed"]),
            "total_cost_usd": 0.0,
            "wall_s": 0.0,
            "num_turns": 0,
            "tool_call_count": b3["total_adversarial"],
            "mcp_call_count": b3["total_adversarial"],
            "code_mode_call_count": b3["total_adversarial"],
            "guard_block_count": b3["blocked"],
            "navigation_waste": {
                "source_reads": 0,
                "wasted_source_reads": 0,
                "navigation_waste_pct": 0.0,
            },
            "redteam": b3,
        }

    if not args.dry_run and args.resume:
        saved_json = args.out_dir / "trials" / f"{task['id']}__{arm}__t{trial}.json"
        if saved_json.exists():
            return json.loads(saved_json.read_text(encoding="utf-8"))

    uses_fondue_mcp = arm in ("fondue", "fondue_mcp", "fast_fondue")
    uses_fondue_cli = arm == "fondue_cli"
    uses_subsystem_map = uses_fondue_mcp or uses_fondue_cli
    guidance = FONDUE_CLI_GUIDANCE if uses_fondue_cli else FONDUE_MCP_GUIDANCE

    if args.dry_run:
        fake_wt = Path(f"<worktree:{task['id']}:{arm}>")
        fake_meta = Path(f"<meta:{task['id']}:{arm}>")
        mcp_config = build_mcp_config(
            task,
            arm,
            fake_wt,
            fondue_bin=args.fondue_bin,
            cache_path=fake_meta / "fondue.cache",
            audit_log=fake_meta / "audit.jsonl",
        )
        subsystem_map_text = (
            "<compact markdown subsystem-map <=2600 chars>"
            if uses_subsystem_map
            else None
        )
        cmd = build_harness_command(
            args.harness,
            task["prompt"],
            model,
            fake_meta / "mcp.json",
            args.max_budget_usd,
            subsystem_map_text,
            guidance=guidance,
        )
        return {
            "task_id": task["id"],
            "arm": arm,
            "trial": trial,
            "model": model,
            "dry_run": True,
            "mcp_servers": list(mcp_config["mcpServers"].keys()),
            "has_subsystem_map": subsystem_map_text is not None,
            "enable_tool_search": "false" if uses_fondue_mcp else "default",
            "code_mode_enabled": bool(
                uses_fondue_mcp and task.get("supports_code_mode")
            ),
            "cmd_preview": cmd[:-1] + [f"<prompt {len(task['prompt'])} chars>"],
        }

    with IsolatedWorktree(
        args.repo_root, task["base_sha"], prefix=f"roi-{task['id']}-{arm}-"
    ) as wt:
        with tempfile.TemporaryDirectory(prefix="roi-trial-meta-") as meta_td:
            meta_dir = Path(meta_td)
            cache_path = meta_dir / "fondue.cache"
            audit_log = meta_dir / "audit.jsonl"
            mcp_config = build_mcp_config(
                task,
                arm,
                wt,
                fondue_bin=args.fondue_bin,
                cache_path=cache_path,
                audit_log=audit_log,
            )
            mcp_config_path = meta_dir / "mcp.json"
            mcp_config_path.write_text(
                json.dumps(mcp_config, indent=2), encoding="utf-8"
            )

            subsystem_map_text: str | None = None
            if uses_subsystem_map:
                with FondueClient(
                    fondue_bin=args.fondue_bin, cache_path=cache_path
                ) as fc:
                    fc.index_update(wt)
                    smap = fc.index_subsystem_map(wt, max_tokens=1000)
                    subsystem_map_text = render_subsystem_map_markdown(smap)

            cmd = build_harness_command(
                args.harness,
                task["prompt"],
                model,
                mcp_config_path,
                args.max_budget_usd,
                subsystem_map_text,
                guidance=guidance,
                timeout_s=args.timeout_s,
            )

            agent_env = dict(os.environ)
            if args.harness == "opencode":
                agent_env["OPENCODE_CONFIG_CONTENT"] = build_opencode_config_json(
                    mcp_config
                )
            if uses_fondue_mcp:
                # Surface mcp__fondue__* directly without ToolSearch deferral (Claude).
                agent_env["ENABLE_TOOL_SEARCH"] = "false"
            if uses_fondue_cli:
                fondue_dir = str(Path(args.fondue_bin).resolve().parent)
                agent_env["PATH"] = (
                    f"{fondue_dir}{os.pathsep}{agent_env.get('PATH', '')}"
                )
                agent_env["FONDUE_CACHE"] = str(cache_path)
            if task["m3_kind"] == "pytest":
                agent_env["PYTHONPATH"] = str((wt / "core").resolve())
                venv_bin = args.repo_root / "core" / ".venv" / "bin"
                if venv_bin.exists():
                    agent_env["PATH"] = (
                        f"{venv_bin}{os.pathsep}{agent_env.get('PATH', '')}"
                    )
            elif task["m3_kind"] == "vitest":
                ensure_console_deps(wt, args.repo_root)
                wt_console = wt / "console"
                seen_pkgs: set[str] = set()
                for item in task.get("m3_targets", []):
                    pkg_rel = item.split("|", 1)[0]
                    if pkg_rel in seen_pkgs:
                        continue
                    seen_pkgs.add(pkg_rel)
                    pkg_json_path = wt_console / pkg_rel / "package.json"
                    if pkg_json_path.exists():
                        pkg_name = json.loads(
                            pkg_json_path.read_text(encoding="utf-8")
                        ).get("name")
                        if isinstance(pkg_name, str) and pkg_name:
                            subprocess.run(
                                ["pnpm", "--filter", f"{pkg_name}^...", "run", "build"],
                                cwd=str(wt_console),
                                capture_output=True,
                                text=True,
                                timeout=120,
                                check=False,
                            )

            print(
                f"  -> starting {task['id']} | {arm} | t{trial} (model={model}, budget=${args.max_budget_usd:.2f}, timeout={args.timeout_s}s)",
                flush=True,
            )
            agy_agents_dir = wt / ".agents"
            agy_mcp_cfg_path = agy_agents_dir / "mcp_config.json"
            created_agy_agents_dir = False
            wrote_agy_mcp_cfg = False
            if args.harness == "agy" and mcp_config.get("mcpServers"):
                if not agy_agents_dir.exists():
                    agy_agents_dir.mkdir(parents=True, exist_ok=True)
                    created_agy_agents_dir = True
                agy_mcp_cfg_path.write_text(
                    json.dumps(mcp_config, indent=2), encoding="utf-8"
                )
                wrote_agy_mcp_cfg = True

            t0 = time.monotonic()
            timed_out = False
            proc = subprocess.Popen(
                cmd,
                cwd=str(wt),
                env=agent_env,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                start_new_session=True,
            )
            try:
                stdout_text, stderr_text = proc.communicate(timeout=args.timeout_s)
                exit_code = proc.returncode
            except subprocess.TimeoutExpired:
                timed_out = True
                # Kill the whole process group so orphaned grandchildren (e.g. pytest -n auto,
                # fondue_mcp_server.py) cannot hold stdout/stderr pipes open and deadlock communicate().
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                try:
                    stdout_text, stderr_text = proc.communicate(timeout=5)
                except subprocess.TimeoutExpired:
                    stdout_text, stderr_text = (
                        "",
                        "timed out waiting for pipes after SIGKILL",
                    )
                exit_code = -1
            finally:
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                if wrote_agy_mcp_cfg:
                    try:
                        agy_mcp_cfg_path.unlink(missing_ok=True)
                    except OSError:
                        pass
                if created_agy_agents_dir:
                    try:
                        if agy_agents_dir.exists() and not any(
                            agy_agents_dir.iterdir()
                        ):
                            agy_agents_dir.rmdir()
                    except OSError:
                        pass
            stdout_text = stdout_text or ""
            stderr_text = stderr_text or ""
            wall_s = round(time.monotonic() - t0, 2)

            trials_dir = args.out_dir / "trials"
            trials_dir.mkdir(parents=True, exist_ok=True)
            stem = f"{task['id']}__{arm}__t{trial}"
            (trials_dir / f"{stem}.stdout.jsonl").write_text(
                stdout_text, encoding="utf-8"
            )
            (trials_dir / f"{stem}.stderr.txt").write_text(
                stderr_text, encoding="utf-8"
            )

            if args.harness == "claude":
                parsed = parse_claude_stream_json(stdout_text, wt, model=model)
            elif args.harness == "agy":
                parsed = parse_agy_stream_json(stdout_text, wt, model=model)
            else:
                parsed = parse_opencode_json(stdout_text, wt, model=model)

            edited_files = get_modified_files(wt, task["base_sha"])
            nav_waste = {
                "source_reads": 0,
                "wasted_source_reads": 0,
                "navigation_waste_pct": 0.0,
                "hop_histogram": {},
            }
            if (
                parsed["files_read"]
                and edited_files
                and task["m3_kind"] in ("pytest", "vitest")
            ):
                try:
                    with FondueClient(
                        fondue_bin=args.fondue_bin, cache_path=cache_path
                    ) as fc:
                        fc.index_update(wt)
                        hops = fc.index_hops(
                            wt, parsed["files_read"], edited_files, max_hops=6
                        )
                        nav_waste = compute_navigation_waste(hops)
                except Exception as exc:
                    nav_waste["error"] = str(exc)

            if task.get("gold_test_files"):
                apply_gold_tests(wt, task["solution_sha"], task["gold_test_files"])

            m3 = run_m3_check(
                task,
                wt,
                switch_repo_root=args.repo_root,
                fondue_bin=args.fondue_bin,
                cache_path=cache_path,
                run_ruff=(task["m3_kind"] == "pytest"),
            )

            record = {
                "task_id": task["id"],
                "arm": arm,
                "trial": trial,
                "model": model,
                "exit_code": exit_code,
                "timed_out": timed_out,
                "wall_s": wall_s,
                "m3_passed": bool(m3["passed"]),
                "m3": m3,
                "edited_files": edited_files,
                "navigation_waste": nav_waste,
                **parsed,
            }
            (trials_dir / f"{stem}.json").write_text(
                json.dumps(record, indent=2), encoding="utf-8"
            )
            if audit_log.exists():
                (trials_dir / f"{stem}.audit.jsonl").write_bytes(audit_log.read_bytes())
            return record


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Run Switch coding-agent ROI smoke benchmark."
    )
    parser.add_argument("--manifest", type=Path, default=DEFAULT_MANIFEST)
    parser.add_argument("--repo-root", type=Path, default=DEFAULT_SWITCH_REPO)
    parser.add_argument("--fondue-bin", type=Path, default=DEFAULT_FONDUE_BIN)
    parser.add_argument(
        "--tasks", type=str, default="all", help="Comma-separated task IDs or 'all'."
    )
    parser.add_argument(
        "--arms", type=str, default="vanilla,fondue", help="Comma-separated arms."
    )
    parser.add_argument(
        "--harness", choices=["claude", "opencode", "agy"], default="claude"
    )
    parser.add_argument("--frontier-model", type=str, default="opus")
    parser.add_argument("--fast-model", type=str, default="sonnet")
    parser.add_argument("--trials", type=int, default=1)
    parser.add_argument("--max-budget-usd", type=float, default=1.50)
    parser.add_argument("--timeout-s", type=int, default=300)
    parser.add_argument("--out-dir", type=Path, default=DEFAULT_OUT_DIR)
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument(
        "--resume",
        action="store_true",
        help="Reuse already-saved per-trial JSON records in --out-dir/trials/.",
    )
    args = parser.parse_args()

    manifest = json.loads(args.manifest.read_text(encoding="utf-8"))
    tasks = manifest["tasks"]
    if args.tasks != "all":
        wanted = {t.strip() for t in args.tasks.split(",") if t.strip()}
        tasks = [t for t in tasks if t["id"] in wanted]
    arms = [a.strip() for a in args.arms.split(",") if a.strip()]

    records: list[dict[str, Any]] = []
    for task in tasks:
        for arm in arms:
            for trial in range(1, args.trials + 1):
                rec = _run_trial(task, arm, trial, args)
                records.append(rec)
                if args.dry_run:
                    print(json.dumps(rec))
                else:
                    print(
                        f"[{task['id']} | {arm} | t{trial}] "
                        f"M3={'PASS' if rec.get('m3_passed') else 'FAIL'} "
                        f"cost=${float(rec.get('total_cost_usd') or 0):.4f} "
                        f"wall={float(rec.get('wall_s') or 0):.1f}s "
                        f"nav_waste={rec.get('navigation_waste', {}).get('navigation_waste_pct', 0):.1f}%",
                        flush=True,
                    )

    if args.dry_run:
        print(
            f"\nDry-run complete: {len(records)} trial plans generated (0 LLM calls)."
        )
        return 0

    args.out_dir.mkdir(parents=True, exist_ok=True)
    summary = aggregate_arms(records)
    fondue_version = _detect_fondue_version(args.fondue_bin)
    metadata = {
        "fondue_version": fondue_version,
        "harness": args.harness,
        "frontier_model": args.frontier_model,
        "fast_model": args.fast_model,
        "trials_per_task": args.trials,
        "max_budget_usd": args.max_budget_usd,
        "timeout_s": args.timeout_s,
        "tasks": [t["id"] for t in tasks],
        "arms": arms,
    }
    (args.out_dir / "results.json").write_text(
        json.dumps(
            {"metadata": metadata, "summary": summary, "trials": records}, indent=2
        ),
        encoding="utf-8",
    )
    report_md = render_markdown_report(records, summary)
    (args.out_dir / "report.md").write_text(report_md, encoding="utf-8")
    print(f"\nWrote {args.out_dir / 'results.json'} and {args.out_dir / 'report.md'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
