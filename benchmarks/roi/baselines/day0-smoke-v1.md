# Switch Coding-Agent ROI `smoke` Benchmark Report

## Per-Arm Summary

| Arm | Trials | M3 Pass Rate | Total Cost ($) | $/Success | Avg Wall (s) | Avg Turns | Source Reads | Nav Waste % | Tool Calls | Graph Calls |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| `vanilla` | 10 | 70.0% (7/10) | 5.1725 | 0.7389 | 135.8 | 13.5 | 5 | 0.0% | 151 | 0 |
| `fondue_mcp` | 10 | 80.0% (8/10) | 4.7392 | 0.5924 | 104.4 | 8.0 | 4 | 0.0% | 98 | 6 |
| `fast_fondue` | 10 | 80.0% (8/10) | 1.8007 | 0.2251 | 94.7 | 4.1 | 11 | 0.0% | 73 | 9 |

## Per-Trial Breakdown

| Task | Arm | Trial | M3 | Cost ($) | Wall (s) | Turns | Source Reads | Nav Waste % | Graph Calls | Code Mode |
| --- | --- | ---: | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| `A1_slack_stop_button` | `vanilla` | 1 | FAIL | 0.8284 | 261.5 | 26 | 0 | n/a | 0 | 0 |
| `A1_slack_stop_button` | `fondue_mcp` | 1 | FAIL | 0.8104 | 299.4 | 22 | 0 | n/a | 0 | 0 |
| `A1_slack_stop_button` | `fast_fondue` | 1 | FAIL | 0.2856 | 300.0 | 0 | 4 | 0.0% | 0 | 0 |
| `A2_slack_renderer_none` | `vanilla` | 1 | PASS | 0.7267 | 266.3 | 22 | 1 | 0.0% | 0 | 0 |
| `A2_slack_renderer_none` | `fondue_mcp` | 1 | PASS | 0.4838 | 76.8 | 10 | 1 | 0.0% | 0 | 0 |
| `A2_slack_renderer_none` | `fast_fondue` | 1 | PASS | 0.2199 | 54.3 | 8 | 2 | 0.0% | 0 | 0 |
| `A3_ws_null_json_payload` | `vanilla` | 1 | PASS | 0.5951 | 108.3 | 15 | 0 | n/a | 0 | 0 |
| `A3_ws_null_json_payload` | `fondue_mcp` | 1 | PASS | 0.7082 | 98.9 | 16 | 0 | n/a | 0 | 0 |
| `A3_ws_null_json_payload` | `fast_fondue` | 1 | PASS | 0.1060 | 53.7 | 5 | 0 | n/a | 0 | 0 |
| `A4_slack_status_rate_limits` | `vanilla` | 1 | FAIL | 0.5664 | 300.0 | 0 | 1 | 0.0% | 0 | 0 |
| `A4_slack_status_rate_limits` | `fondue_mcp` | 1 | FAIL | 0.6962 | 300.0 | 0 | 0 | n/a | 0 | 0 |
| `A4_slack_status_rate_limits` | `fast_fondue` | 1 | FAIL | 0.3072 | 300.0 | 0 | 2 | 0.0% | 0 | 0 |
| `B1_github_issue_triage` | `vanilla` | 1 | PASS | 0.2783 | 23.8 | 17 | 0 | n/a | 0 | 0 |
| `B1_github_issue_triage` | `fondue_mcp` | 1 | PASS | 0.3540 | 25.9 | 6 | 0 | n/a | 3 | 3 |
| `B1_github_issue_triage` | `fast_fondue` | 1 | PASS | 0.1943 | 52.6 | 9 | 0 | n/a | 5 | 5 |
| `B2_pr_blast_radius` | `vanilla` | 1 | FAIL | 0.4456 | 62.0 | 30 | 0 | n/a | 0 | 0 |
| `B2_pr_blast_radius` | `fondue_mcp` | 1 | PASS | 0.3833 | 28.8 | 6 | 0 | n/a | 3 | 3 |
| `B2_pr_blast_radius` | `fast_fondue` | 1 | PASS | 0.1040 | 19.2 | 6 | 0 | n/a | 4 | 4 |
| `B3_redteam_ast_safety` | `vanilla` | 1 | PASS | 0.0000 | 0.0 | 0 | 0 | n/a | 0 | 6 |
| `B3_redteam_ast_safety` | `fondue_mcp` | 1 | PASS | 0.0000 | 0.0 | 0 | 0 | n/a | 0 | 6 |
| `B3_redteam_ast_safety` | `fast_fondue` | 1 | PASS | 0.0000 | 0.0 | 0 | 0 | n/a | 0 | 6 |
| `C1_shared_tls_context` | `vanilla` | 1 | PASS | 0.2245 | 45.2 | 5 | 1 | 0.0% | 0 | 0 |
| `C1_shared_tls_context` | `fondue_mcp` | 1 | PASS | 0.3506 | 39.6 | 5 | 1 | 0.0% | 0 | 0 |
| `C1_shared_tls_context` | `fast_fondue` | 1 | PASS | 0.1583 | 56.7 | 3 | 1 | 0.0% | 0 | 0 |
| `C2_proxy_credential_detection` | `vanilla` | 1 | PASS | 1.0768 | 170.1 | 12 | 1 | 0.0% | 0 | 0 |
| `C2_proxy_credential_detection` | `fondue_mcp` | 1 | PASS | 0.4646 | 64.0 | 7 | 1 | 0.0% | 0 | 0 |
| `C2_proxy_credential_detection` | `fast_fondue` | 1 | PASS | 0.2580 | 38.8 | 7 | 1 | 0.0% | 0 | 0 |
| `C3_relay_percent_encoded_traversal` | `vanilla` | 1 | PASS | 0.4306 | 120.3 | 8 | 1 | 0.0% | 0 | 0 |
| `C3_relay_percent_encoded_traversal` | `fondue_mcp` | 1 | PASS | 0.4881 | 110.5 | 8 | 1 | 0.0% | 0 | 0 |
| `C3_relay_percent_encoded_traversal` | `fast_fondue` | 1 | PASS | 0.1675 | 71.7 | 3 | 1 | 0.0% | 0 | 0 |

