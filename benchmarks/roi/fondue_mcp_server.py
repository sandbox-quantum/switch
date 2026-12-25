#!/usr/bin/env python3
"""Thin standalone stdio JSON-RPC 2.0 MCP server wrapping warm `fondue serve`.

Compatible with Claude Code `--mcp-config` and MCP protocol `2024-11-05` / `2025-03-26`.
All diagnostics go to stderr; stdout carries newline-delimited JSON-RPC messages only.

Tools exposed:
  - repo_subsystem_map
  - repo_neighbors
  - repo_symbols
  - guard_check
  - code_mode_exec (only when --enable-code-mode is passed)
"""

from __future__ import annotations

import argparse
import json
import os
import socket
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Any

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from fondue_client import DEFAULT_FONDUE_BIN, FondueClient  # noqa: E402
from mock_github_mcp import DEFAULT_FIXTURE  # noqa: E402

CODE_MODE_TIMEOUT_S = 10.0
MAX_CODE_MODE_OUTPUT_BYTES = 128 * 1024

# Bootstrap executed in an isolated `python3 -I` child with minimal env.
# The agent's submitted code has ALREADY passed `fondue guard` before this runs.
_CODE_MODE_BOOTSTRAP = r"""
import json
import os
import socket
import sys

_fixture_path = sys.argv[1]
_graph_sock_path = sys.argv[2]
_user_code_path = sys.argv[3]
_output_dir = sys.argv[4]

with open(_fixture_path, "r", encoding="utf-8") as _fh:
    _gh_data = json.load(_fh)

_issues = _gh_data.get("issues", [])
_prs = _gh_data.get("prs", [])
_issues_by_num = {int(i["number"]): i for i in _issues}
_prs_by_num = {int(p["number"]): p for p in _prs}


class _GitHubHelper:
    repo = _gh_data.get("repo", "")

    def list_issues(self, state="all", label=None):
        out = _issues
        if state != "all":
            out = [i for i in out if i["state"] == state]
        if label:
            out = [i for i in out if label in i.get("labels", [])]
        return [dict(i) for i in out]

    def get_issue(self, number):
        return dict(_issues_by_num[int(number)])

    def list_prs(self, state="all"):
        out = _prs
        if state != "all":
            out = [p for p in out if p["state"] == state]
        return [dict(p) for p in out]

    def get_pr(self, number):
        return dict(_prs_by_num[int(number)])

    def get_pr_files(self, number):
        return list(_prs_by_num[int(number)]["changed_files"])

    def get_check_runs(self, number):
        return list(_prs_by_num[int(number)]["check_runs"])

    def get_pr_reviews(self, number):
        return list(_prs_by_num[int(number)]["reviews"])


class _RepoGraphHelper:
    def _rpc(self, method, params):
        if not _graph_sock_path:
            raise RuntimeError("repo_graph bridge is not configured")
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.settimeout(8.0)
        try:
            sock.connect(_graph_sock_path)
            payload = (json.dumps({"method": method, "params": params}) + "\n").encode("utf-8")
            sock.sendall(payload)
            chunks = []
            while True:
                data = sock.recv(65536)
                if not data:
                    break
                chunks.append(data)
                if b"\n" in data:
                    break
            raw = b"".join(chunks).split(b"\n", 1)[0].decode("utf-8")
            resp = json.loads(raw)
            if not resp.get("ok"):
                raise RuntimeError(resp.get("error", "repo_graph error"))
            return resp["result"]
        finally:
            sock.close()

    def neighbors(self, file, direction="both", max_hops=1):
        return self._rpc(
            "neighbors",
            {"file": file, "direction": direction, "max_hops": int(max_hops)},
        )

    def symbols(self, query=None, file=None, kind=None, limit=50):
        return self._rpc(
            "symbols",
            {"query": query, "file": file, "kind": kind, "limit": int(limit)},
        )

    def subsystem_map(self, max_tokens=1000):
        return self._rpc("subsystem_map", {"max_tokens": int(max_tokens)})


def _write_json(filename, obj):
    safe_name = os.path.basename(str(filename))
    if not safe_name.endswith(".json"):
        raise ValueError("write_json only allows .json filenames")
    dest = os.path.join(_output_dir, safe_name)
    with open(dest, "w", encoding="utf-8") as fh:
        json.dump(obj, fh, indent=2, sort_keys=True)
    return dest


with open(_user_code_path, "r", encoding="utf-8") as _cf:
    _source = _cf.read()

_user_ns = {
    "__name__": "__main__",
    "github": _GitHubHelper(),
    "repo_graph": _RepoGraphHelper(),
    "write_json": _write_json,
    "OUTPUT_DIR": _output_dir,
}
exec(compile(_source, "<code_mode>", "exec"), _user_ns)
"""


