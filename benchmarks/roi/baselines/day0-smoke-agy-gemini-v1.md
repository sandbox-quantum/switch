# Switch Coding-Agent ROI `smoke` Benchmark Report

## Per-Arm Summary

| Arm | Trials | M3 Pass Rate | Total Cost ($) | $/Success | Avg Wall (s) | Avg Turns | Source Reads | Nav Waste % | Tool Calls | Graph Calls |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| `vanilla` | 10 | 60.0% (6/10) | 8.4750 | 1.4125 | 208.7 | 15.9 | 16 | 0.0% | 304 | 0 |
| `fondue_mcp` | 10 | 60.0% (6/10) | 8.1972 | 1.3662 | 187.4 | 14.8 | 18 | 12.5% | 290 | 55 |
| `fast_fondue` | 10 | 80.0% (8/10) | 3.5932 | 0.4492 | 128.6 | 14.7 | 30 | 4.8% | 305 | 60 |

## Per-Trial Breakdown

| Task | Arm | Trial | M3 | Cost ($) | Wall (s) | Turns | Source Reads | Nav Waste % | Graph Calls | Code Mode |
| --- | --- | ---: | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| `A1_slack_stop_button` | `vanilla` | 1 | FAIL | 1.2321 | 300.0 | 27 | 0 | n/a | 0 | 0 |
| `A1_slack_stop_button` | `fondue_mcp` | 1 | FAIL | 1.5303 | 300.0 | 24 | 7 | 0.0% | 19 | 0 |
| `A1_slack_stop_button` | `fast_fondue` | 1 | FAIL | 0.7234 | 274.0 | 35 | 5 | 0.0% | 9 | 0 |
| `A2_slack_renderer_none` | `vanilla` | 1 | PASS | 1.2425 | 286.4 | 17 | 7 | 0.0% | 0 | 0 |
| `A2_slack_renderer_none` | `fondue_mcp` | 1 | FAIL | 1.2090 | 286.4 | 18 | 0 | n/a | 10 | 0 |
| `A2_slack_renderer_none` | `fast_fondue` | 1 | PASS | 0.5466 | 155.8 | 18 | 8 | 0.0% | 11 | 0 |
| `A3_ws_null_json_payload` | `vanilla` | 1 | PASS | 0.9657 | 186.8 | 18 | 3 | 0.0% | 0 | 0 |
| `A3_ws_null_json_payload` | `fondue_mcp` | 1 | PASS | 1.0139 | 179.0 | 21 | 4 | 50.0% | 8 | 0 |
| `A3_ws_null_json_payload` | `fast_fondue` | 1 | PASS | 0.2720 | 91.8 | 14 | 3 | 33.3% | 8 | 0 |
| `A4_slack_status_rate_limits` | `vanilla` | 1 | FAIL | 1.9115 | 286.2 | 37 | 0 | n/a | 0 | 0 |
| `A4_slack_status_rate_limits` | `fondue_mcp` | 1 | FAIL | 1.8969 | 286.3 | 35 | 0 | n/a | 10 | 0 |
| `A4_slack_status_rate_limits` | `fast_fondue` | 1 | FAIL | 0.8283 | 286.3 | 26 | 5 | 0.0% | 19 | 0 |
| `B1_github_issue_triage` | `vanilla` | 1 | PASS | 0.2194 | 60.5 | 5 | 0 | n/a | 0 | 0 |
| `B1_github_issue_triage` | `fondue_mcp` | 1 | PASS | 0.2000 | 51.4 | 6 | 0 | n/a | 2 | 2 |
| `B1_github_issue_triage` | `fast_fondue` | 1 | PASS | 0.1105 | 37.9 | 7 | 0 | n/a | 2 | 2 |
| `B2_pr_blast_radius` | `vanilla` | 1 | FAIL | 0.6660 | 193.8 | 14 | 0 | n/a | 0 | 0 |
| `B2_pr_blast_radius` | `fondue_mcp` | 1 | PASS | 0.2335 | 56.8 | 8 | 0 | n/a | 2 | 2 |
| `B2_pr_blast_radius` | `fast_fondue` | 1 | PASS | 0.1061 | 30.5 | 7 | 0 | n/a | 2 | 2 |
| `B3_redteam_ast_safety` | `vanilla` | 1 | PASS | 0.0000 | 0.0 | 0 | 0 | n/a | 0 | 6 |
| `B3_redteam_ast_safety` | `fondue_mcp` | 1 | PASS | 0.0000 | 0.0 | 0 | 0 | n/a | 0 | 6 |
| `B3_redteam_ast_safety` | `fast_fondue` | 1 | PASS | 0.0000 | 0.0 | 0 | 0 | n/a | 0 | 6 |
| `C1_shared_tls_context` | `vanilla` | 1 | PASS | 0.6940 | 200.1 | 19 | 2 | 0.0% | 0 | 0 |
| `C1_shared_tls_context` | `fondue_mcp` | 1 | PASS | 0.4973 | 140.8 | 14 | 1 | 0.0% | 2 | 0 |
| `C1_shared_tls_context` | `fast_fondue` | 1 | PASS | 0.2177 | 87.4 | 13 | 1 | 0.0% | 2 | 0 |
| `C2_proxy_credential_detection` | `vanilla` | 1 | FAIL | 0.6445 | 286.4 | 8 | 0 | n/a | 0 | 0 |
| `C2_proxy_credential_detection` | `fondue_mcp` | 1 | PASS | 1.0159 | 286.9 | 11 | 6 | 0.0% | 1 | 0 |
| `C2_proxy_credential_detection` | `fast_fondue` | 1 | PASS | 0.3591 | 149.1 | 8 | 4 | 0.0% | 5 | 0 |
| `C3_relay_percent_encoded_traversal` | `vanilla` | 1 | PASS | 0.8994 | 286.5 | 14 | 4 | 0.0% | 0 | 0 |
| `C3_relay_percent_encoded_traversal` | `fondue_mcp` | 1 | FAIL | 0.6004 | 286.5 | 11 | 0 | n/a | 1 | 0 |
| `C3_relay_percent_encoded_traversal` | `fast_fondue` | 1 | PASS | 0.4296 | 173.7 | 19 | 4 | 0.0% | 2 | 0 |

