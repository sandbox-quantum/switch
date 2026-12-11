"""Chunked Switch Trust checking for Library skills.

Skills can be up to 256 KB across ``SKILL.md`` and companion text files, whereas
a single Switch Trust check truncates at 20,000 characters. This module checks
every byte of a skill (metadata + ``SKILL.md`` + companion files) in overlapping
20,000-character windows (500-character overlap) under one deterministic
workspace Trust session ID (``skills:{tenant_id}``) that organization purge also
lists for erasure.

Verdict rules:
- ``blocked`` or ``redacted`` on any chunk -> refuse the save (422 ``trust_blocked``).
- ``errored`` on any chunk -> save with ``trust_status="errored"`` (never ``"clean"``).
- ``alerted`` on any chunk -> save with ``trust_status="alerted"`` and categories.
- All chunks ``ok`` -> save with ``trust_status="clean"``.
- Switch Trust inactive for the workspace -> return ``status=None`` without checks.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core.trust.client import (
    TrustCheckResult,
    TrustClient,
    TrustFinding,
    TrustOutcome,
    check_message,
    record_verdict,
    trust_is_active,
)

SKILL_TRUST_CHUNK_SIZE = 20_000
SKILL_TRUST_CHUNK_OVERLAP = 500
SKILL_TRUST_MAX_CONCURRENCY = 4


def skills_trust_session_id(tenant_id: str) -> str:
    """Deterministic workspace-scoped Switch Trust session ID for skill checks."""
    return f"skills:{tenant_id}"


def chunk_skill_text(
    text: str,
    *,
    chunk_size: int = SKILL_TRUST_CHUNK_SIZE,
    overlap: int = SKILL_TRUST_CHUNK_OVERLAP,
) -> list[str]:
    """Split text into overlapping windows of at most ``chunk_size`` characters."""
    if not text or not text.strip():
        return []
    if len(text) <= chunk_size:
        return [text]
    step = max(1, chunk_size - overlap)
    chunks: list[str] = []
    start = 0
    while start < len(text):
        end = min(len(text), start + chunk_size)
        chunks.append(text[start:end])
        if end >= len(text):
            break
        start += step
    return chunks


@dataclass(frozen=True, slots=True)
class SkillTrustVerdict:
    """Aggregated Switch Trust outcome across all chunks of a skill."""

    status: str | None = None  # "clean" | "alerted" | "errored" | "blocked" | None
    note: str | None = None
    blocked: bool = False
    block_reason: str | None = None


def _categories(results: list[TrustCheckResult], fallback: str) -> str:
    cats = sorted(
        {
            finding.category
            for res in results
            for finding in res.findings
            if finding.category
        }
    )
    return ", ".join(cats) or fallback


async def check_skill_trust(
    client: TrustClient,
    sessions: async_sessionmaker[AsyncSession],
    *,
    tenant_id: str,
    target_id: str,
    slug: str,
    title: str,
    description: str,
    content: str,
    files: dict[str, str],
) -> SkillTrustVerdict:
    """Check a skill's metadata, ``SKILL.md``, and companion files against Switch Trust."""
    if not await trust_is_active(client, tenant_id):
        return SkillTrustVerdict(status=None, note=None, blocked=False)

    session_id = skills_trust_session_id(tenant_id)
    parts: list[tuple[str, str]] = []

    meta_lines = [
        f"slug: {slug}",
        f"title: {title}",
        f"description: {description}",
    ]
    if files:
        meta_lines.append(f"files: {', '.join(sorted(files.keys()))}")
    for chunk in chunk_skill_text("\n".join(meta_lines)):
        parts.append(("metadata", chunk))

    for chunk in chunk_skill_text(content):
        parts.append(("SKILL.md", chunk))

    for path, file_text in sorted(files.items()):
        for chunk in chunk_skill_text(file_text):
            parts.append((path, chunk))

    if not parts:
        return SkillTrustVerdict(status="clean", note=None, blocked=False)

    sem = asyncio.Semaphore(SKILL_TRUST_MAX_CONCURRENCY)

    async def _check_chunk(chunk_text: str) -> TrustCheckResult:
        async with sem:
            return await check_message(
                client,
                sessions,
                tenant_id=tenant_id,
                role="user",
                content=chunk_text,
                room_id=session_id,
                target_type="skill",
                target_id=target_id,
                record_audit=False,
            )

    results = await asyncio.gather(*(_check_chunk(text) for _label, text in parts))

    def _merge_findings(items: list[TrustCheckResult]) -> tuple[TrustFinding, ...]:
        seen: set[tuple[str, str, str | None]] = set()
        merged: list[TrustFinding] = []
        for res in items:
            for f in res.findings:
                key = (f.category, f.detector_name, f.severity)
                if key not in seen:
                    seen.add(key)
                    merged.append(f)
        return tuple(merged)

    blocked_results = [
        (label, res)
        for (label, _), res in zip(parts, results)
        if res.outcome in {"blocked", "redacted"}
    ]
    if blocked_results:
        blocked_only = [res for _, res in blocked_results]
        first = blocked_only[0]
        agg_outcome: TrustOutcome = (
            "blocked"
            if any(res.outcome == "blocked" for res in blocked_only)
            else "redacted"
        )
        await record_verdict(
            sessions,
            TrustCheckResult(
                outcome=agg_outcome,
                policy_id=first.policy_id,
                policy_name=first.policy_name,
                findings=_merge_findings(blocked_only),
            ),
            tenant_id=tenant_id,
            role="user",
            room_id=session_id,
            target_type="skill",
            target_id=target_id,
        )
        blocked_labels = sorted({label for label, _ in blocked_results})
        cats = _categories(blocked_only, "policy violation")
        where = ", ".join(blocked_labels[:3])
        if len(blocked_labels) > 3:
            where = f"{where} and {len(blocked_labels) - 3} more"
        return SkillTrustVerdict(
            status="blocked",
            note=None,
            blocked=True,
            block_reason=(
                "Switch Trust stopped this skill, so nothing was saved. "
                f"{where}: {cats}. Remove it and try again."
            ),
        )

    errored_labels = sorted(
        {label for (label, _), res in zip(parts, results) if res.outcome == "errored"}
    )
    alerted_results = [res for res in results if res.outcome == "alerted"]
    if errored_labels:
        await record_verdict(
            sessions,
            TrustCheckResult(
                outcome="errored",
                policy_id=alerted_results[0].policy_id if alerted_results else None,
                policy_name=alerted_results[0].policy_name if alerted_results else None,
                findings=_merge_findings(alerted_results),
            ),
            tenant_id=tenant_id,
            role="user",
            room_id=session_id,
            target_type="skill",
            target_id=target_id,
        )
        note: str | None = None
        if alerted_results:
            cats = _categories(alerted_results, "policy alert")
            note = f"Switch Trust also flagged it ({cats})."
        return SkillTrustVerdict(
            status="errored",
            note=note,
            blocked=False,
        )

    if alerted_results:
        first_alert = alerted_results[0]
        await record_verdict(
            sessions,
            TrustCheckResult(
                outcome="alerted",
                policy_id=first_alert.policy_id,
                policy_name=first_alert.policy_name,
                findings=_merge_findings(alerted_results),
            ),
            tenant_id=tenant_id,
            role="user",
            room_id=session_id,
            target_type="skill",
            target_id=target_id,
        )
        cats = _categories(alerted_results, "policy alert")
        return SkillTrustVerdict(
            status="alerted",
            note=cats,
            blocked=False,
        )

    return SkillTrustVerdict(status="clean", note=None, blocked=False)
