"""Differential oracle for comparing two Switch implementations (e.g. Python vs
Python self-check, or Python vs Rust).

Executes an identical workload of HTTP requests against two isolated targets,
canonicalizes non-deterministic response fields (UUIDs, ISO-8601 timestamps,
volatile metadata keys), compares status codes and JSON bodies (plus optional
table snapshots), and classifies any difference against
`properties/divergences.yaml`.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx
import yaml

_UUID_RE = re.compile(
    r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$",
    re.IGNORECASE,
)
_ISO_TS_RE = re.compile(
    r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2})$"
)
DEFAULT_VOLATILE_KEYS = frozenset(
    {"request_id", "timestamp", "created_at", "updated_at", "occurred_at"}
)


def canonicalize_json(
    value: Any, *, volatile_keys: frozenset[str] = DEFAULT_VOLATILE_KEYS
) -> Any:
    """Normalize non-deterministic fields so semantically identical responses
    from two independent server instances compare equal."""
    if isinstance(value, dict):
        return {
            k: "<VOLATILE>"
            if k in volatile_keys
            else canonicalize_json(v, volatile_keys=volatile_keys)
            for k, v in sorted(value.items())
        }
    if isinstance(value, list):
        return [canonicalize_json(v, volatile_keys=volatile_keys) for v in value]
    if isinstance(value, str):
        if _UUID_RE.match(value):
            return "<UUID>"
        if _ISO_TS_RE.match(value):
            return "<TIMESTAMP>"
    return value


@dataclass(frozen=True)
class WorkloadRequest:
    method: str
    path: str
    json_body: Any = None
    headers: dict[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class DivergenceRule:
    id: str
    area: str
    status: str
    method: str | None = None
    path_prefix: str | None = None

    def matches(self, method: str, path: str) -> bool:
        if self.method is not None and self.method.upper() != method.upper():
            return False
        if self.path_prefix is not None and not path.startswith(self.path_prefix):
            return False
        return self.method is not None or self.path_prefix is not None


@dataclass(frozen=True)
class DiffRecord:
    method: str
    path: str
    kind: str  # "status" | "body" | "snapshot"
    target_a: Any
    target_b: Any
    divergence_id: str | None = None
    divergence_status: str | None = None


@dataclass(frozen=True)
class DifferentialReport:
    total_requests: int
    matched_divergences: list[DiffRecord]
    unexpected_diffs: list[DiffRecord]

    @property
    def ok(self) -> bool:
        return len(self.unexpected_diffs) == 0


def load_divergences(path: Path) -> list[DivergenceRule]:
    """Load divergence matching rules from `properties/divergences.yaml`."""
    if not path.is_file():
        return []
    raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    rules: list[DivergenceRule] = []
    for entry in raw.get("divergences", []) or []:
        match = entry.get("match") or {}
        rules.append(
            DivergenceRule(
                id=str(entry["id"]),
                area=str(entry["area"]),
                status=str(entry["status"]),
                method=match.get("method"),
                path_prefix=match.get("path_prefix"),
            )
        )
    return rules


def _parse_body(response: httpx.Response) -> Any:
    try:
        return canonicalize_json(response.json())
    except ValueError:
        return response.text


def _find_matching_rule(
    rules: list[DivergenceRule], method: str, path: str
) -> DivergenceRule | None:
    for rule in rules:
        if rule.matches(method, path):
            return rule
    return None


async def run_differential(
    client_a: httpx.AsyncClient,
    client_b: httpx.AsyncClient,
    workload: list[WorkloadRequest],
    *,
    divergences: list[DivergenceRule] | None = None,
) -> DifferentialReport:
    """Execute `workload` against `client_a` and `client_b` and classify diffs."""
    rules = divergences or []
    matched: list[DiffRecord] = []
    unexpected: list[DiffRecord] = []

    for req in workload:
        resp_a = await client_a.request(
            req.method, req.path, json=req.json_body, headers=req.headers
        )
        resp_b = await client_b.request(
            req.method, req.path, json=req.json_body, headers=req.headers
        )
        rule = _find_matching_rule(rules, req.method, req.path)

        if resp_a.status_code != resp_b.status_code:
            diff = DiffRecord(
                method=req.method,
                path=req.path,
                kind="status",
                target_a=resp_a.status_code,
                target_b=resp_b.status_code,
                divergence_id=rule.id if rule else None,
                divergence_status=rule.status if rule else None,
            )
            (matched if rule else unexpected).append(diff)
            continue

        body_a = _parse_body(resp_a)
        body_b = _parse_body(resp_b)
        if body_a != body_b:
            diff = DiffRecord(
                method=req.method,
                path=req.path,
                kind="body",
                target_a=body_a,
                target_b=body_b,
                divergence_id=rule.id if rule else None,
                divergence_status=rule.status if rule else None,
            )
            (matched if rule else unexpected).append(diff)

    return DifferentialReport(
        total_requests=len(workload),
        matched_divergences=matched,
        unexpected_diffs=unexpected,
    )


def compare_snapshots(
    snapshot_a: dict[str, list[dict[str, Any]]],
    snapshot_b: dict[str, list[dict[str, Any]]],
) -> list[DiffRecord]:
    """Compare canonicalized Postgres table snapshots from two targets."""
    diffs: list[DiffRecord] = []
    for table in sorted(set(snapshot_a) | set(snapshot_b)):
        rows_a = canonicalize_json(snapshot_a.get(table, []))
        rows_b = canonicalize_json(snapshot_b.get(table, []))
        if rows_a != rows_b:
            diffs.append(
                DiffRecord(
                    method="SNAPSHOT",
                    path=table,
                    kind="snapshot",
                    target_a=rows_a,
                    target_b=rows_b,
                )
            )
    return diffs
