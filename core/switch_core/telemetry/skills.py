"""Telemetry reporters for the Library skill lifecycle.

Rule for later work: each reporter in this module has exactly one caller, and
this module is the only place each skill event name is written. When an action
gains a second door (for example, a new agent tool alongside a gateway route),
move its store write and its report into `skills_service.py`; never add a
second caller of a reporter.

Reporters take already-loaded objects and plain values, run no queries, and
register delivery with `emit_after_commit` so nothing is sent on a rollback.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from datetime import datetime
from typing import Literal

from sqlalchemy.ext.asyncio import AsyncSession

from switch_core.db.models import Agent, Skill
from switch_core.skill_validation import is_executable_skill_file
from switch_core.telemetry.ages import age_days
from switch_core.telemetry.service import TelemetryService, emit_after_commit
from switch_core.telemetry.snapshot import normalise_known_agent_type

_SKILL_ORIGINS: Mapping[str, str] = {
    "manual": "manual",
    "zip": "zip",
    "folder": "folder",
    "agent": "agent",
}


def skill_origin(source_kind: str | None) -> str:
    """Normalise `Skill.source_kind` to the closed `origin` set.

    Never passes the raw string through: any value outside the map, including
    None, becomes `other`.
    """
    if source_kind is None:
        return "other"
    return _SKILL_ORIGINS.get(source_kind, "other")


def report_skill_created(
    session: AsyncSession,
    telemetry: TelemetryService | None,
    skill: Skill,
    *,
    file_count: int,
    file_paths: Iterable[str],
) -> None:
    """Report a newly created or imported skill after commit.

    `file_count` is `bundle.file_count` (`SKILL.md` included), matching
    `report_skill_duplicated`; `file_paths` is the companion file paths checked
    for scripts.
    """
    emit_after_commit(
        session,
        telemetry,
        "skill_created",
        {
            "origin": skill_origin(skill.source_kind),
            "file_count": file_count,
            "has_scripts": any(is_executable_skill_file(p) for p in file_paths),
        },
    )


def report_skill_updated(
    session: AsyncSession,
    telemetry: TelemetryService | None,
    skill: Skill,
    *,
    change: Literal["edit", "reimport"],
    updated_by_kind: Literal["user", "agent"],
) -> None:
    """Report an edit or reimport of an existing skill after commit."""
    emit_after_commit(
        session,
        telemetry,
        "skill_updated",
        {
            "change": change,
            "updated_by_kind": updated_by_kind,
            "shared": skill.read_visibility == "public",
        },
    )


def report_skill_deleted(
    session: AsyncSession,
    telemetry: TelemetryService | None,
    *,
    was_shared: bool,
    kept_copy: bool,
    created_at: datetime | None,
    agent_count: int,
) -> None:
    """Report a skill deleted by its owner after commit.

    Takes values captured from the live `Skill` row before `store.delete` so
    nothing is read from a deleted instance.
    """
    emit_after_commit(
        session,
        telemetry,
        "skill_deleted",
        {
            "was_shared": was_shared,
            "kept_copy": kept_copy,
            "agent_count": agent_count,
            "age_days": age_days(created_at),
        },
    )


def report_skill_shared(
    session: AsyncSession,
    telemetry: TelemetryService | None,
    *,
    rejoined_agent_count: int,
) -> None:
    """Report a private skill shared with the workspace after commit."""
    emit_after_commit(
        session,
        telemetry,
        "skill_shared",
        {
            "rejoined_agent_count": rejoined_agent_count,
        },
    )


def report_skill_unshared(
    session: AsyncSession,
    telemetry: TelemetryService | None,
    *,
    kept_copy_count: int,
) -> None:
    """Report a shared skill returned to private after commit."""
    emit_after_commit(
        session,
        telemetry,
        "skill_unshared",
        {
            "kept_copy_count": kept_copy_count,
        },
    )


def report_skill_duplicated(
    session: AsyncSession,
    telemetry: TelemetryService | None,
    source: Skill,
    *,
    owner_id: str,
    file_count: int,
) -> None:
    """Report a skill duplicated into a user's Library after commit."""
    if source.is_kept_copy:
        copied_from = "kept_copy"
    elif source.owner_id == owner_id:
        copied_from = "own"
    else:
        copied_from = "shared"
    emit_after_commit(
        session,
        telemetry,
        "skill_duplicated",
        {
            "copied_from": copied_from,
            "file_count": file_count,
        },
    )


def report_skill_attached(
    session: AsyncSession,
    telemetry: TelemetryService | None,
    *,
    agent: Agent,
    skill: Skill,
    attached_by_kind: Literal["user", "agent"],
) -> None:
    """Report a skill attached to an agent after commit."""
    emit_after_commit(
        session,
        telemetry,
        "skill_attached",
        {
            "agent_ref": agent.id,
            "known_agent_type": normalise_known_agent_type(agent.metadata_),
            "attached_by_kind": attached_by_kind,
            "skill_owner": "self" if skill.owner_id == agent.owner_id else "other",
        },
    )


def report_skill_detached(
    session: AsyncSession,
    telemetry: TelemetryService | None,
    *,
    agent: Agent,
    detached_by_kind: Literal["user", "agent"],
) -> None:
    """Report a skill detached from an agent after commit."""
    emit_after_commit(
        session,
        telemetry,
        "skill_detached",
        {
            "agent_ref": agent.id,
            "known_agent_type": normalise_known_agent_type(agent.metadata_),
            "detached_by_kind": detached_by_kind,
        },
    )


def report_skill_attached_to_room(
    session: AsyncSession,
    telemetry: TelemetryService | None,
    *,
    skill: Skill,
    attached_by: str,
    attached_by_kind: Literal["user", "agent"],
) -> None:
    """Report a skill attached to a room after commit. `attached_by` is the
    person who did it, or whose agent did."""
    emit_after_commit(
        session,
        telemetry,
        "skill_attached_to_room",
        {
            "attached_by_kind": attached_by_kind,
            "skill_owner": "self" if skill.owner_id == attached_by else "other",
        },
    )


def report_skill_detached_from_room(
    session: AsyncSession,
    telemetry: TelemetryService | None,
    *,
    detached_by_kind: Literal["user", "agent"],
) -> None:
    """Report a skill taken off a room after commit."""
    emit_after_commit(
        session,
        telemetry,
        "skill_detached_from_room",
        {"detached_by_kind": detached_by_kind},
    )


def report_skill_removed_by_admin(
    session: AsyncSession,
    telemetry: TelemetryService | None,
    *,
    agent_count: int,
    people_count: int,
    kept_copy_count: int,
    source_deleted: bool,
) -> None:
    """Report a shared skill removed from the workspace by an admin after commit."""
    emit_after_commit(
        session,
        telemetry,
        "skill_removed_by_admin",
        {
            "agent_count": agent_count,
            "people_count": people_count,
            "kept_copy_count": kept_copy_count,
            "source_deleted": source_deleted,
        },
    )


def report_skill_sharing_setting_changed(
    session: AsyncSession,
    telemetry: TelemetryService | None,
    *,
    enabled: bool,
    agent_count: int,
) -> None:
    """Report the workspace's skill-sharing setting changing after commit."""
    emit_after_commit(
        session,
        telemetry,
        "skill_sharing_setting_changed",
        {
            "enabled": enabled,
            "agent_count": agent_count,
        },
    )
