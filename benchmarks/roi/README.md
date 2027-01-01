# Switch Coding-Agent ROI `smoke` Benchmark (Tier 2)

Early 10-task live coding-agent ROI benchmark and thin standalone `fondue` MCP server
aligned with §8 of `internal/q1-kr3-roi-auto-mode-design.md`.

## Layout

- `fondue_client.py` — Pure stdlib wrapper around warm `fondue serve` (`protocol_version: 1` handshake, per-RPC timeouts, temp-file stderr drain, automatic crash/timeout restart).
- `fondue_mcp_server.py` — Standalone stdio JSON-RPC 2.0 MCP server exposing `repo_subsystem_map`, `repo_neighbors`, `repo_symbols`, `guard_check`, and (with `--enable-code-mode`) AST-gated `code_mode_exec`.
- `mock_github_mcp.py` + `fixtures/github_fixture.json` — Deterministic mock GitHub MCP server for Archetype B multi-tool orchestration tasks.
- `smoke_tasks.json` — 10-task `smoke` manifest (4 Archetype A, 3 Archetype B incl. red-team AST safety, 3 Archetype C).
- `grade_archetype_b.py` — Ground-truth deterministic graders and reference Code Mode scripts for `B1`, `B2`, and `B3`.
- `worktree_env.py` — Detached `git worktree` isolation and `M3` (`pytest` + `ruff`, `vitest`, report graders) verification.
- `validate_tasks.py` — Zero-LLM validator proving `base_sha` fails and `solution_sha` passes for all git tasks, reference Code Mode scripts pass `B1`/`B2`, and `B3` blocks 6/6 adversarial payloads.
- `run_benchmark.py` — Live ablation runner (`vanilla`, `fondue_mcp`, `fast_fondue`, `fondue_cli`) supporting `claude`, `agy`, and `opencode` harnesses.
- `test_benchmark_harness.py` — Unit and real stdio MCP integration tests.

## Quick Verification (Zero LLM Spend)

```bash
# 1. Unit & real stdio MCP integration tests (incl. fondue serve crash-restart)
python3 -m unittest discover -s benchmarks/roi -p 'test_*.py' -v

# 2. Gold-patch & red-team validator across all 10 smoke tasks
python3 benchmarks/roi/validate_tasks.py

# 3. Runner dry-run plan inspection
python3 benchmarks/roi/run_benchmark.py --tasks all --arms vanilla,fondue,fast_fondue --dry-run
```

## Live Ablation Run (Spends Model Calls)

Recorded Day-0 baselines:
- Claude (`opus` / `sonnet` via `claude`): [baselines/day0-smoke-v1.md](baselines/day0-smoke-v1.md) ([JSON](baselines/day0-smoke-v1.json))
- Gemini (`gemini-4-neon-high` / `gemini-helium-high` via `agy`): [baselines/day0-smoke-agy-gemini-v1.md](baselines/day0-smoke-agy-gemini-v1.md) ([JSON](baselines/day0-smoke-agy-gemini-v1.json))

```bash
# Claude Code (Vertex)
python3 benchmarks/roi/run_benchmark.py \
  --tasks all \
  --arms vanilla,fondue_mcp,fast_fondue \
  --harness claude \
  --frontier-model opus \
  --fast-model sonnet \
  --trials 1 \
  --max-budget-usd 2.00 \
  --timeout-s 300 \
  --out-dir benchmarks/roi/results/day0-smoke-v1

# Antigravity CLI (Gemini Neon / Helium)
python3 benchmarks/roi/run_benchmark.py \
  --tasks all \
  --arms vanilla,fondue_mcp,fast_fondue \
  --harness agy \
  --frontier-model gemini-4-neon-high \
  --fast-model gemini-helium-high \
  --trials 1 \
  --timeout-s 300 \
  --out-dir benchmarks/roi/results/day0-smoke-agy-gemini-v1

# OpenCode CLI (Google API)
python3 benchmarks/roi/run_benchmark.py \
  --tasks all \
  --arms vanilla,fondue_mcp,fast_fondue \
  --harness opencode \
  --frontier-model google/gemini-4-neon \
  --fast-model google/gemini-helium \
  --trials 1 \
  --timeout-s 300 \
  --out-dir benchmarks/roi/results/day0-smoke-opencode-gemini-v1
```

Pass `--resume` to reuse already-saved per-trial records under `<out-dir>/trials/`.