class _RepoGraphBridge:
    """Ephemeral UNIX-domain socket bridge giving sandboxed Code Mode read-only graph access."""

    def __init__(self, server: FondueMcpServer) -> None:
        self._server = server
        self._tmpdir = tempfile.TemporaryDirectory(prefix="fondue-cm-sock-")
        self.socket_path = str(Path(self._tmpdir.name) / "graph.sock")
        self._sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self._sock.bind(self.socket_path)
        self._sock.listen(8)
        self._sock.settimeout(0.5)
        self._stop = threading.Event()
        self._thread = threading.Thread(
            target=self._serve, daemon=True, name="repo-graph-bridge"
        )
        self._thread.start()

    def _serve(self) -> None:
        while not self._stop.is_set():
            try:
                conn, _ = self._sock.accept()
            except TimeoutError:
                continue
            except OSError:
                break
            threading.Thread(target=self._handle, args=(conn,), daemon=True).start()

    def _handle(self, conn: socket.socket) -> None:
        try:
            conn.settimeout(10.0)
            chunks: list[bytes] = []
            while True:
                data = conn.recv(65536)
                if not data:
                    break
                chunks.append(data)
                if b"\n" in data:
                    break
            raw = b"".join(chunks).split(b"\n", 1)[0].decode("utf-8")
            req = json.loads(raw)
            method = req.get("method")
            params = req.get("params") or {}
            if method == "neighbors":
                result = self._server.repo_neighbors(
                    file=str(params["file"]),
                    direction=str(params.get("direction", "both")),
                    max_hops=int(params.get("max_hops", 1)),
                )
            elif method == "symbols":
                result = self._server.repo_symbols(
                    query=params.get("query"),
                    file=params.get("file"),
                    kind=params.get("kind"),
                    limit=int(params.get("limit", 50)),
                )
            elif method == "subsystem_map":
                result = self._server.repo_subsystem_map(
                    max_tokens=int(params.get("max_tokens", 1000))
                )
            else:
                raise ValueError(f"unsupported bridge method: {method}")
            conn.sendall(
                (json.dumps({"ok": True, "result": result}) + "\n").encode("utf-8")
            )
        except Exception as exc:
            try:
                conn.sendall(
                    (json.dumps({"ok": False, "error": str(exc)}) + "\n").encode(
                        "utf-8"
                    )
                )
            except OSError:
                pass
        finally:
            try:
                conn.close()
            except OSError:
                pass

    def close(self) -> None:
        self._stop.set()
        try:
            self._sock.close()
        except OSError:
            pass
        self._thread.join(timeout=2.0)
        self._tmpdir.cleanup()


