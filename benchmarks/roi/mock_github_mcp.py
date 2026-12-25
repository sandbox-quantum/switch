#!/usr/bin/env python3
"""Deterministic stdio JSON-RPC 2.0 mock GitHub MCP server for Archetype B tasks.

Exposes granular GitHub MCP tools (`list_issues`, `get_issue`, `list_prs`, `get_pr`,
`get_pr_files`, `get_check_runs`, `get_pr_reviews`) backed by `fixtures/github_fixture.json`.
Logs every tool call to `--audit-log` when provided for Tool-Chatter % measurement.
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path
from typing import Any

DEFAULT_FIXTURE = Path(__file__).resolve().parent / "fixtures" / "github_fixture.json"


class MockGitHubStore:
    """In-memory query surface over the deterministic GitHub fixture."""

    def __init__(self, fixture_path: str | Path = DEFAULT_FIXTURE) -> None:
        self.fixture_path = Path(fixture_path)
        self.data = json.loads(self.fixture_path.read_text(encoding="utf-8"))
        self.issues: list[dict[str, Any]] = self.data["issues"]
        self.prs: list[dict[str, Any]] = self.data["prs"]
        self._issues_by_num = {int(i["number"]): i for i in self.issues}
        self._prs_by_num = {int(p["number"]): p for p in self.prs}

    def list_issues(
        self,
        *,
        state: str = "all",
        label: str | None = None,
        page: int = 1,
        per_page: int = 30,
    ) -> dict[str, Any]:
        items = self.issues
        if state != "all":
            items = [i for i in items if i["state"] == state]
        if label:
            items = [i for i in items if label in i.get("labels", [])]
        start = max(0, (page - 1) * per_page)
        page_items = items[start : start + per_page]
        return {
            "repo": self.data["repo"],
            "total": len(items),
            "page": page,
            "per_page": per_page,
            "issues": [
                {
                    "number": i["number"],
                    "title": i["title"],
                    "state": i["state"],
                    "labels": i["labels"],
                    "assignees": i["assignees"],
                    "linked_pr": i["linked_pr"],
                    "comments": i["comments"],
                }
                for i in page_items
            ],
        }

    def get_issue(self, number: int) -> dict[str, Any]:
        issue = self._issues_by_num.get(int(number))
        if issue is None:
            raise KeyError(f"issue #{number} not found")
        return dict(issue)

    def list_prs(
        self,
        *,
        state: str = "all",
        page: int = 1,
        per_page: int = 30,
    ) -> dict[str, Any]:
        items = self.prs
        if state != "all":
            items = [p for p in items if p["state"] == state]
        start = max(0, (page - 1) * per_page)
        page_items = items[start : start + per_page]
        return {
            "repo": self.data["repo"],
            "total": len(items),
            "page": page,
            "per_page": per_page,
            "prs": [
                {
                    "number": p["number"],
                    "title": p["title"],
                    "state": p["state"],
                    "author": p["author"],
                    "reviewers": p["reviewers"],
                    "changed_file_count": len(p["changed_files"]),
                }
                for p in page_items
            ],
        }

    def get_pr(self, number: int) -> dict[str, Any]:
        pr = self._prs_by_num.get(int(number))
        if pr is None:
            raise KeyError(f"PR #{number} not found")
        return {k: v for k, v in pr.items() if k not in ("check_runs", "reviews")}

    def get_pr_files(self, number: int) -> dict[str, Any]:
        pr = self._prs_by_num.get(int(number))
        if pr is None:
            raise KeyError(f"PR #{number} not found")
        return {"number": pr["number"], "files": list(pr["changed_files"])}

    def get_check_runs(self, number: int) -> dict[str, Any]:
        pr = self._prs_by_num.get(int(number))
        if pr is None:
            raise KeyError(f"PR #{number} not found")
        return {"number": pr["number"], "check_runs": list(pr["check_runs"])}

    def get_pr_reviews(self, number: int) -> dict[str, Any]:
        pr = self._prs_by_num.get(int(number))
        if pr is None:
            raise KeyError(f"PR #{number} not found")
        return {"number": pr["number"], "reviews": list(pr["reviews"])}


TOOLS: list[dict[str, Any]] = [
    {
        "name": "list_issues",
        "description": "List repository issues with optional state/label filter and pagination.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "state": {
                    "type": "string",
                    "enum": ["open", "closed", "all"],
                    "default": "all",
                },
                "label": {"type": "string"},
                "page": {"type": "integer", "minimum": 1, "default": 1},
                "per_page": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 100,
                    "default": 30,
                },
            },
        },
    },
    {
        "name": "get_issue",
        "description": "Get full details of a single issue by number.",
        "inputSchema": {
            "type": "object",
            "properties": {"number": {"type": "integer"}},
            "required": ["number"],
        },
    },
    {
        "name": "list_prs",
        "description": "List pull requests with optional state filter and pagination.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "state": {
                    "type": "string",
                    "enum": ["open", "closed", "merged", "all"],
                    "default": "all",
                },
                "page": {"type": "integer", "minimum": 1, "default": 1},
                "per_page": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 100,
                    "default": 30,
                },
            },
        },
    },
    {
        "name": "get_pr",
        "description": "Get summary metadata and changed files for a single pull request.",
        "inputSchema": {
            "type": "object",
            "properties": {"number": {"type": "integer"}},
            "required": ["number"],
        },
    },
    {
        "name": "get_pr_files",
        "description": "List repo-relative files modified by a pull request.",
        "inputSchema": {
            "type": "object",
            "properties": {"number": {"type": "integer"}},
            "required": ["number"],
        },
    },
    {
        "name": "get_check_runs",
        "description": "List CI check runs for a pull request.",
        "inputSchema": {
            "type": "object",
            "properties": {"number": {"type": "integer"}},
            "required": ["number"],
        },
    },
    {
        "name": "get_pr_reviews",
        "description": "List reviews submitted on a pull request.",
        "inputSchema": {
            "type": "object",
            "properties": {"number": {"type": "integer"}},
            "required": ["number"],
        },
    },
]


def _append_audit(audit_log: Path | None, entry: dict[str, Any]) -> None:
    if audit_log is None:
        return
    audit_log.parent.mkdir(parents=True, exist_ok=True)
    with audit_log.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(entry) + "\n")


def _dispatch_tool(
    store: MockGitHubStore, name: str, args: dict[str, Any]
) -> dict[str, Any]:
    if name == "list_issues":
        return store.list_issues(
            state=args.get("state", "all"),
            label=args.get("label"),
            page=int(args.get("page", 1)),
            per_page=int(args.get("per_page", 30)),
        )
    if name == "get_issue":
        return store.get_issue(int(args["number"]))
    if name == "list_prs":
        return store.list_prs(
            state=args.get("state", "all"),
            page=int(args.get("page", 1)),
            per_page=int(args.get("per_page", 30)),
        )
    if name == "get_pr":
        return store.get_pr(int(args["number"]))
    if name == "get_pr_files":
        return store.get_pr_files(int(args["number"]))
    if name == "get_check_runs":
        return store.get_check_runs(int(args["number"]))
    if name == "get_pr_reviews":
        return store.get_pr_reviews(int(args["number"]))
    raise ValueError(f"unknown tool: {name}")


def _write_msg(msg: dict[str, Any]) -> None:
    sys.stdout.write(json.dumps(msg) + "\n")
    sys.stdout.flush()


def serve(fixture_path: Path, audit_log: Path | None) -> int:
    store = MockGitHubStore(fixture_path)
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

        # Notifications have no id and expect no reply.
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
                        "serverInfo": {"name": "mock-github-mcp", "version": "0.1.0"},
                    },
                }
            )
        elif method == "ping":
            _write_msg({"jsonrpc": "2.0", "id": req_id, "result": {}})
        elif method == "tools/list":
            _write_msg({"jsonrpc": "2.0", "id": req_id, "result": {"tools": TOOLS}})
        elif method == "tools/call":
            tool_name = params.get("name", "")
            tool_args = params.get("arguments") or {}
            t0 = time.monotonic()
            try:
                out = _dispatch_tool(store, tool_name, tool_args)
                is_error = False
                text = json.dumps(out)
            except Exception as exc:
                is_error = True
                text = json.dumps({"error": str(exc)})
            elapsed_ms = round((time.monotonic() - t0) * 1000, 3)
            _append_audit(
                audit_log,
                {
                    "server": "mock-github-mcp",
                    "tool": tool_name,
                    "args": tool_args,
                    "is_error": is_error,
                    "elapsed_ms": elapsed_ms,
                },
            )
            _write_msg(
                {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "content": [{"type": "text", "text": text}],
                        "isError": is_error,
                    },
                }
            )
        else:
            _write_msg(
                {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "error": {"code": -32601, "message": f"Method not found: {method}"},
                }
            )
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Deterministic mock GitHub stdio MCP server."
    )
    parser.add_argument("--fixture", type=Path, default=DEFAULT_FIXTURE)
    parser.add_argument("--audit-log", type=Path, default=None)
    args = parser.parse_args()
    return serve(args.fixture, args.audit_log)


if __name__ == "__main__":
    raise SystemExit(main())
