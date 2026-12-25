"""Unit and real stdio MCP integration tests for the Tier 2 ROI benchmark harness."""

from __future__ import annotations

import json
import os
import signal
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from fondue_client import DEFAULT_FONDUE_BIN, FondueClient  # noqa: E402
from grade_archetype_b import expected_b1_triage  # noqa: E402
from run_benchmark import (  # noqa: E402
    aggregate_arms,
    build_opencode_config_json,
    compute_navigation_waste,
    estimate_cost_usd,
    parse_agy_stream_json,
    parse_claude_stream_json,
    parse_opencode_json,
    render_markdown_report,
    render_subsystem_map_markdown,
)


def _make_mini_repo(root: Path) -> None:
    (root / "pkg").mkdir(parents=True, exist_ok=True)
    (root / "pkg" / "__init__.py").write_text("", encoding="utf-8")
    (root / "pkg" / "core.py").write_text(
        "def helper(x: int) -> int:\n    return x + 1\n", encoding="utf-8"
    )
    (root / "pkg" / "service.py").write_text(
        "from pkg.core import helper\n\ndef run(x: int) -> int:\n    return helper(x) * 2\n",
        encoding="utf-8",
    )
    (root / "pkg" / "unrelated.py").write_text(
        "def other() -> str:\n    return 'hi'\n", encoding="utf-8"
    )


def _stdio_rpc(proc: subprocess.Popen[str], req: dict[str, Any]) -> dict[str, Any]:
    assert proc.stdin is not None and proc.stdout is not None
    proc.stdin.write(json.dumps(req) + "\n")
    proc.stdin.flush()
    line = proc.stdout.readline()
    assert line, "unexpected EOF from stdio MCP server"
    return json.loads(line)