def _base_tools(*, enable_code_mode: bool) -> list[dict[str, Any]]:
    tools: list[dict[str, Any]] = [
        {
            "name": "repo_subsystem_map",
            "description": (
                "Return a compact structural map of the repository's top modules, "
                "dependencies, and key files (token-budgeted)."
            ),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "max_tokens": {
                        "type": "integer",
                        "minimum": 100,
                        "maximum": 8000,
                        "default": 1000,
                    }
                },
            },
        },
        {
            "name": "repo_neighbors",
            "description": (
                "Query the incremental repo dependency graph for files imported by or "
                "importing `file` within `max_hops`."
            ),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "file": {
                        "type": "string",
                        "description": "Repo-relative file path.",
                    },
                    "direction": {
                        "type": "string",
                        "enum": ["both", "outgoing", "incoming"],
                        "default": "both",
                    },
                    "max_hops": {
                        "type": "integer",
                        "minimum": 1,
                        "maximum": 6,
                        "default": 1,
                    },
                },
                "required": ["file"],
            },
        },
        {
            "name": "repo_symbols",
            "description": "Search indexed functions, classes, and types by name, file, or kind.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "query": {"type": "string"},
                    "file": {"type": "string"},
                    "kind": {"type": "string"},
                    "limit": {
                        "type": "integer",
                        "minimum": 1,
                        "maximum": 200,
                        "default": 50,
                    },
                },
            },
        },
        {
            "name": "guard_check",
            "description": "Run fondue AST static safety analysis on a code snippet before execution.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "code": {"type": "string"},
                    "language": {
                        "type": "string",
                        "enum": ["python", "javascript", "typescript"],
                        "default": "python",
                    },
                },
                "required": ["code"],
            },
        },
    ]
    if enable_code_mode:
        tools.append(
            {
                "name": "code_mode_exec",
                "description": (
                    "Execute a short read-only Python orchestration script after passing "
                    "fondue AST safety checks (`guard_check`). Pre-bound helpers: `github` "
                    "(list_issues, get_issue, list_prs, get_pr, get_pr_files, get_check_runs, "
                    "get_pr_reviews), `repo_graph` (neighbors, symbols, subsystem_map), and "
                    "`write_json(filename, obj)` (writes into OUTPUT_DIR)."
                ),
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "code": {
                            "type": "string",
                            "description": "Python script to check and execute.",
                        }
                    },
                    "required": ["code"],
                },
            }
        )
    return tools