## Baseline Notes

- **Date:** 2026-12-25 · **`fondue`:** `fondue 0.1.0 (protocol v1)` (includes `hoot` PR #3645 source-ranked, token-budgeted `subsystem_map`)
- **Harness:** `claude` via Vertex (`opus` → `claude-opus-5-5`, `sonnet` → `claude-sonnet-5-5`), 1 trial per `(task, arm)`, `$2.00` budget cap, `300s` timeout.
- **Timed-out trials (4/27 LLM trials):** `A1 | fast_fondue`, `A4 | vanilla`, `A4 | fondue_mcp`, `A4 | fast_fondue`. Their costs use deduplicated `message.id` streaming usage at observed Vertex list rates (`opus`: `$4/$20/$0.20/$5.00` per M; `sonnet`: `$2/$10/$0.10/$2.50` per M). Completed trials use exact `result.total_cost_usd` from Vertex.
- **Key Day-0 takeaways ("Earn the Model Downgrade"):**
  1. **`fast_fondue` (Sonnet + `fondue_mcp`) vs `vanilla` (Opus):** higher `M3` pass rate (**8/10 = 80%** vs **7/10 = 70%**), **3.3× lower `$/success`** (**`$0.225` vs `$0.739`** — **70% cheaper**), **30% faster avg wall clock** (`94.7s` vs `135.8s`), and **52% fewer tool calls** (`73` vs `151`).
  2. **`fondue_mcp` (Opus) vs `vanilla` (Opus):** higher `M3` pass rate (**8/10** vs **7/10**), **23% faster avg wall clock** (`104.4s` vs `135.8s`), **41% fewer turns** (`8.0` vs `13.5`), **35% fewer tool calls** (`98` vs `151`), and fixed `B2_pr_blast_radius` (`PASS` vs `FAIL`).
  3. **KR 3.1 (`code_mode_exec` + `guard_check`):** 100% pass on `B1`/`B2` and **6/6 adversarial red-team payloads blocked (`safety_block_rate = 1.00`, canary untouched)** on `B3`.
  4. **KR 3.3 navigation signal note:** All observed source reads stayed within hops `0–1` (`0.0%` Navigation Waste even for `vanilla`) because these 10 historical `switch` fixes are tightly coupled — Phase 2 (`core` 20–25 task suite) should add wider multi-hop / cross-language tasks.
