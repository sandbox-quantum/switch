"""Telling the machines that run agents that an agent's skills changed.

A change to what an agent is delivered (a skill attached or detached, its
content saved, its short name changed) has to do two things: raise the
revisions the agent's machine compares when it asks for its assignment, in
the same transaction as the change, and nudge the machine once that
transaction has committed. The management layer does both and registers
itself here, so the code that changes skills need not import it.
"""

from __future__ import annotations

import hashlib
import logging
import re
import unicodedata
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Literal, Protocol, get_args

from sqlalchemy import event as sa_event
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session, SessionTransaction

from switch_core.skill_limits import get_skill_limits

_PENDING = "switch_skill_delivery_pending"


class SkillsChangeNotifier(Protocol):
    async def agent_skills_changed(
        self, session: AsyncSession, tenant_id: str, agent_ids: list[str]
    ) -> dict[str, int]: ...

    def nudge_controllers(self, tenant_id: str, revisions: dict[str, int]) -> None: ...


_notifier: SkillsChangeNotifier | None = None


def set_skills_change_notifier(notifier: SkillsChangeNotifier | None) -> None:
    """Register the management-layer notifier for skill attachment/edit changes."""
    global _notifier
    _notifier = notifier


async def notify_agent_skills_changed(
    session: AsyncSession, tenant_id: str, agent_ids: list[str]
) -> dict[str, int]:
    """Raise the revisions of ``agent_ids`` and their machines, before commit.

    Returns what to pass to ``nudge_controllers`` once the commit succeeds.
    """
    if _notifier is None or not agent_ids:
        return {}
    return await _notifier.agent_skills_changed(session, tenant_id, agent_ids)


def nudge_controllers(tenant_id: str, revisions: dict[str, int]) -> None:
    """Tell the machines about revisions that have been committed."""
    if _notifier is not None and revisions:
        _notifier.nudge_controllers(tenant_id, revisions)


async def restart_agents_on_commit(
    session: AsyncSession, tenant_id: str, agent_ids: list[str]
) -> None:
    """``notify_agent_skills_changed`` now, and the nudge when ``session``
    commits, for a caller that does not commit itself.

    Nothing is sent if the transaction rolls back.
    """
    revisions = await notify_agent_skills_changed(session, tenant_id, agent_ids)
    if not revisions:
        return
    sync = session.sync_session
    if _PENDING not in sync.info:
        sa_event.listen(sync, "after_commit", _on_commit)
        sa_event.listen(sync, "after_soft_rollback", _on_rollback)
    sync.info.setdefault(_PENDING, []).append((tenant_id, revisions))


def _on_commit(session: Session) -> None:
    # A savepoint's release fires this too; only the outermost commit counts.
    if session.in_nested_transaction():
        return
    pending = session.info.get(_PENDING)
    if not pending:
        return
    session.info[_PENDING] = []
    for tenant_id, revisions in pending:
        nudge_controllers(tenant_id, revisions)


def _on_rollback(session: Session, previous_transaction: SessionTransaction) -> None:
    # Only the whole transaction rolling back cancels the nudge.
    if previous_transaction.parent is None and session.info.get(_PENDING):
        session.info[_PENDING] = []


# ── What an agent is delivered, piece by piece ────────────────────────────────
#
# Each skill reaches a device as one piece: a folder holding `SKILL.md` and its
# files, named by a digest of its contents. A controller that reports
# `skills.pieces` is sent an index of names and digests in its assignment and
# downloads each piece it lacks by digest; an older one keeps the bodies inline.
# The digest and the path rule below are shared with the controller and host
# (agent-providers), pinned by
# `console/packages/agent-providers/src/host/skill-pieces.fixture.json`.

SkillDeliveryStatus = Literal[
    "sent",
    "over_count",
    "own_skill_same_name",
    "room_skill_same_name",
    "owner_cannot_use",
    "device_needs_update",
    "device_previous_version",
    "device_problem",
    "index_only",
]
"""Whether a skill reached an agent, and if not, why (one vocabulary for an
agent's own skills and its room skills)."""

SkillDeviceCode = Literal[
    "too_large",
    "unreadable",
    "fetch_failed",
    "write_failed",
    "check_failed",
    "launcher_outdated",
    "host_outdated",
]
"""Why a device couldn't load a skill (`device_problem`, `device_needs_update`)."""

SKILL_PIECE_MAIN_FILE = "SKILL.md"
_PIECE_DIGEST_TAG = b"switch-skill-piece/1\0"
_UNSAFE_PATH_CHARS = frozenset('<>:"|?*\\\x00\x7f\u00a0\u2028\u2029\u3164')
_WINDOWS_DEVICE_NAME = re.compile(
    r"^(?:con|prn|aux|nul|com[1-9\u00b9\u00b2\u00b3]|lpt[1-9\u00b9\u00b2\u00b3])(?:\..*)?$",
    re.IGNORECASE | re.DOTALL,
)

