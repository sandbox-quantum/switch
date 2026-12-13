"""Chunked Switch Trust checking for Library skills on every save."""

from __future__ import annotations

import logging
from dataclasses import dataclass

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core.trust.client import (
    TRUST_MESSAGE_TEXT_LIMIT,
    GuardrailsCheckError,
    NullTrustClient,
    Role,
    TrustCheckResult,
    TrustClient,
    record_verdict,
    trust_is_active,
)

logger = logging.getLogger(__name__)

SKILLS_TRUST_CHUNK_SIZE = TRUST_MESSAGE_TEXT_LIMIT
SKILLS_TRUST_CHUNK_OVERLAP = 500

_skills_trust_client: TrustClient = NullTrustClient()


def set_skills_trust_client(client: TrustClient | None) -> None:
    """Register the server's TrustClient for skill saves."""
    global _skills_trust_client
    _skills_trust_client = client if client is not None else NullTrustClient()


def get_skills_trust_client() -> TrustClient:
    return _skills_trust_client


def skills_trust_session_id(tenant_id: str) -> str:
    """Deterministic workspace-level Trust session id for non-room skill saves."""
    return f"skills:{tenant_id}"


@dataclass(frozen=True, slots=True)
class SkillTrustOutcome:
    status: str | None  # None (inactive) | "clean" | "alerted" | "errored"
    note: str | None = None


class SkillTrustBlockedError(Exception):
    """Raised when Switch Trust blocks or redacts any part of a skill save."""

    def __init__(
        self,
        message: str,
        *,
        file_path: str | None = None,
        reason: str = "Blocked by Switch Trust",
    ) -> None:
        super().__init__(message)
        self.message = message
        self.file_path = file_path
        self.reason = reason


def iter_overlapping_chunks(
    text: str,
    *,
    chunk_size: int = SKILLS_TRUST_CHUNK_SIZE,
    overlap: int = SKILLS_TRUST_CHUNK_OVERLAP,
) -> list[str]:
    """Split ``text`` into overlapping chunks of at most ``chunk_size`` chars."""
    if not text:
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


def _describe_findings(result: TrustCheckResult) -> str:
    parts: list[str] = []
    for f in result.findings:
        label = f.detector_name or f.category
        if label and label not in parts:
            parts.append(label)
    if parts:
        return ", ".join(parts)
    if result.policy_name:
        return f"policy {result.policy_name}"
    return "flagged by Switch Trust"


async def check_skill_bundle_trust(
    *,
    sessions: async_sessionmaker[AsyncSession] | None,
    tenant_id: str,
    slug: str,
    title: str,
    description: str,
    content: str,
    files: dict[str, str] | None,
    client: TrustClient | None = None,
    room_id: str | None = None,
    role: Role = "user",
) -> SkillTrustOutcome:
    """Run Switch Trust over skill metadata, SKILL.md, and all companion files.

    - Any ``blocked`` or ``redacted`` chunk raises ``SkillTrustBlockedError``
      so nothing is written to the database.
    - Any ``errored`` or failed chunk returns ``status="errored"`` (never
      ``"clean"``).
    - Any ``alerted`` chunk (with no errors) returns ``status="alerted"``.
    - When Trust is inactive for the tenant, returns ``status=None``.
    """
    active_client = client if client is not None else _skills_trust_client
    if not await trust_is_active(active_client, tenant_id):
        return SkillTrustOutcome(status=None, note=None)

    session_id = room_id or skills_trust_session_id(tenant_id)
    sorted_files = sorted((files or {}).items())
    metadata_lines = [
        f"slug: {slug}",
        f"title: {title}",
        f"description: {description}",
    ]
    if sorted_files:
        metadata_lines.append("files:")
        metadata_lines.extend(path for path, _ in sorted_files)
    segments: list[tuple[str | None, str]] = [
        (None, "\n".join(metadata_lines)),
        ("SKILL.md", content),
        *((path, text) for path, text in sorted_files),
    ]

    had_errored = False
    alert_notes: list[str] = []

    for file_path, text in segments:
        for chunk in iter_overlapping_chunks(text):
            try:
                result = await active_client.check(
                    tenant_id=tenant_id,
                    role=role,
                    room_id=session_id,
                    content=chunk,
                )
            except GuardrailsCheckError as exc:
                logger.warning(
                    "Switch Trust skill check errored for %s (%s): %s",
                    slug,
                    file_path or "metadata",
                    exc,
                )
                had_errored = True
                continue

            if result.outcome != "ok" and sessions is not None:
                try:
                    await record_verdict(
                        sessions,
                        result,
                        tenant_id=tenant_id,
                        role=role,
                        room_id=session_id,
                        target_type="skill",
                    )
                except Exception:
                    logger.warning(
                        "Failed to record Switch Trust verdict for skill %s",
                        slug,
                        exc_info=True,
                    )

            if result.outcome in {"blocked", "redacted"}:
                reason = _describe_findings(result)
                prefix = f"{file_path}: " if file_path else ""
                raise SkillTrustBlockedError(
                    f"Switch Trust stopped this skill, so nothing was saved. "
                    f"{prefix}{reason}. Remove it and try again.",
                    file_path=file_path,
                    reason=reason,
                )
            if result.outcome == "errored":
                had_errored = True
            elif result.outcome == "alerted":
                note = _describe_findings(result)
                if note not in alert_notes:
                    alert_notes.append(note)

    if had_errored:
        return SkillTrustOutcome(
            status="errored",
            note="Switch Trust couldn't fully check this skill when it was saved.",
        )
    if alert_notes:
        return SkillTrustOutcome(
            status="alerted",
            note="; ".join(alert_notes),
        )
    return SkillTrustOutcome(status="clean", note=None)