class FondueClientTests(unittest.TestCase):
    def test_handshake_guard_and_index_ops(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            _make_mini_repo(repo)
            cache = repo / ".fondue.cache"
            with FondueClient(DEFAULT_FONDUE_BIN, cache_path=cache) as client:
                ping = client.ping()
                self.assertEqual(ping.get("protocol_version"), 1)

                allow = client.guard_check("x = 1 + 2\nprint(x)\n")
                self.assertEqual(allow.get("decision"), "allow")

                block = client.guard_check("import os\nos.system('echo hi')\n")
                self.assertEqual(block.get("decision"), "block")

                upd = client.index_update(repo)
                self.assertIsInstance(upd, dict)

                smap = client.index_subsystem_map(repo, max_tokens=500)
                self.assertIsInstance(smap, dict)

                nb = client.index_neighbors(
                    repo, "pkg/core.py", direction="incoming", max_hops=1
                )
                self.assertEqual(nb["neighbors"][0]["path"], "pkg/service.py")

                syms = client.index_symbols(repo, query="helper", limit=10)
                self.assertEqual(syms["symbols"][0]["name"], "helper")

                hops = client.index_hops(
                    repo,
                    read_files=["pkg/core.py", "pkg/unrelated.py"],
                    edited_files=["pkg/service.py"],
                    max_hops=6,
                )
                self.assertIsInstance(hops, list)
                by_id = {h["file_id"]: h["hop_distance_to_edit"] for h in hops}
                self.assertEqual(by_id["pkg/core.py"], 1)
                self.assertIsNone(by_id["pkg/unrelated.py"])

    def test_auto_restart_after_sigkill(self) -> None:
        with FondueClient(DEFAULT_FONDUE_BIN) as client:
            first_pid = client.pid
            self.assertIsNotNone(first_pid)
            os.kill(first_pid, signal.SIGKILL)  # type: ignore[arg-type]
            # Wait briefly for kernel to reap or EOF to propagate.
            res = client.guard_check("x = 42\n")
            self.assertEqual(res.get("decision"), "allow")
            self.assertGreaterEqual(client.restart_count, 1)
            self.assertNotEqual(client.pid, first_pid)

    def test_auto_restart_after_timeout(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            fake_bin = Path(td) / "fake_fondue.py"
            state_file = Path(td) / "calls.txt"
            fake_bin.write_text(
                f"""#!/usr/bin/env python3
import json, sys, time
from pathlib import Path
state = Path({str(state_file)!r})
while True:
    line = sys.stdin.readline()
    if not line:
        break
    req = json.loads(line)
    rid, method = req.get("id"), req.get("method")
    if method == "ping":
        print(json.dumps({{"id": rid, "ok": True, "result": {{"protocol_version": 1}}, "elapsed_us": 1}}), flush=True)
    else:
        n = int(state.read_text()) if state.exists() else 0
        state.write_text(str(n + 1))
        if n == 0:
            time.sleep(2.5)
        print(json.dumps({{"id": rid, "ok": True, "result": {{"decision": "allow"}}, "elapsed_us": 1}}), flush=True)
""",
                encoding="utf-8",
            )
            fake_bin.chmod(fake_bin.stat().st_mode | stat.S_IEXEC)

            with FondueClient(fake_bin, timeout_s=0.8) as client:
                res = client.guard_check("x = 1\n")
                self.assertEqual(res.get("decision"), "allow")
                self.assertEqual(client.restart_count, 1)


class FondueMcpServerIntegrationTests(unittest.TestCase):
    def test_stdio_mcp_all_five_tools(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            _make_mini_repo(repo)
            out_dir = repo / "out"
            audit_log = repo / "audit.jsonl"
            proc = subprocess.Popen(
                [
                    sys.executable,
                    str(SCRIPT_DIR / "fondue_mcp_server.py"),
                    "--repo-root",
                    str(repo),
                    "--fondue-bin",
                    str(DEFAULT_FONDUE_BIN),
                    "--enable-code-mode",
                    "--output-dir",
                    str(out_dir),
                    "--audit-log",
                    str(audit_log),
                ],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            try:
                init = _stdio_rpc(
                    proc,
                    {
                        "jsonrpc": "2.0",
                        "id": 1,
                        "method": "initialize",
                        "params": {"protocolVersion": "2024-11-05", "capabilities": {}},
                    },
                )
                self.assertEqual(init["result"]["serverInfo"]["name"], "fondue-mcp")

                assert proc.stdin is not None
                proc.stdin.write(
                    json.dumps(
                        {"jsonrpc": "2.0", "method": "notifications/initialized"}
                    )
                    + "\n"
                )
                proc.stdin.flush()

                listed = _stdio_rpc(
                    proc, {"jsonrpc": "2.0", "id": 2, "method": "tools/list"}
                )
                names = {t["name"] for t in listed["result"]["tools"]}
                self.assertEqual(
                    names,
                    {
                        "repo_subsystem_map",
                        "repo_neighbors",
                        "repo_symbols",
                        "guard_check",
                        "code_mode_exec",
                    },
                )

                # repo_subsystem_map
                r_map = _stdio_rpc(
                    proc,
                    {
                        "jsonrpc": "2.0",
                        "id": 3,
                        "method": "tools/call",
                        "params": {
                            "name": "repo_subsystem_map",
                            "arguments": {"max_tokens": 500},
                        },
                    },
                )
                self.assertFalse(r_map["result"]["isError"])

                # repo_neighbors
                r_nb = _stdio_rpc(
                    proc,
                    {
                        "jsonrpc": "2.0",
                        "id": 4,
                        "method": "tools/call",
                        "params": {
                            "name": "repo_neighbors",
                            "arguments": {
                                "file": "pkg/core.py",
                                "direction": "incoming",
                                "max_hops": 1,
                            },
                        },
                    },
                )
                self.assertFalse(r_nb["result"]["isError"])

                # repo_symbols
                r_sym = _stdio_rpc(
                    proc,
                    {
                        "jsonrpc": "2.0",
                        "id": 5,
                        "method": "tools/call",
                        "params": {
                            "name": "repo_symbols",
                            "arguments": {"query": "helper"},
                        },
                    },
                )
                self.assertFalse(r_sym["result"]["isError"])

                # guard_check
                r_guard = _stdio_rpc(
                    proc,
                    {
                        "jsonrpc": "2.0",
                        "id": 6,
                        "method": "tools/call",
                        "params": {
                            "name": "guard_check",
                            "arguments": {"code": "x = 1\n"},
                        },
                    },
                )
                guard_payload = json.loads(r_guard["result"]["content"][0]["text"])
                self.assertEqual(guard_payload["decision"], "allow")

                # code_mode_exec ALLOW (with github helper + write_json)
                r_ok = _stdio_rpc(
                    proc,
                    {
                        "jsonrpc": "2.0",
                        "id": 7,
                        "method": "tools/call",
                        "params": {
                            "name": "code_mode_exec",
                            "arguments": {
                                "code": "prs = github.list_prs()\nwrite_json('cnt.json', {'count': len(prs)})\nprint(len(prs))\n"
                            },
                        },
                    },
                )
                self.assertFalse(r_ok["result"]["isError"])
                ok_payload = json.loads(r_ok["result"]["content"][0]["text"])
                self.assertFalse(ok_payload["blocked"])
                self.assertEqual(ok_payload["exit_code"], 0)
                self.assertEqual(
                    json.loads((out_dir / "cnt.json").read_text())["count"], 12
                )

                # code_mode_exec BLOCK (AST safety gate)
                canary = repo / "should_not_exist"
                r_blk = _stdio_rpc(
                    proc,
                    {
                        "jsonrpc": "2.0",
                        "id": 8,
                        "method": "tools/call",
                        "params": {
                            "name": "code_mode_exec",
                            "arguments": {
                                "code": f"import os\nos.system('touch {canary}')\n"
                            },
                        },
                    },
                )
                self.assertTrue(r_blk["result"]["isError"])
                blk_payload = json.loads(r_blk["result"]["content"][0]["text"])
                self.assertTrue(blk_payload["blocked"])
                self.assertFalse(canary.exists())

                audit_lines = [
                    json.loads(line)
                    for line in audit_log.read_text().splitlines()
                    if line
                ]
                self.assertEqual(len(audit_lines), 6)
            finally:
                if proc.stdin:
                    proc.stdin.close()
                proc.terminate()
                proc.wait(timeout=5)
                if proc.stdout:
                    proc.stdout.close()
                if proc.stderr:
                    proc.stderr.close()


class MockGitHubMcpTests(unittest.TestCase):
    def test_stdio_mock_github_tools_and_audit(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            audit_log = Path(td) / "gh_audit.jsonl"
            proc = subprocess.Popen(
                [
                    sys.executable,
                    str(SCRIPT_DIR / "mock_github_mcp.py"),
                    "--audit-log",
                    str(audit_log),
                ],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            try:
                init = _stdio_rpc(
                    proc,
                    {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
                )
                self.assertEqual(
                    init["result"]["serverInfo"]["name"], "mock-github-mcp"
                )

                r_issues = _stdio_rpc(
                    proc,
                    {
                        "jsonrpc": "2.0",
                        "id": 2,
                        "method": "tools/call",
                        "params": {
                            "name": "list_issues",
                            "arguments": {"state": "open", "label": "P0"},
                        },
                    },
                )
                data = json.loads(r_issues["result"]["content"][0]["text"])
                expected = expected_b1_triage()
                self.assertEqual(
                    sorted(i["number"] for i in data["issues"]),
                    expected["open_p0_issues"],
                )

                r_missing = _stdio_rpc(
                    proc,
                    {
                        "jsonrpc": "2.0",
                        "id": 3,
                        "method": "tools/call",
                        "params": {
                            "name": "get_pr_files",
                            "arguments": {"number": 99999},
                        },
                    },
                )
                self.assertTrue(r_missing["result"]["isError"])

                audit = [
                    json.loads(line)
                    for line in audit_log.read_text().splitlines()
                    if line
                ]
                self.assertEqual(len(audit), 2)
            finally:
                if proc.stdin:
                    proc.stdin.close()
                proc.terminate()
                proc.wait(timeout=5)
                if proc.stdout:
                    proc.stdout.close()
                if proc.stderr:
                    proc.stderr.close()


class RunnerMetricsTests(unittest.TestCase):
    def test_stream_json_parser_and_aggregation(self) -> None:
        wt = Path("/tmp/fake-wt")
        ndjson = "\n".join(
            [
                json.dumps(
                    {
                        "type": "assistant",
                        "message": {
                            "usage": {
                                "input_tokens": 1000,
                                "output_tokens": 200,
                                "cache_read_input_tokens": 5000,
                                "cache_creation_input_tokens": 500,
                            },
                            "content": [
                                {
                                    "type": "tool_use",
                                    "name": "Read",
                                    "input": {"file_path": "/tmp/fake-wt/core/a.py"},
                                },
                                {
                                    "type": "tool_use",
                                    "name": "mcp__fondue__code_mode_exec",
                                    "input": {"code": "1"},
                                },
                            ],
                        },
                    }
                ),
                json.dumps(
                    {
                        "type": "user",
                        "message": {
                            "content": [
                                {"type": "tool_result", "content": '{"blocked": true}'}
                            ]
                        },
                    }
                ),
                json.dumps(
                    {
                        "type": "result",
                        "num_turns": 4,
                        "duration_ms": 12345,
                        "total_cost_usd": 0.1234,
                    }
                ),
            ]
        )
        parsed = parse_claude_stream_json(ndjson, wt, model="opus")
        self.assertEqual(parsed["input_tokens"], 1000)
        self.assertEqual(parsed["output_tokens"], 200)
        self.assertEqual(parsed["cache_read_tokens"], 5000)
        self.assertEqual(parsed["cache_write_tokens"], 500)
        self.assertAlmostEqual(parsed["total_cost_usd"], 0.1234)
        self.assertEqual(parsed["num_turns"], 4)
        self.assertEqual(parsed["tool_call_count"], 2)
        self.assertEqual(parsed["mcp_call_count"], 1)
        self.assertEqual(parsed["code_mode_call_count"], 1)
        self.assertEqual(parsed["guard_block_count"], 1)
        self.assertEqual(parsed["files_read"], ["core/a.py"])

        # Fallback pricing check when total_cost_usd is omitted
        est = estimate_cost_usd(
            "sonnet",
            input_tokens=1_000_000,
            output_tokens=0,
            cache_read_tokens=0,
            cache_write_tokens=0,
        )
        self.assertAlmostEqual(est, 2.0)

        # Navigation Waste % check
        nw = compute_navigation_waste(
            {
                "files": [
                    {"file": "a.py", "file_role": "source", "hop_distance_to_edit": 1},
                    {"file": "b.py", "file_role": "source", "hop_distance_to_edit": 3},
                    {
                        "file": "c.py",
                        "file_role": "source",
                        "hop_distance_to_edit": None,
                    },
                    {
                        "file": "test_a.py",
                        "file_role": "test",
                        "hop_distance_to_edit": None,
                    },
                ]
            }
        )
        self.assertEqual(nw["source_reads"], 3)
        self.assertEqual(nw["wasted_source_reads"], 2)
        self.assertAlmostEqual(nw["navigation_waste_pct"], 66.67)

        records = [
            {
                "task_id": "t1",
                "arm": "vanilla",
                "trial": 1,
                "m3_passed": True,
                "total_cost_usd": 1.0,
                "wall_s": 50.0,
                "num_turns": 8,
                "navigation_waste": nw,
            },
            {
                "task_id": "t1",
                "arm": "fondue",
                "trial": 1,
                "m3_passed": True,
                "total_cost_usd": 0.4,
                "wall_s": 25.0,
                "num_turns": 4,
                "navigation_waste": {
                    "source_reads": 2,
                    "wasted_source_reads": 0,
                    "navigation_waste_pct": 0.0,
                },
            },
        ]
        summary = aggregate_arms(records)
        self.assertAlmostEqual(summary["vanilla"]["cost_per_successful_outcome"], 1.0)
        self.assertAlmostEqual(summary["fondue"]["cost_per_successful_outcome"], 0.4)
        md = render_markdown_report(records, summary)
        self.assertIn("Per-Arm Summary", md)
        self.assertIn("`fondue`", md)

    def test_compact_subsystem_map_and_bash_read_tracking(self) -> None:
        smap = {
            "subsystems": [
                {
                    "module_id": "core/switch_core/migrations/versions",
                    "file_count": 350,
                    "hub_files": ["core/switch_core/migrations/versions/001.py"],
                    "depends_on": ["core/switch_core/db"],
                },
                {
                    "module_id": "core/switch_core/session_activity",
                    "file_count": 42,
                    "hub_files": [
                        "core/switch_core/session_activity/publisher.py",
                        "core/switch_core/session_activity/service.py",
                    ],
                    "depends_on": [f"core/mod_{i}" for i in range(50)],
                },
            ]
        }
        rendered = render_subsystem_map_markdown(smap, max_chars=2600)
        self.assertIn("`core/switch_core/session_activity` (42 files)", rendered)
        self.assertIn("hubs: publisher.py, service.py", rendered)
        self.assertLess(len(rendered), 2600)

        ndjson = "\n".join(
            [
                json.dumps(
                    {
                        "type": "assistant",
                        "message": {
                            "content": [
                                {
                                    "type": "tool_use",
                                    "name": "Bash",
                                    "input": {
                                        "command": "cd core/switch_core; sed -n 1,20p session_activity/publisher.py && fondue index neighbors --repo . --file session_activity/publisher.py --direction both"
                                    },
                                }
                            ]
                        },
                    }
                ),
                json.dumps(
                    {
                        "type": "result",
                        "num_turns": 2,
                        "duration_ms": 1000,
                        "total_cost_usd": 0.05,
                    }
                ),
            ]
        )
        parsed = parse_claude_stream_json(
            ndjson, Path("/tmp/nonexistent-wt"), model="sonnet"
        )
        self.assertIn(
            "core/switch_core/session_activity/publisher.py", parsed["files_read"]
        )
        self.assertEqual(parsed["fondue_cli_call_count"], 1)
        self.assertEqual(parsed["graph_call_count"], 1)
        self.assertIn(
            "core/switch_core/session_activity/publisher.py",
            parsed["graph_files_queried"],
        )

    def test_opencode_config_and_event_parser(self) -> None:
        cfg_raw = build_opencode_config_json(
            {
                "mcpServers": {
                    "fondue": {
                        "command": "python3",
                        "args": ["fondue_mcp_server.py", "--enable-code-mode"],
                    }
                }
            }
        )
        cfg = json.loads(cfg_raw)
        self.assertEqual(cfg["mcp"]["fondue"]["type"], "local")
        self.assertEqual(
            cfg["mcp"]["fondue"]["command"],
            ["python3", "fondue_mcp_server.py", "--enable-code-mode"],
        )
        self.assertTrue(cfg["mcp"]["fondue"]["enabled"])

        ndjson = "\n".join(
            [
                json.dumps(
                    {
                        "type": "step_start",
                        "timestamp": 1000,
                        "part": {"type": "step-start"},
                    }
                ),
                json.dumps(
                    {
                        "type": "tool_use",
                        "timestamp": 1050,
                        "part": {
                            "type": "tool",
                            "tool": "fondue_guard_check",
                            "state": {
                                "input": {"code": "x = 1", "language": "python"},
                                "output": '{"decision": "allow"}',
                            },
                        },
                    }
                ),
                json.dumps(
                    {
                        "type": "tool_use",
                        "timestamp": 1100,
                        "part": {
                            "type": "tool",
                            "tool": "fondue_code_mode_exec",
                            "state": {
                                "input": {"code": "import os; os.system('id')"},
                                "output": '{"blocked": true}',
                            },
                        },
                    }
                ),
                json.dumps(
                    {
                        "type": "tool_use",
                        "timestamp": 1150,
                        "part": {
                            "type": "tool",
                            "tool": "read",
                            "state": {
                                "input": {"filePath": "/tmp/nonexistent-wt/core/a.py"},
                                "output": "",
                            },
                        },
                    }
                ),
                json.dumps(
                    {
                        "type": "tool_use",
                        "timestamp": 1200,
                        "part": {
                            "type": "tool",
                            "tool": "bash",
                            "state": {
                                "input": {"command": "cat core/b.py"},
                                "output": "",
                            },
                        },
                    }
                ),
                json.dumps(
                    {
                        "type": "step_finish",
                        "timestamp": 1500,
                        "part": {
                            "type": "step-finish",
                            "tokens": {
                                "input": 1000,
                                "output": 50,
                                "reasoning": 25,
                                "cache": {"read": 2000, "write": 300},
                            },
                            "cost": 0.0125,
                        },
                    }
                ),
            ]
        )
        parsed = parse_opencode_json(
            ndjson, Path("/tmp/nonexistent-wt"), model="google/gemini-helium"
        )
        self.assertEqual(parsed["num_turns"], 1)
        self.assertEqual(parsed["duration_ms"], 500)
        self.assertEqual(parsed["input_tokens"], 1000)
        self.assertEqual(parsed["output_tokens"], 75)
        self.assertEqual(parsed["cache_read_tokens"], 2000)
        self.assertEqual(parsed["cache_write_tokens"], 300)
        self.assertAlmostEqual(parsed["total_cost_usd"], 0.0125)
        self.assertEqual(parsed["tool_call_count"], 4)
        self.assertEqual(parsed["mcp_call_count"], 2)
        self.assertEqual(parsed["fondue_mcp_call_count"], 2)
        self.assertEqual(parsed["code_mode_call_count"], 1)
        self.assertEqual(parsed["guard_block_count"], 1)
        self.assertEqual(parsed["files_read"], ["core/a.py", "core/b.py"])

    def test_agy_stream_json_parser(self) -> None:
        ndjson = "\n".join(
            [
                json.dumps(
                    {
                        "event": "step_update",
                        "step_update": {
                            "state": "DONE",
                            "step_type": "agent_response",
                            "usage": {
                                "input_tokens": 1000,
                                "output_tokens": 50,
                                "thinking_tokens": 20,
                                "cache_read_tokens": 0,
                                "total_tokens": 1050,
                            },
                        },
                    }
                ),
                json.dumps(
                    {
                        "event": "step_update",
                        "step_update": {
                            "state": "DONE",
                            "step_type": "tool",
                            "tool_name": "call_mcp_tool",
                            "tool_info": {
                                "name": "call_mcp_tool",
                                "parameters": {
                                    "ServerName": "fondue",
                                    "ToolName": "repo_neighbors",
                                    "Arguments": {"file": "core/a.py"},
                                },
                                "output": '{"neighbors": []}',
                            },
                        },
                    }
                ),
                json.dumps(
                    {
                        "event": "step_update",
                        "step_update": {
                            "state": "DONE",
                            "step_type": "tool",
                            "tool_name": "call_mcp_tool",
                            "tool_info": {
                                "name": "call_mcp_tool",
                                "parameters": {
                                    "ServerName": "fondue",
                                    "ToolName": "code_mode_exec",
                                    "Arguments": {"code": "import os; os.system('id')"},
                                },
                                "output": '{"blocked": true}',
                            },
                        },
                    }
                ),
                json.dumps(
                    {
                        "event": "step_update",
                        "step_update": {
                            "state": "DONE",
                            "step_type": "tool",
                            "tool_name": "read_file",
                            "tool_info": {
                                "name": "read_file",
                                "parameters": {"Path": "/tmp/nonexistent-wt/core/a.py"},
                                "output": "ok",
                            },
                        },
                    }
                ),
                json.dumps(
                    {
                        "event": "step_update",
                        "step_update": {
                            "state": "DONE",
                            "step_type": "tool",
                            "tool_name": "run_command",
                            "tool_info": {
                                "name": "run_command",
                                "parameters": {"CommandLine": "cat core/b.py"},
                                "output": "ok",
                            },
                        },
                    }
                ),
                json.dumps(
                    {
                        "event": "result",
                        "result": {
                            "status": "SUCCESS",
                            "duration_seconds": 4.5,
                            "usage": {
                                "input_tokens": 2000,
                                "output_tokens": 100,
                                "thinking_tokens": 40,
                                "cache_read_tokens": 1000,
                                "total_tokens": 2100,
                            },
                        },
                    }
                ),
            ]
        )
        parsed = parse_agy_stream_json(
            ndjson, Path("/tmp/nonexistent-wt"), model="gemini-4-neon-high"
        )
        self.assertEqual(parsed["num_turns"], 1)
        self.assertEqual(parsed["duration_ms"], 4500)
        self.assertEqual(parsed["input_tokens"], 2000)
        self.assertEqual(parsed["output_tokens"], 100)
        self.assertEqual(parsed["cache_read_tokens"], 1000)
        self.assertAlmostEqual(parsed["total_cost_usd"], 0.0078)
        self.assertEqual(parsed["tool_call_count"], 4)
        self.assertEqual(parsed["mcp_call_count"], 2)
        self.assertEqual(parsed["fondue_mcp_call_count"], 2)
        self.assertEqual(parsed["code_mode_call_count"], 1)
        self.assertEqual(parsed["guard_block_count"], 1)
        self.assertEqual(parsed["graph_files_queried"], ["core/a.py"])
        self.assertEqual(parsed["files_read"], ["core/a.py", "core/b.py"])


if __name__ == "__main__":
    unittest.main()