_logger = logging.getLogger(__name__)


def is_safe_piece_path(path: str) -> bool:
    """Whether a device writes the file at ``path`` into a skill's folder.

    The same rule as agent-providers' `isSafeSkillFilePath`, which skips any
    other path: a digest that counted such a file could never match the
    folder written. Stored skills pass stricter checks (`skill_validation`),
    so this only drops files an older rule let in.
    """
    if not path or path.startswith("/") or path.endswith("/"):
        return False
    for char in path:
        if char in _UNSAFE_PATH_CHARS or unicodedata.category(char) in ("Cc", "Cf"):
            return False
    segments = path.split("/")
    for segment in segments:
        if (
            not segment
            or segment in (".", "..")
            or segment.endswith((".", " "))
            or _WINDOWS_DEVICE_NAME.match(segment)
        ):
            return False
    return segments[0].lower() != SKILL_PIECE_MAIN_FILE.lower()


def piece_files(skill: dict[str, Any]) -> dict[str, bytes]:
    """A wire skill (`{name, content, files?}`) as the files of its folder,
    ``SKILL.md`` included, encoded as a device writes them. Raises
    `UnicodeEncodeError` for text a device couldn't write as UTF-8."""
    files = {SKILL_PIECE_MAIN_FILE: str(skill.get("content") or "").encode("utf-8")}
    for path, text in (skill.get("files") or {}).items():
        if is_safe_piece_path(path):
            files[path] = str(text).encode("utf-8")
    return files


def piece_digest(name: str, files: dict[str, bytes]) -> str:
    """The digest a piece is named and checked by: SHA-256 over the skill's
    name, then each file sorted by its UTF-8 path, as path, length and bytes,
    NUL-separated. File modes are not part of it."""
    hasher = hashlib.sha256(_PIECE_DIGEST_TAG)
    hasher.update(name.encode("utf-8") + b"\0")
    for path, data in sorted(files.items(), key=lambda item: item[0].encode("utf-8")):
        hasher.update(path.encode("utf-8") + b"\0" + str(len(data)).encode() + b"\0")
        hasher.update(data)
    return hasher.hexdigest()


@dataclass(frozen=True, slots=True)
class OwnSkills:
    """An agent's own skills as delivered, and every candidate's status."""

    delivered: list[dict[str, Any]]
    statuses: dict[str, SkillDeliveryStatus]


UNAVAILABLE = "unavailable"
"""Marks an attached skill whose stored files can't be read now
(`unavailable_skill`): it keeps its place, under the skill limit too, but is
no piece and is never sent inline."""


def unavailable_skill(name: str) -> dict[str, Any]:
    """The place of an attached skill that can't be read now."""
    return {"name": name, UNAVAILABLE: True}


def is_unavailable(skill: dict[str, Any]) -> bool:
    return skill.get(UNAVAILABLE) is True


def _clean_wire_skill(skill: dict[str, Any]) -> dict[str, Any]:
    """Normalize a wire skill entry, omitting `files` when None or empty."""
    if is_unavailable(skill):
        return unavailable_skill(str(skill.get("name") or ""))
    files = skill.get("files")
    cleaned: dict[str, Any] = {
        "name": str(skill.get("name") or ""),
        "content": str(skill.get("content") or ""),
    }
    if isinstance(files, dict) and files:
        cleaned["files"] = dict(files)
    return cleaned


def resolve_own_skills(
    base_skills: list[dict[str, Any]],
    attached_skills: list[dict[str, Any]] | None,
    *,
    log: bool = True,
) -> OwnSkills:
    """An agent's own skills: its definition's (template and system) skills
    first, then its attached Library skills, deduped by name, the attached
    ones capped at `max_skills_per_agent`. A skill left out for the cap is
    `over_count`; one whose name is already taken isn't listed (attaching
    refuses that, so only a stale definition can have one)."""
    delivered: list[dict[str, Any]] = []
    statuses: dict[str, SkillDeliveryStatus] = {}
    for skill in base_skills:
        name = str(skill.get("name") or "")
        if not name or name in statuses:
            continue
        statuses[name] = "sent"
        delivered.append(_clean_wire_skill(skill))
    max_skills = get_skill_limits().max_skills_per_agent
    for skill in attached_skills or []:
        name = str(skill.get("name") or "")
        if not name or name in statuses:
            continue
        if len(delivered) >= max_skills:
            if log:
                _logger.warning(
                    "Dropping attached skill %r: agent already at max_skills_per_agent (%d)",
                    name,
                    max_skills,
                )
            statuses[name] = "over_count"
            continue
        statuses[name] = "sent"
        delivered.append(_clean_wire_skill(skill))
    return OwnSkills(delivered=delivered, statuses=statuses)


