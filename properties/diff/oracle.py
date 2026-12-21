"""Differential oracle for comparing two Switch server targets (e.g. a
self-check between two instances, or two distinct implementations).

Executes an identical workload of HTTP requests against two isolated targets,
canonicalizes non-deterministic response fields (bijective per-run UUID
normalization, ISO-8601 timestamps, volatile metadata keys), compares status
codes and JSON bodies (plus optional order-independent table snapshots), and
classifies any difference against `properties/divergences.yaml`.
"""

from __future__ import annotations

import json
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
    value: Any,
    *,
    volatile_keys: frozenset[str] = DEFAULT_VOLATILE_KEYS,
    uuid_map: dict[str, str] | None = None,
) -> Any:
    """Normalize non-deterministic fields so semantically identical responses
    from two independent server instances compare equal while preserving
    object-reference identity via bijective UUID numbering (`<UUID_1>`, ...)."""
    if uuid_map is None:
        uuid_map = {}
    if isinstance(value, dict):
        return {
            k: "<VOLATILE>"
            if k in volatile_keys
            else canonicalize_json(v, volatile_keys=volatile_keys, uuid_map=uuid_map)
            for k, v in sorted(value.items())
        }
    if isinstance(value, list):
        return [
            canonicalize_json(v, volatile_keys=volatile_keys, uuid_map=uuid_map)
            for v in value
        ]
    if isinstance(value, str):
        if _UUID_RE.match(value):
            key = value.lower()
            mapped = uuid_map.get(key)
            if mapped is None:
                mapped = f"<UUID_{len(uuid_map) + 1}>"
                uuid_map[key] = mapped
            return mapped
        if _ISO_TS_RE.match(value):
            return "<TIMESTAMP>"
    return value


def _uuid_agnostic_sort_key(
    value: Any, *, volatile_keys: frozenset[str] = DEFAULT_VOLATILE_KEYS
) -> str:
    """Deterministic sort key for table rows that ignores raw UUID values."""

    def _strip(v: Any) -> Any:
        if isinstance(v, dict):
            return {
                k: "<VOLATILE>" if k in volatile_keys else _strip(val)
                for k, val in sorted(v.items())
            }
        if isinstance(v, list):
            return [_strip(item) for item in v]
        if isinstance(v, str):
            if _UUID_RE.match(v):
                return "<UUID>"
            if _ISO_TS_RE.match(v):
                return "<TIMESTAMP>"
        return v

    return json.dumps(_strip(value), sort_keys=True, separators=(",", ":"))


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
    kind: str | None = None  # "status" | "body" | "snapshot"
    field: str | None = None

    def matches(
        self,
        method: str,
        path: str,
        *,
        kind: str,
        body_a: Any = None,
        body_b: Any = None,
    ) -> bool:
        if self.method is not None and self.method.upper() != method.upper():
            return False
        if self.path_prefix is not None and not path.startswith(self.path_prefix):
            return False
        if self.kind is not None and self.kind != kind:
            return False
        if self.field is not None:
            if kind != "body" or not (
                isinstance(body_a, dict) and isinstance(body_b, dict)
            ):
                return False
            rest_a = {k: v for k, v in body_a.items() if k != self.field}
            rest_b = {k: v for k, v in body_b.items() if k != self.field}
            if rest_a != rest_b:
                return False
        return (
            self.method is not None
            or self.path_prefix is not None
            or self.kind is not None
            or self.field is not None
        )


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
                kind=match.get("kind"),
                field=match.get("field"),
            )
        )
    return rules


def _parse_body(response: httpx.Response, uuid_map: dict[str, str]) -> Any:
    try:
        return canonicalize_json(response.json(), uuid_map=uuid_map)
    except ValueError:
        return response.text


def _find_matching_rule(
    rules: list[DivergenceRule],
    method: str,
    path: str,
    *,
    kind: str,
    body_a: Any = None,
    body_b: Any = None,
) -> DivergenceRule | None:
    for rule in rules:
        if rule.matches(method, path, kind=kind, body_a=body_a, body_b=body_b):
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
    uuid_map_a: dict[str, str] = {}
    uuid_map_b: dict[str, str] = {}

    for req in workload:
        resp_a = await client_a.request(
            req.method, req.path, json=req.json_body, headers=req.headers
        )
        resp_b = await client_b.request(
            req.method, req.path, json=req.json_body, headers=req.headers
        )

        if resp_a.status_code != resp_b.status_code:
            rule = _find_matching_rule(rules, req.method, req.path, kind="status")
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

        body_a = _parse_body(resp_a, uuid_map_a)
        body_b = _parse_body(resp_b, uuid_map_b)
        if body_a != body_b:
            rule = _find_matching_rule(
                rules,
                req.method,
                req.path,
                kind="body",
                body_a=body_a,
                body_b=body_b,
            )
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
    """Compare canonicalized Postgres table snapshots from two targets,
    independent of row order while preserving cross-row UUID identity."""
    diffs: list[DiffRecord] = []
    uuid_map_a: dict[str, str] = {}
    uuid_map_b: dict[str, str] = {}
    for table in sorted(set(snapshot_a) | set(snapshot_b)):
        ordered_a = sorted(snapshot_a.get(table, []), key=_uuid_agnostic_sort_key)
        ordered_b = sorted(snapshot_b.get(table, []), key=_uuid_agnostic_sort_key)
        rows_a = canonicalize_json(ordered_a, uuid_map=uuid_map_a)
        rows_b = canonicalize_json(ordered_b, uuid_map=uuid_map_b)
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