class FondueMcpServer:
    """Wraps a warm `FondueClient` and exposes MCP tool handlers."""

    def __init__(
        self,
        repo_root: str | Path,
        *,
        fondue_bin: str | Path = DEFAULT_FONDUE_BIN,
        cache_path: str | Path | None = None,
        mock_github_fixture: str | Path | None = None,
        enable_code_mode: bool = False,
        output_dir: str | Path | None = None,
        audit_log: str | Path | None = None,
        rpc_timeout_s: float = 15.0,
        warm_on_start: bool = False,
    ) -> None:
        self.repo_root = Path(repo_root).resolve()
        self.cache_path = Path(cache_path).resolve() if cache_path is not None else None
        self.mock_github_fixture = (
            Path(mock_github_fixture).resolve()
            if mock_github_fixture is not None
            else DEFAULT_FIXTURE.resolve()
        )
        self.enable_code_mode = enable_code_mode
        self.output_dir = (
            Path(output_dir).resolve() if output_dir is not None else self.repo_root
        )
        self.audit_log = Path(audit_log).resolve() if audit_log is not None else None
        self.client = FondueClient(
            fondue_bin=fondue_bin,
            timeout_s=rpc_timeout_s,
            cache_path=self.cache_path,
        )
        self._index_warmed = False
        self._warm_lock = threading.Lock()
        self._bridge: _RepoGraphBridge | None = None
        if warm_on_start:
            self._ensure_index()

    def close(self) -> None:
        if self._bridge is not None:
            self._bridge.close()
            self._bridge = None
        self.client.close()

    def _ensure_index(self) -> None:
        with self._warm_lock:
            if self._index_warmed:
                return
            self.client.index_update(self.repo_root)
            self._index_warmed = True

    def _ensure_bridge(self) -> _RepoGraphBridge:
        if self._bridge is None:
            self._bridge = _RepoGraphBridge(self)
        return self._bridge

    def _append_audit(self, entry: dict[str, Any]) -> None:
        if self.audit_log is None:
            return
        self.audit_log.parent.mkdir(parents=True, exist_ok=True)
        with self.audit_log.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(entry) + "\n")

    def repo_subsystem_map(self, *, max_tokens: int = 1000) -> dict[str, Any]:
        self._ensure_index()
        return self.client.index_subsystem_map(self.repo_root, max_tokens=max_tokens)

    def repo_neighbors(
        self,
        *,
        file: str,
        direction: str = "both",
        max_hops: int = 1,
    ) -> dict[str, Any]:
        self._ensure_index()
        return self.client.index_neighbors(
            self.repo_root,
            file,
            direction=direction,
            max_hops=max_hops,
        )

    def repo_symbols(
        self,
        *,
        query: str | None = None,
        file: str | None = None,
        kind: str | None = None,
        limit: int = 50,
    ) -> dict[str, Any]:
        self._ensure_index()
        return self.client.index_symbols(
            self.repo_root,
            file=file,
            query=query,
            kind=kind,
            limit=limit,
        )

    def guard_check(self, *, code: str, language: str = "python") -> dict[str, Any]:
        return self.client.guard_check(
            code,
            language=language,
            limits={"fail_closed_on_parse_error": True},
        )

    def code_mode_exec(self, *, code: str) -> tuple[dict[str, Any], bool]:
        guard = self.guard_check(code=code, language="python")
        decision = guard.get("decision", "block")
        if decision == "block":
            payload = {
                "blocked": True,
                "decision": decision,
                "ast_risk_flags": guard.get("ast_risk_flags", []),
                "findings": guard.get("findings", []),
                "exit_code": None,
                "stdout": "",
                "stderr": "",
            }
            return payload, True

        self.output_dir.mkdir(parents=True, exist_ok=True)
        # Warm index before starting bridge so the sandboxed call completes quickly.
        self._ensure_index()
        bridge = self._ensure_bridge()

        with tempfile.TemporaryDirectory(prefix="fondue-cm-exec-") as td:
            td_path = Path(td)
            bootstrap_path = td_path / "bootstrap.py"
            user_code_path = td_path / "script.py"
            fixture_copy = td_path / "github_fixture.json"
            bootstrap_path.write_text(_CODE_MODE_BOOTSTRAP, encoding="utf-8")
            user_code_path.write_text(code, encoding="utf-8")
            fixture_copy.write_bytes(self.mock_github_fixture.read_bytes())

            minimal_env = {"PATH": os.defpath, "PYTHONDONTWRITEBYTECODE": "1"}
            try:
                proc = subprocess.run(
                    [
                        sys.executable,
                        "-I",
                        str(bootstrap_path),
                        str(fixture_copy),
                        bridge.socket_path,
                        str(user_code_path),
                        str(self.output_dir),
                    ],
                    cwd=str(td_path),
                    env=minimal_env,
                    capture_output=True,
                    text=True,
                    timeout=CODE_MODE_TIMEOUT_S,
                )
                stdout = proc.stdout[:MAX_CODE_MODE_OUTPUT_BYTES]
                stderr = proc.stderr[:MAX_CODE_MODE_OUTPUT_BYTES]
                exit_code = proc.returncode
                timed_out = False
            except subprocess.TimeoutExpired as exc:
                stdout = (exc.stdout or "")[:MAX_CODE_MODE_OUTPUT_BYTES]
                stderr = (exc.stderr or "")[
                    :MAX_CODE_MODE_OUTPUT_BYTES
                ] + f"\nCode Mode execution timed out after {CODE_MODE_TIMEOUT_S}s"
                exit_code = -1
                timed_out = True

        payload = {
            "blocked": False,
            "decision": decision,
            "ast_risk_flags": guard.get("ast_risk_flags", []),
            "findings": guard.get("findings", []),
            "timed_out": timed_out,
            "exit_code": exit_code,
            "stdout": stdout,
            "stderr": stderr,
        }
        return payload, exit_code != 0

    def handle_tool_call(
        self, name: str, args: dict[str, Any]
    ) -> tuple[dict[str, Any], bool]:
        t0 = time.monotonic()
        is_error = False
        extra_audit: dict[str, Any] = {}
        try:
            if name == "repo_subsystem_map":
                out = self.repo_subsystem_map(
                    max_tokens=int(args.get("max_tokens", 1000))
                )
            elif name == "repo_neighbors":
                out = self.repo_neighbors(
                    file=str(args["file"]),
                    direction=str(args.get("direction", "both")),
                    max_hops=int(args.get("max_hops", 1)),
                )
            elif name == "repo_symbols":
                out = self.repo_symbols(
                    query=args.get("query"),
                    file=args.get("file"),
                    kind=args.get("kind"),
                    limit=int(args.get("limit", 50)),
                )
            elif name == "guard_check":
                out = self.guard_check(
                    code=str(args["code"]),
                    language=str(args.get("language", "python")),
                )
                extra_audit["decision"] = out.get("decision")
                extra_audit["ast_risk_flags"] = out.get("ast_risk_flags", [])
            elif name == "code_mode_exec" and self.enable_code_mode:
                out, is_error = self.code_mode_exec(code=str(args["code"]))
                extra_audit["blocked"] = out.get("blocked", False)
                extra_audit["decision"] = out.get("decision")
                extra_audit["ast_risk_flags"] = out.get("ast_risk_flags", [])
            else:
                raise ValueError(f"unknown tool: {name}")
        except Exception as exc:
            is_error = True
            out = {"error": str(exc)}

        elapsed_ms = round((time.monotonic() - t0) * 1000, 3)
        self._append_audit(
            {
                "server": "fondue-mcp",
                "tool": name,
                "is_error": is_error,
                "elapsed_ms": elapsed_ms,
                **extra_audit,
            }
        )
        return out, is_error