@dataclass(frozen=True, slots=True)
class SkillPiece:
    """One delivered skill as a device stores it."""

    name: str
    digest: str
    files: dict[str, bytes]

    @property
    def size(self) -> int:
        return sum(len(data) for data in self.files.values())


def skill_pieces(delivered: list[dict[str, Any]]) -> list[SkillPiece]:
    """The pieces of ``delivered``, in order. A skill whose text a device
    couldn't write is logged and left out, as an unrenderable one is, and one
    that can't be read now (`unavailable_skill`) is no piece."""
    pieces: list[SkillPiece] = []
    for skill in delivered:
        if is_unavailable(skill):
            continue
        name = str(skill.get("name") or "")
        try:
            files = piece_files(skill)
            digest = piece_digest(name, files)
        except UnicodeEncodeError:
            _logger.warning(
                "Leaving out skill %r: its name or text is not valid UTF-8", name
            )
            continue
        pieces.append(SkillPiece(name=name, digest=digest, files=files))
    return pieces


def unavailable_digest(name: str) -> str:
    """The digest an index names a skill by whose stored files can't be read
    now: one no piece has. Fetching it is a retryable 503 (the files can't be
    read, as for any piece of the set), so the controller keeps the version it
    has and reports `fetch_failed`."""
    return hashlib.sha256(b"switch-skill-unavailable/1\0" + name.encode()).hexdigest()


def build_skill_index(
    pieces: list[SkillPiece],
    *,
    unavailable: Sequence[str] = (),
    rooms: Mapping[str, Sequence[SkillPiece]] | None = None,
) -> dict[str, Any]:
    """The index a `skills.pieces` controller gets in place of skill bodies:
    the pool of pieces (name, digest and raw size, for the controller to cap
    its download) and which of them are the agent's own. CHOO-5124's room
    skills add a `rooms` map of indexes into the same pool, by room id: a
    room skill already in the pool (the same name and digest, in another room
    too) is named by its index there rather than pooled twice. `unavailable`
    names own skills whose files can't be read now, each by
    `unavailable_digest`, unless a piece already has the name. `rooms` is
    left out when there are none."""
    named = {piece.name for piece in pieces}
    entries = [
        {"name": piece.name, "digest": piece.digest, "bytes": piece.size}
        for piece in pieces
    ]
    for name in dict.fromkeys(unavailable):
        if name not in named:
            entries.append(
                {"name": name, "digest": unavailable_digest(name), "bytes": 1}
            )
    index: dict[str, Any] = {"skills": entries, "own": list(range(len(entries)))}
    if rooms:
        at = {(entry["name"], entry["digest"]): i for i, entry in enumerate(entries)}
        room_map: dict[str, list[int]] = {}
        for room_id, room_pieces in rooms.items():
            picked: list[int] = []
            for piece in room_pieces:
                key = (piece.name, piece.digest)
                if key not in at:
                    at[key] = len(entries)
                    entries.append(
                        {
                            "name": piece.name,
                            "digest": piece.digest,
                            "bytes": piece.size,
                        }
                    )
                picked.append(at[key])
            if picked:
                room_map[room_id] = picked
        if room_map:
            index["rooms"] = room_map
    return index


# ── What the agent's Skills list says about each skill ────────────────────────

SkillDeviceNote = Literal[
    "config_too_large",
    "config_too_large_instructions",
    "config_too_large_rooms",
    "config_too_large_skills",
    "skills_retrying",
    "skills_check_failed",
    "skills_unreadable",
    "built_in_not_loaded",
    "built_in_previous_version",
    "built_in_needs_update",
    "built_in_after_restart",
    "controller_outdated",
]
"""What an agent's status says about its skills as a whole (`skills_note`):
its config was too large for its device, with its largest part when the
device said (`config_too_large_instructions`, `_rooms`, `_skills`); its device
couldn't save or list its skills and is trying again (`skills_retrying`), or
couldn't read the index naming them, so it runs without them
(`skills_unreadable`), or couldn't check which it holds, so it keeps its
current setup (`skills_check_failed`); one
of its built-in skills (its template's, which no Skills list shows) didn't
load, for a reason Switch retries (`built_in_not_loaded`), still runs its
previous version (`built_in_previous_version`), needs the device updated
(`built_in_needs_update`) or loads once the agent restarts
(`built_in_after_restart`); or its device takes skills only inline and has a
large set (`controller_outdated`)."""

# What an older controller (no `skills.pieces`) can carry inline reliably: past
# this, its config may outgrow the 1 MiB it reads.
INLINE_SKILLS_NOTE_BYTES = 896 * 1024