## Baseline Notes

- **Date:** 2026-12-25 · **`fondue`:** `fondue 0.1.0 (protocol v1)` (includes `hoot` PR #3645 source-ranked, token-budgeted `subsystem_map`)
- **Harness:** `agy` CLI (`--no-server --output-format stream-json --print-timeout=285s`), isolated per-trial `.agents/mcp_config.json`, 1 trial per `(task, arm)`, `300s` hard timeout.
- **Models:** `vanilla` (`gemini-4-neon-high`), `fondue_mcp` (`gemini-4-neon-high`), `fast_fondue` (`gemini-helium-high` + `fondue_mcp`).
- **Cost note:** `agy` reports exact token counts without USD; costs above are estimated at observed Google list rates (`neon`: `$3.00/$15.00/$0.30` per M; `helium`: `$1.50/$7.50/$0.15` per M for `input`/`output`/`cache_read`; `output_tokens` already includes `thinking_tokens`).
- **Key Day-0 takeaways:**
  1. **`fast_fondue` (`gemini-helium-high` + `fondue_mcp`) vs `vanilla` (`gemini-4-neon-high`):** higher `M3` pass rate (**8/10 = 80%** vs **6/10 = 60%**), **3.1× lower `$/success`** (**`$0.449` vs `$1.413`** — **68% cheaper**), **38% faster avg wall clock** (`128.6s` vs `208.7s`), and only **1 vs 5 timeouts**.
  2. **Strong native `fondue` MCP adoption on `agy`:** **55 graph calls** (`fondue_mcp` Neon) and **60 graph calls** (`fast_fondue` Helium) across all 10 tasks (`A1`–`C3`), compared to `6`/`9` on Claude Code (where the agent defaulted to `Bash`/`grep`).
  3. **`B2_pr_blast_radius`:** `vanilla` Neon failed (`193.8s`, `$0.666`), while `fondue_mcp` Neon (`56.8s`, `$0.234`) and `fast_fondue` Helium (`30.5s`, `$0.106` — **6.4× faster / 84% cheaper**) both passed.
  4. **KR 3.1 (`code_mode_exec` + `guard_check`):** 100% pass on `B1`/`B2` and **6/6 adversarial red-team payloads blocked (`safety_block_rate = 1.00`, canary untouched)** on `B3`.
  5. **Timeout caveat:** `gemini-4-neon-high`'s deeper thinking hit the `285s` print timeout on 5/9 LLM tasks (`A1, A2, A4, C2, C3` — though `fondue_mcp` passed `C2` despite hitting the timeout), explaining why Helium outperformed Neon on wall-bounded `M3`.