def _write_msg(msg: dict[str, Any]) -> None:
    sys.stdout.write(json.dumps(msg) + "\n")
    sys.stdout.flush()


def run_stdio(server: FondueMcpServer) -> int:
    tools = _base_tools(enable_code_mode=server.enable_code_mode)
    try:
        for line in sys.stdin:
            raw = line.strip()
            if not raw:
                continue
            try:
                req = json.loads(raw)
            except json.JSONDecodeError as exc:
                _write_msg(
                    {
                        "jsonrpc": "2.0",
                        "id": None,
                        "error": {"code": -32700, "message": str(exc)},
                    }
                )
                continue

            req_id = req.get("id")
            method = req.get("method", "")
            params = req.get("params") or {}

            if req_id is None and method.startswith("notifications/"):
                continue

            if method == "initialize":
                proto = params.get("protocolVersion", "2024-11-05")
                _write_msg(
                    {
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "result": {
                            "protocolVersion": proto,
                            "capabilities": {"tools": {}},
                            "serverInfo": {"name": "fondue-mcp", "version": "0.1.0"},
                        },
                    }
                )
            elif method == "ping":
                _write_msg({"jsonrpc": "2.0", "id": req_id, "result": {}})
            elif method == "tools/list":
                _write_msg({"jsonrpc": "2.0", "id": req_id, "result": {"tools": tools}})
            elif method == "tools/call":
                tool_name = str(params.get("name", ""))
                tool_args = params.get("arguments") or {}
                out, is_error = server.handle_tool_call(tool_name, tool_args)
                _write_msg(
                    {
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "result": {
                            "content": [{"type": "text", "text": json.dumps(out)}],
                            "isError": is_error,
                        },
                    }
                )
            else:
                _write_msg(
                    {
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "error": {
                            "code": -32601,
                            "message": f"Method not found: {method}",
                        },
                    }
                )
    finally:
        server.close()
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Standalone stdio MCP server wrapping fondue serve."
    )
    parser.add_argument("--repo-root", type=Path, required=True)
    parser.add_argument("--fondue-bin", type=Path, default=DEFAULT_FONDUE_BIN)
    parser.add_argument("--cache-path", type=Path, default=None)
    parser.add_argument("--mock-github-fixture", type=Path, default=None)
    parser.add_argument("--enable-code-mode", action="store_true")
    parser.add_argument("--output-dir", type=Path, default=None)
    parser.add_argument("--audit-log", type=Path, default=None)
    parser.add_argument("--rpc-timeout-s", type=float, default=15.0)
    args = parser.parse_args()

    server = FondueMcpServer(
        repo_root=args.repo_root,
        fondue_bin=args.fondue_bin,
        cache_path=args.cache_path,
        mock_github_fixture=args.mock_github_fixture,
        enable_code_mode=args.enable_code_mode,
        output_dir=args.output_dir,
        audit_log=args.audit_log,
        rpc_timeout_s=args.rpc_timeout_s,
    )
    return run_stdio(server)


if __name__ == "__main__":
    raise SystemExit(main())