_NEEDS_UPDATE_CODES = frozenset({"launcher_outdated", "host_outdated"})


@dataclass(frozen=True, slots=True)
class DeviceProblem:
    """One entry of a controller's `skills_problem`: why `names` didn't
    reach the agent, and whether it still runs its previous version of each."""

    code: SkillDeviceCode
    names: tuple[str, ...]
    previous: bool = False


def device_skill_problems(status_entry: dict[str, Any] | None) -> list[DeviceProblem]:
    """The `skills_problem` a controller reported for an agent, keeping only
    codes Core knows and string names: it comes from the device, unchecked."""
    known = set(get_args(SkillDeviceCode))
    raw = (status_entry or {}).get("skills_problem")
    problems: list[DeviceProblem] = []
    for item in raw if isinstance(raw, list) else []:
        if not isinstance(item, dict) or item.get("code") not in known:
            continue
        names = item.get("names")
        problems.append(
            DeviceProblem(
                code=item["code"],
                names=tuple(n for n in names if isinstance(n, str))
                if isinstance(names, list)
                else (),
                previous=item.get("previous") is True,
            )
        )
    return problems


def skill_list_statuses(
    slugs: list[str],
    own: OwnSkills | None,
    problems: list[DeviceProblem],
) -> dict[str, tuple[SkillDeliveryStatus, SkillDeviceCode | None]]:
    """Each listed skill's status and device code: left out for the count
    limit (`over_count`), on its previous version on the device
    (`device_previous_version`), not loaded there (`device_problem`), needing
    the device updated (`device_needs_update`), or `sent`."""
    by_name: dict[str, DeviceProblem] = {}
    for each in problems:
        for name in each.names:
            by_name.setdefault(name, each)
    statuses: dict[str, tuple[SkillDeliveryStatus, SkillDeviceCode | None]] = {}
    for slug in slugs:
        problem = by_name.get(slug)
        if own is not None and own.statuses.get(slug) == "over_count":
            statuses[slug] = ("over_count", None)
        elif problem is None:
            statuses[slug] = ("sent", None)
        elif problem.previous:
            statuses[slug] = ("device_previous_version", problem.code)
        elif problem.code in _NEEDS_UPDATE_CODES:
            statuses[slug] = ("device_needs_update", problem.code)
        else:
            statuses[slug] = ("device_problem", problem.code)
    return statuses


def skill_list_note(
    status_entry: dict[str, Any] | None,
    problems: list[DeviceProblem],
    *,
    built_in: set[str],
    takes_pieces: bool,
    inline_bytes: int,
) -> SkillDeviceNote | None:
    """The one line about the agent's skills as a whole, if any. `built_in` is
    the names of its definition's own skills."""
    entry = status_entry or {}
    if entry.get("reason") == "config_too_large":
        part = entry.get("config_too_large_part")
        notes: dict[str, SkillDeviceNote] = {
            "instructions": "config_too_large_instructions",
            "rooms": "config_too_large_rooms",
            "skills": "config_too_large_skills",
        }
        # From the device: only a name Core knows picks a line.
        return (
            notes.get(part, "config_too_large")
            if isinstance(part, str)
            else "config_too_large"
        )
    if any(not p.names and p.code == "unreadable" for p in problems):
        return "skills_unreadable"
    if any(not p.names and p.code == "check_failed" for p in problems):
        return "skills_check_failed"
    if any(not problem.names for problem in problems):
        return "skills_retrying"
    mine = [p for p in problems if built_in.intersection(p.names)]
    codes = {p.code for p in mine if not p.previous}
    if codes & {"too_large", "launcher_outdated"}:
        return "built_in_needs_update"
    if codes & {"fetch_failed", "write_failed", "unreadable"}:
        return "built_in_not_loaded"
    if "host_outdated" in codes:
        return "built_in_after_restart"
    if any(p.previous for p in mine):
        return "built_in_previous_version"
    if not takes_pieces and inline_bytes > INLINE_SKILLS_NOTE_BYTES:
        return "controller_outdated"
    return None


def definition_skills(definition: dict[str, Any] | None) -> list[dict[str, Any]]:
    """The skills an agent's definition brings with it (its template's)."""
    entries = (definition or {}).get("skills")
    return [e for e in entries or [] if isinstance(e, dict) and e.get("name")]


def definition_skills_bytes(skills: list[dict[str, Any]]) -> int:
    """What a definition's skills take inline: every file's bytes."""
    total = 0
    for skill in skills:
        total += len(str(skill.get("content") or "").encode("utf-8", "replace"))
        files = skill.get("files")
        for body in (files or {}).values() if isinstance(files, dict) else []:
            total += len(str(body).encode("utf-8", "replace"))
    return total
