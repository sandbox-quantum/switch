"""Persistence for Library skills, their file manifests, blobs, and agent attachments."""

from __future__ import annotations

import dataclasses
import hashlib
import logging
import mimetypes
import uuid
from collections.abc import Collection, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any, Literal, TypeVar

from sqlalchemy import (
    ColumnElement,
    CursorResult,
    and_,
    delete,
    func,
    or_,
    select,
    update,
)
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from switch_core import piece_digests
from switch_core.db.models import (
    Agent,
    AgentDefinition,
    Room,
    Skill,
    SkillFile,
    SkillRemovalNotice,
    Tenant,
    require_tenant_id,
    room_agents,
    room_user_skills,
)
from switch_core.db.models import (
    agent_user_skills as agent_skills,
)
from switch_core.db.stores.skill_blob_store import SkillBlobStore
from switch_core.piece_digests import PieceDigestKey
from switch_core.room_skills import RoomAttachments, RoomSkill
from switch_core.skill_access import can_read_skill
from switch_core.skill_storage import get_skill_blob_store
from switch_core.skill_validation import (
    frontmatter_for_others,
    is_executable_skill_file,
    log_unrenderable_skill_once,
    render_skill_markdown_cached,
)

logger = logging.getLogger(__name__)
_K = TypeVar("_K")
SKILL_MAIN_PATH = "SKILL.md"
_MAX_SLUG_CHARS = 64
_SLUG_CONSTRAINT = "uq_user_skills_tenant_owner_slug"
# How often a kept copy looks for another short name after losing one to a
# copy made for the same person at the same moment.
_KEPT_COPY_NAME_ATTEMPTS = 5

SkillVisibility = Literal["private", "public"]
# Why a person holds a kept copy: the owner stopped sharing the skill, deleted
# it (or their account), or was removed from the workspace.
KeptReason = Literal["unshared", "deleted", "owner_left"]


class SkillFilesMissingError(ValueError):
    """One or more skill file blobs are missing or corrupt in storage."""


def is_duplicate_slug_error(exc: IntegrityError) -> bool:
    """Whether ``exc`` is one person's two skills taking the same short name."""
    orig = exc.orig
    constraint = getattr(orig, "constraint_name", None)
    if constraint is None:
        diag = getattr(orig, "diag", None)
        constraint = getattr(diag, "constraint_name", None)
    if constraint == _SLUG_CONSTRAINT:
        return True
    return _SLUG_CONSTRAINT in str(orig or exc)


def built_in_skill_names(definition: object) -> set[str]:
    """The names of the skills an agent's definition brings with it (a
    template's own), which no Library skill on that agent may take."""
    entries = definition.get("skills") if isinstance(definition, dict) else None
    return {
        str(entry.get("name"))
        for entry in entries or []
        if isinstance(entry, dict) and entry.get("name")
    }


def bundle_wire(
    bundle: SkillBundle, where: str = "room_skills"
) -> dict[str, Any] | None:
    """A bundle as an agent is sent it (`name`, `content` rendered under the
    skill's name and description, `files` when it has any), or None when its
    SKILL.md can't be rendered, which is logged once per revision."""
    try:
        rendered = render_skill_markdown_cached(
            bundle.skill.slug, bundle.skill.description, bundle.content
        )
    except Exception as exc:
        log_unrenderable_skill_once(
            where, bundle.skill.id, bundle.skill.slug, bundle.skill.updated_at, exc
        )
        return None
    entry: dict[str, Any] = {"name": bundle.skill.slug, "content": rendered}
    if bundle.files:
        entry["files"] = dict(bundle.files)
    return entry


class KeptCopyNotAttachable(Exception):
    """A kept copy stays on the agents that already had it."""

    def __init__(self) -> None:
        super().__init__(
            "This is a copy kept for the agents that already had the skill. "
            "Duplicate it to your Library to use it on another agent."
        )


@dataclass(slots=True)
class SkillBundle:
    """A skill row paired with its decoded ``SKILL.md`` and companion text files."""

    skill: Skill
    content: str
    files: dict[str, str]
    file_count: int


@dataclass(slots=True)
class SkillUsage:
    """How many agents use a skill, split by whether the viewer owns them.

    Other people's agents are only ever counted, never named.
    """

    own_agents: int = 0
    others_agents: int = 0
    others_people: int = 0
    # Rooms the skill is attached to, whoever can see them.
    rooms: int = 0


@dataclass(frozen=True, slots=True)
class RoomAttachment:
    """A skill on a room: who put it there and when."""

    room_id: str
    skill: Skill
    attached_by: str | None
    attached_at: datetime


@dataclass(slots=True)
class KeptCopies:
    """What ``keep_copies_for_others`` did.

    ``copies`` holds the kept copy each other person's agents now use.
    ``restart_agent_ids`` are the agents whose delivered skills changed, which
    is none of them unless a short name had to change or an agent had no owner.
    """

    copies: list[Skill] = field(default_factory=list)
    restart_agent_ids: list[str] = field(default_factory=list)


# How long a person is told that a workspace admin removed a skill they had.
REMOVAL_NOTICE_DAYS = 30


@dataclass(slots=True)
class RemovalTargets:
    """What "Remove from workspace" takes away for one skill id: the skill
    itself while it is shared, and every copy kept of it."""

    source: Skill | None
    kept_copies: list[Skill]
    # Only copies are removed, and the owner still has the skill: they made it
    # private just before. False when it is being removed, or is gone.
    owner_kept: bool
    # The agents that have any of them, with each one's owner (None for an
    # agent nobody owns) and name.
    agents: list[tuple[str, str | None, str]]

    @property
    def source_deleted(self) -> bool:
        return self.source is not None

    @property
    def skills(self) -> list[Skill]:
        return ([self.source] if self.source is not None else []) + self.kept_copies

    @property
    def agents_count(self) -> int:
        return len({agent_id for agent_id, _, _ in self.agents})

    @property
    def people_count(self) -> int:
        return len({owner for _, owner, _ in self.agents if owner is not None})


@dataclass(slots=True)
class Removed:
    """What a removal deleted, for the audit event and the answer."""

    targets: RemovalTargets
    owner_id: str | None
    slug: str
    title: str
    files: list[dict[str, Any]]
    content_sha256: str


def _manifest_sha256(manifest: list[SkillFile]) -> str:
    """`skill_validation.compute_skill_bundle_sha256` from the stored hashes,
    so the content need not be read (or be valid text) to name it."""
    hasher = hashlib.sha256()
    by_path = {entry.path: entry.content_sha256 for entry in manifest}
    hasher.update(f"{SKILL_MAIN_PATH}\0{by_path.pop(SKILL_MAIN_PATH, '')}\n".encode())
    for path, digest in sorted(by_path.items()):
        hasher.update(f"{path}\0{digest}\n".encode())
    return hasher.hexdigest()


def _guess_content_type(path: str) -> str:
    if path.lower().endswith(".md"):
        return "text/markdown; charset=utf-8"
    guessed, _ = mimetypes.guess_type(path)
    if guessed:
        if guessed.startswith("text/") or guessed in {
            "application/json",
            "application/yaml",
            "application/xml",
        }:
            return f"{guessed}; charset=utf-8"
        return guessed
    return "text/plain; charset=utf-8"


def _decode_bundle(
    skill: Skill,
    manifest: list[SkillFile],
    blobs: dict[str, bytes],
) -> SkillBundle:
    content = ""
    extra: dict[str, str] = {}
    for entry in sorted(manifest, key=lambda f: f.path):
        raw = blobs.get(entry.content_sha256)
        if raw is None:
            raise SkillFilesMissingError(
                f"Missing blob for skill {skill.id} file {entry.path!r}"
            )
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise ValueError(
                f"Binary skill file {entry.path!r} is not supported yet"
            ) from exc
        if "\x00" in text:
            raise ValueError(f"Binary skill file {entry.path!r} is not supported yet")
        if entry.path == SKILL_MAIN_PATH:
            content = text
        else:
            extra[entry.path] = text
    return SkillBundle(
        skill=skill,
        content=content,
        files=extra,
        file_count=max(len(manifest), 1),
    )


def _usable_with_sharing_off() -> ColumnElement[bool]:
    """For a query joining ``agent_skills`` to ``Skill`` and ``Agent``: the
    attachments an agent keeps with sharing off, its owner's own skills and
    no kept copy. The SQL twin of `skill_access.can_read_skill`."""
    # NOT DISTINCT, so an agent with no owner is plainly not its skill's
    # owner's, and its negation finds it, rather than both answering NULL.
    return and_(
        Skill.owner_id.is_not_distinct_from(Agent.owner_id),
        Skill.kept_from_skill_id.is_(None),
    )


class SkillStore:
    def __init__(self, blob_store: SkillBlobStore | None = None) -> None:
        self._explicit_blobs: SkillBlobStore | None = blob_store

    @property
    def _blobs(self) -> SkillBlobStore:
        return (
            self._explicit_blobs
            if self._explicit_blobs is not None
            else get_skill_blob_store()
        )

    async def _write_files(
        self,
        session: AsyncSession,
        skill_id: str,
        content: str,
        files: dict[str, str],
    ) -> list[SkillFile]:
        now = datetime.now(UTC)
        all_files: list[tuple[str, bytes]] = [
            (SKILL_MAIN_PATH, content.encode("utf-8")),
            *((path, text.encode("utf-8")) for path, text in sorted(files.items())),
        ]
        stored = await self._blobs.put_blobs(session, [raw for _, raw in all_files])
        manifest: list[SkillFile] = []
        for (path, _raw), (digest, size) in zip(all_files, stored, strict=True):
            row = SkillFile(
                skill_id=skill_id,
                path=path,
                size_bytes=size,
                content_type=_guess_content_type(path),
                content_sha256=digest,
                created_at=now,
                updated_at=now,
            )
            session.add(row)
            manifest.append(row)
        await session.flush()
        return manifest

    async def create_with_files(
        self,
        session: AsyncSession,
        skill: Skill,
        *,
        content: str,
        files: dict[str, str] | None = None,
    ) -> SkillBundle:
        session.add(skill)
        await session.flush()
        extra = dict(files) if files else {}
        manifest = await self._write_files(session, skill.id, content, extra)
        return SkillBundle(
            skill=skill,
            content=content,
            files=extra,
            file_count=len(manifest),
        )

    async def get(
        self, session: AsyncSession, skill_id: str, *, for_update: bool = False
    ) -> Skill | None:
        tenant_id = require_tenant_id()
        stmt = (
            select(Skill)
            .where(Skill.id == skill_id, Skill.tenant_id == tenant_id)
            .execution_options(populate_existing=True)
        )
        if for_update:
            stmt = stmt.with_for_update()
        result = await session.execute(stmt)
        return result.scalar_one_or_none()

    async def get_bundle(
        self, session: AsyncSession, skill_id: str, *, for_update: bool = False
    ) -> SkillBundle | None:
        skill = await self.get(session, skill_id, for_update=for_update)
        if skill is None:
            return None
        return await self.load_bundle(session, skill)

    async def load_bundle(self, session: AsyncSession, skill: Skill) -> SkillBundle:
        """``skill`` with its files, for a caller that already has the row."""
        tenant_id = require_tenant_id()
        manifest_rows = await session.execute(
            select(SkillFile)
            .where(SkillFile.skill_id == skill.id, SkillFile.tenant_id == tenant_id)
            .order_by(SkillFile.path.asc())
        )
        manifest = list(manifest_rows.scalars().all())
        blobs = await self._blobs.get_blobs(
            session, (entry.content_sha256 for entry in manifest)
        )
        return _decode_bundle(skill, manifest, blobs)

    async def get_by_owner_slug(
        self, session: AsyncSession, owner_id: str, slug: str
    ) -> Skill | None:
        tenant_id = require_tenant_id()
        result = await session.execute(
            select(Skill).where(
                Skill.tenant_id == tenant_id,
                Skill.owner_id == owner_id,
                Skill.slug == slug,
            )
        )
        return result.scalar_one_or_none()

    async def sharing_on(self, session: AsyncSession, *, lock: bool = False) -> bool:
        """Whether the bound workspace's "Members can share skills" is on.

        ``lock`` reads it ``FOR SHARE``: a path that attaches or shares takes
        it before any agent or skill lock, so a switch made at the same moment
        either waits for it or is seen by it (the switch updates the row
        first, then picks the agents to re-sync).
        """
        stmt = select(Tenant.members_can_share_skills).where(
            Tenant.id == require_tenant_id()
        )
        if lock:
            stmt = stmt.with_for_update(read=True)
        value = (await session.execute(stmt)).scalar_one_or_none()
        if value is None:
            raise ValueError("The bound workspace does not exist")
        return bool(value)

    async def set_sharing_on(self, session: AsyncSession, on: bool) -> bool:
        """Set the switch. Returns whether the value changed.

        Takes the workspace row ``FOR NO KEY UPDATE`` first, which waits for
        every attach and share holding it ``FOR SHARE`` and keeps new ones out
        until commit, while the ``FOR KEY SHARE`` a foreign-key check takes
        (any insert of a workspace-scoped row) goes on unblocked. The caller
        picks the agents to re-sync only after this, so it sees every
        attachment that got in ahead of it.
        """
        tenant_id = require_tenant_id()
        before = (
            await session.execute(
                select(Tenant.members_can_share_skills)
                .where(Tenant.id == tenant_id)
                .with_for_update(key_share=True)
            )
        ).scalar_one()
        if bool(before) == on:
            return False
        await session.execute(
            update(Tenant)
            .where(Tenant.id == tenant_id)
            .values(members_can_share_skills=on)
        )
        return True

    async def agents_with_hidden_skills(self, session: AsyncSession) -> list[str]:
        """The agents that sharing off takes a skill from: one attached to
        them, or on a room they are in, that their owner doesn't own, or a
        kept copy."""
        tenant_id = require_tenant_id()
        attached = (
            select(agent_skills.c.agent_id)
            .join(Skill, Skill.id == agent_skills.c.skill_id)
            .join(Agent, Agent.id == agent_skills.c.agent_id)
            .where(
                agent_skills.c.tenant_id == tenant_id,
                Skill.tenant_id == tenant_id,
                Agent.tenant_id == tenant_id,
                ~_usable_with_sharing_off(),
            )
        )
        in_rooms = (
            select(room_agents.c.agent_id)
            .join(
                room_user_skills,
                room_user_skills.c.room_id == room_agents.c.room_id,
            )
            .join(Skill, Skill.id == room_user_skills.c.skill_id)
            .join(Agent, Agent.id == room_agents.c.agent_id)
            .where(
                room_agents.c.tenant_id == tenant_id,
                room_user_skills.c.tenant_id == tenant_id,
                Skill.tenant_id == tenant_id,
                Agent.tenant_id == tenant_id,
                ~_usable_with_sharing_off(),
            )
        )
        rows = await session.execute(attached.union(in_rooms))
        return sorted(row[0] for row in rows.all())

    async def list_hidden_shared(
        self, session: AsyncSession, user_id: str
    ) -> list[Skill]:
        """The skills other people share that sharing off hides from
        ``user_id``, for a workspace admin to look at and remove. Never a
        private skill or a kept copy. The caller checks the switch is off and
        the viewer is an admin."""
        result = await session.execute(
            select(Skill)
            .where(
                Skill.tenant_id == require_tenant_id(),
                Skill.kept_from_skill_id.is_(None),
                Skill.read_visibility == "public",
                Skill.owner_id != user_id,
            )
            .order_by(Skill.slug.asc(), Skill.id.asc())
        )
        return list(result.scalars().all())

    async def list_readable(
        self,
        session: AsyncSession,
        user_id: str,
        *,
        include_shared: bool = True,
        include_kept: bool = False,
    ) -> list[Skill]:
        """The Library as ``user_id`` sees it, ordered by short name.

        Their own skills, plus (with ``include_shared``) the skills other
        people in the workspace have shared, plus (with ``include_kept``) the
        copies they keep of skills other people stopped sharing. Kept copies
        are left out unless asked for: nothing that attaches may offer one.
        """
        tenant_id = require_tenant_id()
        mine = Skill.owner_id == user_id
        own = and_(mine, Skill.kept_from_skill_id.is_(None))
        kept = and_(mine, Skill.kept_from_skill_id.is_not(None))
        shared = and_(
            Skill.kept_from_skill_id.is_(None), Skill.read_visibility == "public"
        )
        wanted = [own]
        if include_shared:
            wanted.append(shared)
        if include_kept:
            wanted.append(kept)
        result = await session.execute(
            select(Skill)
            .where(Skill.tenant_id == tenant_id, or_(*wanted))
            .order_by(Skill.slug.asc(), Skill.id.asc())
        )
        return list(result.scalars().all())

    async def set_read_visibility(
        self, session: AsyncSession, skill: Skill, visibility: SkillVisibility
    ) -> None:
        """Share a skill or make it private again. The caller holds its row lock.

        ``updated_at`` means "content last changed", so it is written back
        unchanged: the column's ``onupdate`` would otherwise move it.
        """
        await session.execute(
            update(Skill)
            .where(Skill.id == skill.id, Skill.tenant_id == require_tenant_id())
            .values(read_visibility=visibility, updated_at=Skill.updated_at)
        )
        await session.refresh(skill)

    async def _copy_manifest(
        self,
        session: AsyncSession,
        manifest: list[SkillFile],
        target_skill_id: str,
        *,
        keep_times: bool,
    ) -> None:
        """Give ``target_skill_id`` the same files. No bytes are copied: the
        new rows name the same content-addressed blobs."""
        now = datetime.now(UTC)
        for entry in manifest:
            session.add(
                SkillFile(
                    skill_id=target_skill_id,
                    path=entry.path,
                    size_bytes=entry.size_bytes,
                    content_type=entry.content_type,
                    content_sha256=entry.content_sha256,
                    created_at=entry.created_at if keep_times else now,
                    updated_at=entry.updated_at if keep_times else now,
                )
            )
        await session.flush()

    async def _manifest(self, session: AsyncSession, skill_id: str) -> list[SkillFile]:
        rows = await session.execute(
            select(SkillFile)
            .where(
                SkillFile.skill_id == skill_id,
                SkillFile.tenant_id == require_tenant_id(),
            )
            .order_by(SkillFile.path.asc())
        )
        return list(rows.scalars().all())

    async def has_companion_files(self, session: AsyncSession, skill_id: str) -> bool:
        """Whether ``skill_id`` carries any file beside ``SKILL.md``."""
        return any(
            entry.path != SKILL_MAIN_PATH
            for entry in await self._manifest(session, skill_id)
        )

    async def duplicate(
        self,
        session: AsyncSession,
        source: Skill,
        *,
        owner_id: str,
        slug: str,
        content: str | None = None,
    ) -> SkillBundle:
        """Create a private, editable skill of ``owner_id`` with ``source``'s
        files. The caller holds ``source``'s row lock and picked a free ``slug``.

        ``content`` replaces ``SKILL.md`` when the short name differs from the
        source's, since its ``name:`` line has to say the new one. Every other
        file names the same stored content.

        Nothing ties the new skill to its source: it gets no updates and no
        agent is moved onto it.
        """
        copy = Skill(
            owner_id=owner_id,
            slug=slug,
            title=source.title,
            description=source.description,
        )
        session.add(copy)
        await session.flush()
        manifest = await self._manifest(session, source.id)
        if content is not None:
            manifest = [f for f in manifest if f.path != SKILL_MAIN_PATH]
            await self._write_files(session, copy.id, content, {})
        await self._copy_manifest(session, manifest, copy.id, keep_times=False)
        bundle = await self.get_bundle(session, copy.id)
        if bundle is None:  # pragma: no cover - the row was inserted above
            raise ValueError(f"Skill not found: {copy.id}")
        return bundle

    async def _kept_copy_slug(
        self,
        session: AsyncSession,
        holder_id: str,
        base_slug: str,
        agent_ids: list[str],
        source_skill_id: str,
    ) -> str:
        """The short name a kept copy takes: ``base_slug`` unless its holder
        already has a skill called that, else the next name that is free both
        for the holder and on the agents the copy goes to."""
        tenant_id = require_tenant_id()
        owned = await session.execute(
            select(Skill.slug).where(
                Skill.tenant_id == tenant_id, Skill.owner_id == holder_id
            )
        )
        on_agents = await session.execute(
            select(Skill.slug)
            .join(agent_skills, agent_skills.c.skill_id == Skill.id)
            .where(
                Skill.tenant_id == tenant_id,
                agent_skills.c.tenant_id == tenant_id,
                agent_skills.c.agent_id.in_(agent_ids),
                Skill.id != source_skill_id,
            )
        )
        taken = {row[0] for row in owned.all()} | {row[0] for row in on_agents.all()}
        if base_slug not in taken:
            return base_slug
        n = 2
        while True:
            suffix = f"-{n}"
            candidate = f"{base_slug[: _MAX_SLUG_CHARS - len(suffix)]}{suffix}"
            if candidate not in taken:
                return candidate
            n += 1

    async def _insert_kept_copy(
        self,
        session: AsyncSession,
        source: Skill,
        holder_id: str,
        agent_ids: list[str],
        reason: KeptReason,
        kept_at: datetime,
    ) -> Skill:
        """Insert ``holder_id``'s kept copy of ``source`` under a free short name.

        Two owners can stop sharing skills with the same short name at the same
        moment, and each would pick that name for a person who uses both. The
        row goes in under a savepoint, so the one that loses looks again, now
        seeing the other's copy, and takes the next name instead of failing
        its owner's whole request.
        """
        # Read before any savepoint can roll back and expire the row.
        source_id, owner_id, base_slug = source.id, source.owner_id, source.slug
        title, description, version = (
            source.title,
            source.description,
            source.updated_at,
        )
        for attempt in range(1, _KEPT_COPY_NAME_ATTEMPTS + 1):
            kept = Skill(
                owner_id=holder_id,
                slug=await self._kept_copy_slug(
                    session, holder_id, base_slug, agent_ids, source_id
                ),
                title=title,
                description=description,
                read_visibility="private",
                kept_from_skill_id=source_id,
                kept_from_owner_id=owner_id,
                kept_at=kept_at,
                kept_reason=reason,
                # The copy is the version its source had: later edits by the
                # owner never reach it, and nothing else writes it.
                updated_at=version,
            )
            try:
                async with session.begin_nested():
                    session.add(kept)
                    await session.flush()
            except IntegrityError as exc:
                if attempt == _KEPT_COPY_NAME_ATTEMPTS or not is_duplicate_slug_error(
                    exc
                ):
                    raise
                continue
            return kept
        raise AssertionError("unreachable")  # pragma: no cover

    async def _reusable_kept_copy(
        self,
        session: AsyncSession,
        holder_id: str,
        source: Skill,
        manifest: list[SkillFile],
        reason: KeptReason,
        agent_ids: list[str],
    ) -> Skill | None:
        """A copy ``holder_id`` already kept of ``source`` for the same reason
        and with the very same files, locked so it cannot be cleaned up while
        agents move onto it. A copy kept for another reason is left alone: it
        says why and when its own agents were left with it.

        The copy's short name may differ from ``source``'s (``deploy-2``), and
        one of ``agent_ids`` may have another skill of that name by now. Such a
        copy is passed over, so no agent ends up with two skills of one name.
        """
        tenant_id = require_tenant_id()
        on_agents = await session.execute(
            select(Skill.id, Skill.slug)
            .join(agent_skills, agent_skills.c.skill_id == Skill.id)
            .where(
                Skill.tenant_id == tenant_id,
                agent_skills.c.tenant_id == tenant_id,
                agent_skills.c.agent_id.in_(agent_ids),
                Skill.id != source.id,
            )
        )
        names_on_agents = on_agents.all()
        rows = await session.execute(
            select(Skill)
            .where(
                Skill.tenant_id == tenant_id,
                Skill.owner_id == holder_id,
                Skill.kept_from_skill_id == source.id,
                Skill.kept_reason == reason,
            )
            .order_by(Skill.id.asc())
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        wanted = {(f.path, f.content_sha256) for f in manifest}
        for candidate in rows.scalars().all():
            if candidate.title != source.title:
                continue
            if candidate.description != source.description:
                continue
            if any(
                slug == candidate.slug and skill_id != candidate.id
                for skill_id, slug in names_on_agents
            ):
                continue
            files = await self._manifest(session, candidate.id)
            if {(f.path, f.content_sha256) for f in files} == wanted:
                return candidate
        return None

    async def keep_copies_for_others(
        self, session: AsyncSession, skill: Skill, reason: KeptReason
    ) -> KeptCopies:
        """Give everyone else whose agents use ``skill`` a kept copy of it.

        Call this before a shared skill stops being available to other people:
        when its owner makes it private, deletes it, or leaves. Each other
        person gets a private skill row of their own, marked as kept, whose
        files name the same stored content, and their agents' attachments are
        moved onto it. The bytes and the short name are unchanged, so those
        agents keep running as they were. Afterwards only the owner's own
        agents are still attached to ``skill``.

        The caller holds ``skill``'s row lock, which keeps new attachments out.
        This never locks an agent row: an attachment is moved by updating its
        ``skill_id`` alone, so an attach that holds an agent and waits for this
        skill cannot deadlock with it.
        """
        tenant_id = require_tenant_id()
        result = KeptCopies()
        rows = await session.execute(
            select(agent_skills.c.agent_id, Agent.owner_id)
            .join(Agent, Agent.id == agent_skills.c.agent_id)
            .where(
                agent_skills.c.tenant_id == tenant_id,
                agent_skills.c.skill_id == skill.id,
                Agent.tenant_id == tenant_id,
                Agent.owner_id.is_distinct_from(skill.owner_id),
            )
            .order_by(agent_skills.c.agent_id.asc())
        )
        agents_by_holder: dict[str, list[str]] = {}
        ownerless: list[str] = []
        for agent_id, owner_id in rows.all():
            if owner_id is None:
                ownerless.append(agent_id)
            else:
                agents_by_holder.setdefault(owner_id, []).append(agent_id)

        if ownerless:
            # Nobody could hold a copy for an agent without an owner.
            await self._detach_agents(session, skill.id, ownerless)
            result.restart_agent_ids.extend(ownerless)
        if not agents_by_holder:
            return result

        manifest = await self._manifest(session, skill.id)
        now = datetime.now(UTC)
        # Every copy that might be reused, locked once in id order, before any
        # holder's: the order every other path that locks kept copies takes.
        await session.execute(
            select(Skill.id)
            .where(
                Skill.tenant_id == tenant_id,
                Skill.kept_from_skill_id == skill.id,
                Skill.kept_reason == reason,
                Skill.owner_id.in_(list(agents_by_holder)),
            )
            .order_by(Skill.id.asc())
            .with_for_update()
        )
        for holder_id in sorted(agents_by_holder):
            agent_ids = agents_by_holder[holder_id]
            kept = await self._reusable_kept_copy(
                session, holder_id, skill, manifest, reason, agent_ids
            )
            if kept is None:
                kept = await self._insert_kept_copy(
                    session, skill, holder_id, agent_ids, reason, now
                )
                await self._copy_manifest(session, manifest, kept.id, keep_times=True)
            else:
                # An agent that already uses the copy just drops the live one.
                already = await session.execute(
                    select(agent_skills.c.agent_id).where(
                        agent_skills.c.tenant_id == tenant_id,
                        agent_skills.c.skill_id == kept.id,
                        agent_skills.c.agent_id.in_(agent_ids),
                    )
                )
                duplicates = [row[0] for row in already.all()]
                if duplicates:
                    await self._detach_agents(session, skill.id, duplicates)
                    result.restart_agent_ids.extend(duplicates)
                    agent_ids = [a for a in agent_ids if a not in duplicates]
            moved = await session.execute(
                update(agent_skills)
                .where(
                    agent_skills.c.tenant_id == tenant_id,
                    agent_skills.c.skill_id == skill.id,
                    agent_skills.c.agent_id.in_(agent_ids),
                )
                .values(skill_id=kept.id)
                .returning(agent_skills.c.agent_id)
            )
            moved_ids = [row[0] for row in moved.all()]
            if kept.slug != skill.slug:
                result.restart_agent_ids.extend(moved_ids)
            result.copies.append(kept)
        await session.flush()
        # A copy whose agents were all detached meanwhile has nothing to keep.
        gone = await self.delete_unused_kept_copies(
            session, [copy.id for copy in result.copies]
        )
        result.copies = [copy for copy in result.copies if copy.id not in gone]
        return result

    async def rejoin_kept_copies(
        self, session: AsyncSession, skill: Skill
    ) -> list[str]:
        """Move every agent still holding a kept copy of ``skill`` back onto
        ``skill``, which its owner is sharing again. Returns those agents.

        Only an agent that still holds the copy comes back: one that detached
        it, and a duplicate someone made, are theirs. An agent that has
        another skill of ``skill``'s short name keeps its copy, since one
        agent can't have two. Copies no agent holds any more are deleted.

        The caller holds ``skill``'s row lock; the copies are locked after it,
        in id order, as when they were made. No agent row is locked: an
        attachment moves by updating its ``skill_id``, as it did then.
        """
        tenant_id = require_tenant_id()
        kept_ids = list(
            (
                await session.scalars(
                    select(Skill.id)
                    .where(
                        Skill.tenant_id == tenant_id,
                        Skill.kept_from_skill_id == skill.id,
                    )
                    .order_by(Skill.id.asc())
                    .with_for_update()
                )
            ).all()
        )
        if not kept_ids:
            return []
        holders = (
            await session.execute(
                select(agent_skills.c.agent_id, agent_skills.c.skill_id).where(
                    agent_skills.c.tenant_id == tenant_id,
                    agent_skills.c.skill_id.in_(kept_ids),
                )
            )
        ).all()
        agent_ids = sorted({agent_id for agent_id, _ in holders})
        # What else each agent has under the live skill's short name.
        taken = (
            await session.execute(
                select(agent_skills.c.agent_id, Skill.id)
                .join(Skill, Skill.id == agent_skills.c.skill_id)
                .where(
                    agent_skills.c.tenant_id == tenant_id,
                    agent_skills.c.agent_id.in_(agent_ids),
                    Skill.tenant_id == tenant_id,
                    Skill.slug == skill.slug,
                )
            )
        ).all()
        has_live = {agent_id for agent_id, sid in taken if sid == skill.id}
        clash = {
            agent_id
            for agent_id, sid in taken
            if sid != skill.id and sid not in kept_ids
        }
        definitions = (
            await session.execute(
                select(AgentDefinition.agent_id, AgentDefinition.definition).where(
                    AgentDefinition.tenant_id == tenant_id,
                    AgentDefinition.agent_id.in_(agent_ids),
                )
            )
        ).all()
        for agent_id, definition in definitions:
            if skill.slug in built_in_skill_names(definition):
                clash.add(agent_id)
        moved: list[str] = []
        for agent_id, kept_id in holders:
            if agent_id in clash:
                continue
            where = (
                agent_skills.c.tenant_id == tenant_id,
                agent_skills.c.agent_id == agent_id,
                agent_skills.c.skill_id == kept_id,
            )
            if agent_id in has_live:
                await session.execute(delete(agent_skills).where(*where))
            else:
                await session.execute(
                    update(agent_skills).where(*where).values(skill_id=skill.id)
                )
                has_live.add(agent_id)
            moved.append(agent_id)
        await session.flush()
        await self.delete_unused_kept_copies(session, kept_ids)
        return sorted(set(moved))

    async def stop_sharing_for_owner(
        self, session: AsyncSession, owner_id: str, reason: KeptReason
    ) -> list[str]:
        """Stop sharing everything ``owner_id`` shares, for someone who is
        leaving the workspace or whose account is being deleted.

        Each of their skills is locked, in id order, other people whose agents
        use it keep a copy (``keep_copies_for_others``), and it is made
        private. Their own kept copies of other people's skills are left
        alone. Returns the agents to restart: those in rooms the skills are
        on, and an attached one only when a kept copy had to take another
        short name.
        """
        tenant_id = require_tenant_id()
        rows = await session.execute(
            select(Skill)
            .where(
                Skill.tenant_id == tenant_id,
                Skill.owner_id == owner_id,
                Skill.kept_from_skill_id.is_(None),
            )
            .order_by(Skill.id.asc())
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        restart: list[str] = []
        skills = list(rows.scalars().all())
        # Other people's agents in the rooms these are on lose them.
        restart.extend(await self.agents_in_rooms_with(session, [s.id for s in skills]))
        for skill in skills:
            kept = await self.keep_copies_for_others(session, skill, reason)
            restart.extend(kept.restart_agent_ids)
            if skill.read_visibility != "private":
                await self.set_read_visibility(session, skill, "private")
        return list(dict.fromkeys(restart))

    async def _detach_agents(
        self, session: AsyncSession, skill_id: str, agent_ids: list[str]
    ) -> None:
        await session.execute(
            delete(agent_skills).where(
                agent_skills.c.tenant_id == require_tenant_id(),
                agent_skills.c.skill_id == skill_id,
                agent_skills.c.agent_id.in_(agent_ids),
            )
        )

    async def delete_unused_kept_copies(
        self, session: AsyncSession, skill_ids: Collection[str] | None = None
    ) -> list[str]:
        """Delete kept copies no agent uses any more, and prune their content.

        A kept copy exists only while an agent uses it, so call this after
        anything that removes attachments: a detach, an agent's deletion or
        its transfer. ``skill_ids`` narrows it to those rows; without it every
        kept copy in the workspace is considered. Returns the ids deleted.

        The rows are locked first and checked again afterwards, in a second
        statement, so a copy that gained an agent while this waited is kept.
        """
        tenant_id = require_tenant_id()
        if skill_ids is not None and not skill_ids:
            return []
        in_use = (
            select(agent_skills.c.skill_id)
            .where(
                agent_skills.c.tenant_id == tenant_id,
                agent_skills.c.skill_id == Skill.id,
            )
            .exists()
        )
        unused = select(Skill.id).where(
            Skill.tenant_id == tenant_id,
            Skill.kept_from_skill_id.is_not(None),
            ~in_use,
        )
        if skill_ids is not None:
            unused = unused.where(Skill.id.in_(skill_ids))
        locked = await session.execute(
            unused.order_by(Skill.id.asc()).with_for_update()
        )
        candidates = [row[0] for row in locked.all()]
        if not candidates:
            return []
        still = await session.execute(
            select(Skill.id).where(
                Skill.tenant_id == tenant_id,
                Skill.kept_from_skill_id.is_not(None),
                Skill.id.in_(candidates),
                ~in_use,
            )
        )
        doomed = [row[0] for row in still.all()]
        if not doomed:
            return []
        blob_rows = await session.execute(
            select(SkillFile.content_sha256).where(
                SkillFile.skill_id.in_(doomed), SkillFile.tenant_id == tenant_id
            )
        )
        old_hashes = [row[0] for row in blob_rows.all()]
        await session.execute(
            delete(SkillFile).where(
                SkillFile.skill_id.in_(doomed), SkillFile.tenant_id == tenant_id
            )
        )
        await session.execute(
            delete(Skill).where(Skill.id.in_(doomed), Skill.tenant_id == tenant_id)
        )
        await session.flush()
        await self._blobs.delete_unreferenced_blobs(session, old_hashes)
        return doomed

    async def update_fields(
        self,
        session: AsyncSession,
        skill_id: str,
        *,
        slug: str | None = None,
        title: str | None = None,
        description: str | None = None,
        content: str | None = None,
        files: dict[str, str] | None = None,
        source_kind: str | None = None,
        imported_content_sha256: str | None = None,
        imported_at: datetime | None = None,
        update_source: bool = False,
    ) -> SkillBundle:
        tenant_id = require_tenant_id()
        bundle = await self.get_bundle(session, skill_id, for_update=True)
        if bundle is None:
            raise ValueError(f"Skill not found: {skill_id}")
        skill = bundle.skill
        if slug is not None:
            skill.slug = slug
        if title is not None:
            skill.title = title
        if description is not None:
            skill.description = description
        if update_source:
            skill.source_kind = source_kind
            skill.imported_content_sha256 = imported_content_sha256
            skill.imported_at = imported_at

        next_content = content if content is not None else bundle.content
        next_files = dict(files) if files is not None else dict(bundle.files)

        if content is not None or files is not None:
            old_rows = await session.execute(
                select(SkillFile.content_sha256).where(
                    SkillFile.skill_id == skill.id, SkillFile.tenant_id == tenant_id
                )
            )
            old_hashes = [row[0] for row in old_rows.all()]
            await session.execute(
                delete(SkillFile).where(
                    SkillFile.skill_id == skill.id, SkillFile.tenant_id == tenant_id
                )
            )
            await session.flush()
            manifest = await self._write_files(
                session, skill.id, next_content, next_files
            )
            await self._blobs.delete_unreferenced_blobs(session, old_hashes)
            file_count = len(manifest)
        else:
            file_count = bundle.file_count

        skill.updated_at = datetime.now(UTC)
        await session.flush()
        await session.refresh(skill)
        return SkillBundle(
            skill=skill,
            content=next_content,
            files=next_files,
            file_count=file_count,
        )

    async def delete(self, session: AsyncSession, skill_id: str) -> list[str]:
        """Delete a skill, prune unreferenced blobs, and return the agents to restart.

        Locks the ``user_skills`` row first so concurrent PATCH, re-import,
        attach, and delete transactions acquire locks in the same order and
        cannot deadlock or leave unreferenced blobs behind.

        Other people whose agents use the skill keep a copy of it first
        (``keep_copies_for_others``), so only the owner's own agents lose it.
        The blobs a kept copy names stay: pruning only removes content no
        manifest in the workspace still names.
        """
        tenant_id = require_tenant_id()
        skill = await self.get(session, skill_id, for_update=True)
        if skill is None:
            return []
        kept = await self.keep_copies_for_others(session, skill, "deleted")
        rows = await session.execute(
            select(agent_skills.c.agent_id).where(
                agent_skills.c.skill_id == skill_id,
                agent_skills.c.tenant_id == tenant_id,
            )
        )
        agent_ids = [row[0] for row in rows.all()]
        blob_rows = await session.execute(
            select(SkillFile.content_sha256).where(
                SkillFile.skill_id == skill_id, SkillFile.tenant_id == tenant_id
            )
        )
        old_hashes = [row[0] for row in blob_rows.all()]
        await session.execute(
            delete(agent_skills).where(
                agent_skills.c.skill_id == skill_id,
                agent_skills.c.tenant_id == tenant_id,
            )
        )
        await session.execute(
            delete(SkillFile).where(
                SkillFile.skill_id == skill_id, SkillFile.tenant_id == tenant_id
            )
        )
        await session.execute(
            delete(Skill).where(Skill.id == skill_id, Skill.tenant_id == tenant_id)
        )
        await session.flush()
        await self._blobs.delete_unreferenced_blobs(session, old_hashes)
        return list(dict.fromkeys([*agent_ids, *kept.restart_agent_ids]))

    async def attach_to_agent(
        self, session: AsyncSession, agent_id: str, skill_id: str
    ) -> bool:
        """Attach a skill to an agent. Returns True if newly attached.

        Raises ``KeptCopyNotAttachable`` for a kept copy the agent does not
        already have: a kept copy exists only for the agents it was left on.
        Every way of attaching goes through here, so none can get round it.
        """
        tenant_id = require_tenant_id()
        if await self._is_unattached_kept_copy(session, agent_id, skill_id):
            raise KeptCopyNotAttachable
        stmt = (
            pg_insert(agent_skills)
            .values(
                tenant_id=tenant_id,
                agent_id=agent_id,
                skill_id=skill_id,
            )
            .on_conflict_do_nothing(index_elements=["agent_id", "skill_id"])
        )
        result: CursorResult[object] = await session.execute(stmt)  # type: ignore[assignment]
        await session.flush()
        return (result.rowcount or 0) > 0

    async def is_attached(
        self, session: AsyncSession, agent_id: str, skill_id: str
    ) -> bool:
        """Whether ``skill_id`` is attached to ``agent_id``, read without locks."""
        found = await session.execute(
            select(agent_skills.c.skill_id).where(
                agent_skills.c.tenant_id == require_tenant_id(),
                agent_skills.c.agent_id == agent_id,
                agent_skills.c.skill_id == skill_id,
            )
        )
        return found.first() is not None

    async def _is_unattached_kept_copy(
        self, session: AsyncSession, agent_id: str, skill_id: str
    ) -> bool:
        tenant_id = require_tenant_id()
        attached = (
            select(agent_skills.c.skill_id)
            .where(
                agent_skills.c.tenant_id == tenant_id,
                agent_skills.c.agent_id == agent_id,
                agent_skills.c.skill_id == Skill.id,
            )
            .exists()
        )
        found = await session.execute(
            select(Skill.id).where(
                Skill.tenant_id == tenant_id,
                Skill.id == skill_id,
                Skill.kept_from_skill_id.is_not(None),
                ~attached,
            )
        )
        return found.first() is not None

    async def lock_kept_copies(self, session: AsyncSession, agent_id: str) -> list[str]:
        """Lock the kept copies on ``agent_id``, in id order.

        An attach takes them after the agent and the skill it attaches, before
        checking short names: a share that moves the agent off one of them at
        the same moment then either lands first, and the check sees the live
        skill, or waits for the attach and sees what it added.
        """
        return await self._lock_kept_copies(session, agent_id=agent_id)

    async def _lock_kept_copies(
        self, session: AsyncSession, *, agent_id: str, skill_id: str | None = None
    ) -> list[str]:
        """Lock the kept copies attached to ``agent_id`` (or just ``skill_id``
        if it is one), in id order, and return their ids.

        A kept copy's row is locked before its attachment is removed, the
        order every other path takes them in: an owner who stops sharing at
        the same moment locks the copy and then moves attachments onto it.
        """
        tenant_id = require_tenant_id()
        stmt = (
            select(Skill.id)
            .join(agent_skills, agent_skills.c.skill_id == Skill.id)
            .where(
                agent_skills.c.tenant_id == tenant_id,
                agent_skills.c.agent_id == agent_id,
                Skill.tenant_id == tenant_id,
                Skill.kept_from_skill_id.is_not(None),
            )
        )
        if skill_id is not None:
            stmt = stmt.where(Skill.id == skill_id)
        rows = await session.execute(
            stmt.order_by(Skill.id.asc()).with_for_update(of=Skill)
        )
        return [row[0] for row in rows.all()]

    async def detach_from_agent(
        self, session: AsyncSession, agent_id: str, skill_id: str
    ) -> bool:
        """Detach a skill from an agent. Returns True if it was attached.

        A kept copy exists only while an agent uses it: detaching it from the
        last one deletes it and prunes its content.
        """
        tenant_id = require_tenant_id()
        kept = await self._lock_kept_copies(
            session, agent_id=agent_id, skill_id=skill_id
        )
        result: CursorResult[object] = await session.execute(  # type: ignore[assignment]
            delete(agent_skills).where(
                agent_skills.c.tenant_id == tenant_id,
                agent_skills.c.agent_id == agent_id,
                agent_skills.c.skill_id == skill_id,
            )
        )
        await session.flush()
        await self.delete_unused_kept_copies(session, kept)
        return (result.rowcount or 0) > 0

    async def detach_all_from_agent(self, session: AsyncSession, agent_id: str) -> None:
        """Detach every skill from an agent that is being deleted, with its
        row locked, and delete the kept copies only it used.

        An owner who stops sharing a skill at the same moment may have just
        moved the agent's attachment onto a new kept copy, which the first
        read cannot see. What was detached is therefore taken from the delete
        itself, and any kept copy among it is cleaned up too.
        """
        kept = await self._lock_kept_copies(session, agent_id=agent_id)
        detached = await session.execute(
            delete(agent_skills)
            .where(
                agent_skills.c.tenant_id == require_tenant_id(),
                agent_skills.c.agent_id == agent_id,
            )
            .returning(agent_skills.c.skill_id)
        )
        skill_ids = {*kept, *(row[0] for row in detached.all())}
        await session.flush()
        await self.delete_unused_kept_copies(session, skill_ids)

    async def detach_unreadable_from_agent(
        self, session: AsyncSession, agent_id: str, owner_id: str
    ) -> list[str]:
        """Detach from an agent the skills ``owner_id`` may not use.

        For an agent that changed hands, with its row locked: skills shared
        with the workspace stay on it, while the previous owner's private
        skills and kept copies do not go with it. Returns the ids detached.

        Each attached skill is locked, in id order, before its visibility is
        read. Attachments can still move while this waits on a lock: an owner
        who stops sharing moves them onto a kept copy, and one who shares again
        moves them back onto the live skill and deletes the copy. A move is
        only visible to a statement that starts after it, and a row deleted
        while this waited for it is skipped, so after each locking read a
        plain read of the attachments checks it saw them all. The loop ends
        when the two agree: every skill attached then is locked, and nothing
        can move an attachment off a locked skill or onto this locked agent.
        """
        tenant_id = require_tenant_id()
        while True:
            rows = await session.execute(
                select(Skill)
                .join(agent_skills, agent_skills.c.skill_id == Skill.id)
                .where(
                    agent_skills.c.tenant_id == tenant_id,
                    agent_skills.c.agent_id == agent_id,
                    Skill.tenant_id == tenant_id,
                )
                # Originals before kept copies, as every other path takes
                # them (an attach locks its skill, then the agent's copies).
                .order_by(Skill.kept_from_skill_id.is_not(None), Skill.id.asc())
                .with_for_update(of=Skill)
                .execution_options(populate_existing=True)
            )
            attached = list(rows.scalars())
            now = await session.scalars(
                select(agent_skills.c.skill_id).where(
                    agent_skills.c.tenant_id == tenant_id,
                    agent_skills.c.agent_id == agent_id,
                )
            )
            if set(now.all()) == {skill.id for skill in attached}:
                break
        # By what the new owner may use with sharing on, whatever the switch
        # says now: sharing off hides, it doesn't take anything away.
        dropped = [
            skill
            for skill in attached
            if not can_read_skill(skill, owner_id, sharing_on=True)
        ]
        if not dropped:
            return []
        await session.execute(
            delete(agent_skills).where(
                agent_skills.c.tenant_id == tenant_id,
                agent_skills.c.agent_id == agent_id,
                agent_skills.c.skill_id.in_([skill.id for skill in dropped]),
            )
        )
        await session.flush()
        await self.delete_unused_kept_copies(
            session, [skill.id for skill in dropped if skill.is_kept_copy]
        )
        return [skill.id for skill in dropped]

    async def removal_targets(
        self, session: AsyncSession, skill_id: str, *, lock: bool = False
    ) -> RemovalTargets | None:
        """What removing ``skill_id`` from the workspace would take away, or
        None when there is nothing an admin may remove under that id.

        The skill itself while it is shared, and every copy kept of it,
        whenever made. A skill its owner made private (or deleted) a moment
        ago leaves only its kept copies; the private skill stays its owner's.
        A private skill with no kept copies, and a kept copy's own id, are
        None, so the answer says nothing about private skills. Sharing off
        changes none of this.

        ``lock`` takes the skill's row, then its kept copies' in id order,
        before deciding: the order unshare, delete and edit take them in.
        """
        tenant_id = require_tenant_id()
        source = await self.get(session, skill_id, for_update=lock)
        copies_stmt = (
            select(Skill)
            .where(Skill.tenant_id == tenant_id, Skill.kept_from_skill_id == skill_id)
            .order_by(Skill.id.asc())
        )
        if lock:
            copies_stmt = copies_stmt.with_for_update()
        copies = list(
            (
                await session.execute(
                    copies_stmt.execution_options(populate_existing=True)
                )
            )
            .scalars()
            .all()
        )
        shared = (
            source is not None
            and source.read_visibility == "public"
            and not source.is_kept_copy
        )
        if not shared and not copies:
            return None
        ids = ([skill_id] if shared else []) + [copy.id for copy in copies]
        rows = await session.execute(
            select(Agent.id, Agent.owner_id, Agent.display_name, Agent.name)
            .join(agent_skills, agent_skills.c.agent_id == Agent.id)
            .where(
                agent_skills.c.tenant_id == tenant_id,
                agent_skills.c.skill_id.in_(ids),
                Agent.tenant_id == tenant_id,
            )
            .distinct()
            .order_by(Agent.id.asc())
        )
        return RemovalTargets(
            source=source if shared else None,
            kept_copies=copies,
            owner_kept=source is not None and not shared,
            agents=[
                (agent_id, owner_id, display_name or name)
                for agent_id, owner_id, display_name, name in rows.all()
            ],
        )

    async def remove_from_workspace(
        self, session: AsyncSession, skill_id: str
    ) -> Removed | None:
        """Delete ``skill_id`` and every copy kept of it, take them off every
        agent, and leave each person they came off a notice. None when there
        is nothing to remove (`removal_targets`).

        Unlike `delete`, no copy is kept for anyone: this is a workspace
        admin taking the content out of the workspace. No agent row is
        locked. The caller re-syncs the agents and records the audit event.
        """
        targets = await self.removal_targets(session, skill_id, lock=True)
        if targets is None:
            return None
        tenant_id = require_tenant_id()
        # Named by what was there when the locks were taken: the skill, or
        # its lowest-id kept copy when only copies are left.
        named = targets.source or targets.kept_copies[0]
        owner_id = (
            targets.source.owner_id
            if targets.source is not None
            else named.kept_from_owner_id
        )
        manifest = await self._manifest(session, named.id)
        removed = Removed(
            targets=targets,
            owner_id=owner_id,
            slug=named.slug,
            title=named.title,
            files=[
                {
                    "path": entry.path,
                    "sha256": entry.content_sha256,
                    "size_bytes": entry.size_bytes,
                }
                for entry in manifest
            ],
            content_sha256=_manifest_sha256(manifest),
        )
        await self._leave_removal_notices(session, skill_id, removed)

        ids = [skill.id for skill in targets.skills]
        blob_rows = await session.execute(
            select(SkillFile.content_sha256).where(
                SkillFile.skill_id.in_(ids), SkillFile.tenant_id == tenant_id
            )
        )
        old_hashes = [row[0] for row in blob_rows.all()]
        await session.execute(
            delete(agent_skills).where(
                agent_skills.c.tenant_id == tenant_id,
                agent_skills.c.skill_id.in_(ids),
            )
        )
        await session.execute(
            delete(SkillFile).where(
                SkillFile.skill_id.in_(ids), SkillFile.tenant_id == tenant_id
            )
        )
        await session.execute(
            delete(Skill).where(Skill.id.in_(ids), Skill.tenant_id == tenant_id)
        )
        await session.flush()
        await self._blobs.delete_unreferenced_blobs(session, old_hashes)
        return removed

    async def _leave_removal_notices(
        self, session: AsyncSession, skill_id: str, removed: Removed
    ) -> None:
        """One notice for the owner when their skill went, and one for each
        person it came off an agent of, naming their agents. Notices older
        than `REMOVAL_NOTICE_DAYS` in the workspace go at the same time."""
        tenant_id = require_tenant_id()
        now = datetime.now(UTC)
        agents_by_person: dict[str, list[dict[str, str]]] = {}
        for agent_id, owner, name in removed.targets.agents:
            if owner is not None:
                agents_by_person.setdefault(owner, []).append(
                    {"id": agent_id, "name": name}
                )
        people = dict(agents_by_person)
        owner_id = removed.owner_id
        if removed.targets.source_deleted and owner_id is not None:
            people.setdefault(owner_id, [])
        for user_id, agents in people.items():
            was_owner = removed.targets.source_deleted and user_id == owner_id
            values = {
                "skill_title": removed.title,
                "skill_slug": removed.slug,
                "was_owner": was_owner,
                "agents": agents,
                "removed_at": now,
            }
            await session.execute(
                pg_insert(SkillRemovalNotice)
                .values(
                    id=str(uuid.uuid4()),
                    tenant_id=tenant_id,
                    user_id=user_id,
                    skill_id=skill_id,
                    **values,
                )
                .on_conflict_do_update(
                    constraint="uq_skill_removal_notices_tenant_user_skill",
                    set_=values,
                )
            )
        await session.execute(
            delete(SkillRemovalNotice).where(
                SkillRemovalNotice.tenant_id == tenant_id,
                SkillRemovalNotice.removed_at
                < now - timedelta(days=REMOVAL_NOTICE_DAYS),
            )
        )

    async def removal_notices(
        self, session: AsyncSession, user_id: str
    ) -> list[SkillRemovalNotice]:
        """``user_id``'s notices from the last `REMOVAL_NOTICE_DAYS`, newest first."""
        since = datetime.now(UTC) - timedelta(days=REMOVAL_NOTICE_DAYS)
        result = await session.execute(
            select(SkillRemovalNotice)
            .where(
                SkillRemovalNotice.tenant_id == require_tenant_id(),
                SkillRemovalNotice.user_id == user_id,
                SkillRemovalNotice.removed_at >= since,
            )
            .order_by(SkillRemovalNotice.removed_at.desc(), SkillRemovalNotice.id.asc())
        )
        return list(result.scalars().all())

    async def dismiss_removal_notice(
        self, session: AsyncSession, user_id: str, notice_id: str
    ) -> bool:
        """Delete one of ``user_id``'s notices. False when it isn't theirs."""
        result: CursorResult[object] = await session.execute(  # type: ignore[assignment]
            delete(SkillRemovalNotice).where(
                SkillRemovalNotice.tenant_id == require_tenant_id(),
                SkillRemovalNotice.user_id == user_id,
                SkillRemovalNotice.id == notice_id,
            )
        )
        return (result.rowcount or 0) > 0

    async def list_agent_skills(
        self, session: AsyncSession, agent_id: str, *, sharing_on: bool
    ) -> list[Skill]:
        """Return Library skills attached to an agent (metadata only), ordered by slug.

        With ``sharing_on`` False, only the ones its owner may use with
        sharing off (`skill_access.can_read_skill`). A caller that checks
        limits or short names, or acts on the rows, passes True: what sharing
        off hides is still attached.
        """
        tenant_id = require_tenant_id()
        stmt = (
            select(Skill)
            .join(agent_skills, agent_skills.c.skill_id == Skill.id)
            .where(
                agent_skills.c.tenant_id == tenant_id,
                agent_skills.c.agent_id == agent_id,
                Skill.tenant_id == tenant_id,
            )
            .order_by(Skill.slug.asc())
        )
        if not sharing_on:
            stmt = stmt.join(Agent, Agent.id == agent_skills.c.agent_id).where(
                Agent.tenant_id == tenant_id, _usable_with_sharing_off()
            )
        result = await session.execute(stmt)
        return list(result.scalars().all())

    async def list_bundles_for_agents(
        self,
        session: AsyncSession,
        agent_ids: list[str],
        *,
        sharing_on: bool,
        skip_invalid: bool = True,
        order: dict[str, list[str]] | None = None,
    ) -> dict[str, list[SkillBundle]]:
        """Batch-load Library skill bundles attached to any of ``agent_ids``.

        What agents are delivered: with ``sharing_on`` False, only the skills
        each agent's owner may use with sharing off.

        A skill the agent's owner didn't write (someone else's shared skill,
        or a copy kept of one) comes with its SKILL.md frontmatter cut down to
        ``name`` and ``description``: no other key may change what that agent
        is allowed to do (``frontmatter_for_others``). The owner's own skills
        are delivered as written.

        When ``skip_invalid`` is True (the default, used by controller
        assignments and ``read_skill``), an unreadable or non-text skill is
        logged and skipped so one bad skill cannot stall other skills or other
        agents on the same controller. ``order`` collects, by agent, every
        attached slug, skipped or not, in the order delivered.
        """
        if not agent_ids:
            return {}
        tenant_id = require_tenant_id()
        stmt = (
            select(agent_skills.c.agent_id, Agent.owner_id, Skill)
            .join(Skill, agent_skills.c.skill_id == Skill.id)
            .join(Agent, Agent.id == agent_skills.c.agent_id)
            .where(
                agent_skills.c.tenant_id == tenant_id,
                agent_skills.c.agent_id.in_(agent_ids),
                Skill.tenant_id == tenant_id,
                Agent.tenant_id == tenant_id,
            )
            .order_by(Skill.slug.asc())
        )
        if not sharing_on:
            stmt = stmt.where(_usable_with_sharing_off())
        attached = (await session.execute(stmt)).all()
        if order is not None:
            # Every attached slug, skipped or not, in the order delivered.
            for agent_id, _owner_id, skill in attached:
                order.setdefault(agent_id, []).append(skill.slug)
        grouped: dict[str, list[SkillBundle]] = {}
        for agent_id, bundle in await self._bundles_as_delivered(
            session,
            [(agent_id, owner_id, skill) for agent_id, owner_id, skill in attached],
            skip_invalid=skip_invalid,
        ):
            grouped.setdefault(agent_id, []).append(bundle)
        return grouped

    async def _bundles_as_delivered(
        self,
        session: AsyncSession,
        pairs: Sequence[tuple[_K, str | None, Skill]],
        *,
        skip_invalid: bool,
    ) -> list[tuple[_K, SkillBundle]]:
        """Each ``(key, receiving owner, skill)`` with the skill's bundle as an
        agent of that owner receives it, in the order given: decoded once per
        skill, and with its header cut down for an owner who didn't write it
        (``frontmatter_for_others``). With ``skip_invalid`` an unreadable skill
        is logged and left out rather than raised."""
        if not pairs:
            return []
        tenant_id = require_tenant_id()
        skill_ids = list(dict.fromkeys(skill.id for _, _, skill in pairs))
        manifest_rows = await session.execute(
            select(SkillFile)
            .where(
                SkillFile.tenant_id == tenant_id,
                SkillFile.skill_id.in_(skill_ids),
            )
            .order_by(SkillFile.path.asc())
        )
        by_skill: dict[str, list[SkillFile]] = {}
        all_hashes: list[str] = []
        for entry in manifest_rows.scalars().all():
            by_skill.setdefault(entry.skill_id, []).append(entry)
            all_hashes.append(entry.content_sha256)

        blobs = await self._blobs.get_blobs(session, all_hashes)
        bundle_by_id: dict[str, SkillBundle | None] = {}
        delivered: list[tuple[_K, SkillBundle]] = []
        limited: dict[str, SkillBundle | None] = {}
        for key, agent_owner_id, skill in pairs:
            if skill.id not in bundle_by_id:
                try:
                    bundle_by_id[skill.id] = _decode_bundle(
                        skill, by_skill.get(skill.id, []), blobs
                    )
                except ValueError as exc:
                    if not skip_invalid:
                        raise
                    logger.warning(
                        "Skipping unreadable skill %s (%s) while loading agent assignments: %s",
                        skill.id,
                        skill.slug,
                        exc,
                    )
                    bundle_by_id[skill.id] = None
            bundle = bundle_by_id[skill.id]
            if bundle is None:
                continue
            # Written by someone else: a kept copy's holder owns the row, but
            # not what is in it.
            if skill.is_kept_copy or skill.owner_id != agent_owner_id:
                if skill.id not in limited:
                    try:
                        limited[skill.id] = dataclasses.replace(
                            bundle,
                            content=frontmatter_for_others(
                                bundle.content,
                                name=skill.slug,
                                description=skill.description,
                            ),
                        )
                    except Exception as exc:
                        if not skip_invalid:
                            raise
                        logger.warning(
                            "Skipping skill %s (%s): its header could not be rewritten: %s",
                            skill.id,
                            skill.slug,
                            exc,
                        )
                        limited[skill.id] = None
                limited_bundle = limited[skill.id]
                if limited_bundle is None:
                    continue
                bundle = limited_bundle
            delivered.append((key, bundle))
        return delivered

    # ── Skills on rooms ───────────────────────────────────────────────────

    async def attach_to_room(
        self,
        session: AsyncSession,
        room_id: str,
        skill_id: str,
        attached_by: str | None,
    ) -> bool:
        """Put ``skill_id`` on the room. False when it was already there.

        Checks nothing: who may, the same-name rule and the room's limit are
        the caller's (`skills_service.attach_skill_to_room`), under its locks.
        """
        added = await session.execute(
            pg_insert(room_user_skills)
            .values(
                tenant_id=require_tenant_id(),
                room_id=room_id,
                skill_id=skill_id,
                attached_by=attached_by,
            )
            .on_conflict_do_nothing()
            .returning(room_user_skills.c.skill_id)
        )
        return added.first() is not None

    async def detach_from_room(
        self, session: AsyncSession, room_id: str, skill_id: str
    ) -> bool:
        """Take ``skill_id`` off the room. False when it wasn't on it."""
        removed = await session.execute(
            delete(room_user_skills)
            .where(
                room_user_skills.c.tenant_id == require_tenant_id(),
                room_user_skills.c.room_id == room_id,
                room_user_skills.c.skill_id == skill_id,
            )
            .returning(room_user_skills.c.skill_id)
        )
        return removed.first() is not None

    async def list_room_attachments(
        self, session: AsyncSession, room_ids: Collection[str]
    ) -> list[RoomAttachment]:
        """Every skill on any of ``room_ids``, in attachment order (earliest
        first, then skill id), whoever may use it: filtering is the reader's."""
        if not room_ids:
            return []
        tenant_id = require_tenant_id()
        rows = await session.execute(
            select(
                room_user_skills.c.room_id,
                Skill,
                room_user_skills.c.attached_by,
                room_user_skills.c.attached_at,
            )
            .join(Skill, Skill.id == room_user_skills.c.skill_id)
            .where(
                room_user_skills.c.tenant_id == tenant_id,
                room_user_skills.c.room_id.in_(list(room_ids)),
                Skill.tenant_id == tenant_id,
            )
            .order_by(
                room_user_skills.c.attached_at.asc(), room_user_skills.c.skill_id.asc()
            )
        )
        return [
            RoomAttachment(
                room_id=room_id,
                skill=skill,
                attached_by=attached_by,
                attached_at=attached_at,
            )
            for room_id, skill, attached_by, attached_at in rows.all()
        ]

    async def room_has_skills(self, session: AsyncSession, room_id: str) -> bool:
        tenant_id = require_tenant_id()
        found = await session.execute(
            select(room_user_skills.c.skill_id)
            .where(
                room_user_skills.c.tenant_id == tenant_id,
                room_user_skills.c.room_id == room_id,
            )
            .limit(1)
        )
        return found.first() is not None

    async def room_ids_of_skill(
        self, session: AsyncSession, skill_id: str
    ) -> list[str]:
        """The rooms ``skill_id`` is on, whoever can see them."""
        rows = await session.execute(
            select(room_user_skills.c.room_id)
            .where(
                room_user_skills.c.tenant_id == require_tenant_id(),
                room_user_skills.c.skill_id == skill_id,
            )
            .order_by(room_user_skills.c.room_id.asc())
        )
        return [row[0] for row in rows.all()]

    async def room_counts(
        self, session: AsyncSession, skill_ids: Collection[str]
    ) -> list[tuple[str, int]]:
        """How many rooms each of ``skill_ids`` is on; a skill on none is absent."""
        if not skill_ids:
            return []
        rows = await session.execute(
            select(room_user_skills.c.skill_id, func.count())
            .where(
                room_user_skills.c.tenant_id == require_tenant_id(),
                room_user_skills.c.skill_id.in_(list(skill_ids)),
            )
            .group_by(room_user_skills.c.skill_id)
        )
        return [(skill_id, int(count)) for skill_id, count in rows.all()]

    async def agents_receiving(
        self, session: AsyncSession, skill_ids: Collection[str]
    ) -> list[str]:
        """Every agent that has any of ``skill_ids``, attached to it or on a
        room it is in, whether or not its owner may use it now: the agents
        whose delivery can change when one of these skills does. Collect it
        before a delete, which takes the attachments with it."""
        if not skill_ids:
            return []
        tenant_id = require_tenant_id()
        ids = list(skill_ids)
        attached = select(agent_skills.c.agent_id).where(
            agent_skills.c.tenant_id == tenant_id,
            agent_skills.c.skill_id.in_(ids),
        )
        in_rooms = (
            select(room_agents.c.agent_id)
            .join(
                room_user_skills,
                room_user_skills.c.room_id == room_agents.c.room_id,
            )
            .where(
                room_agents.c.tenant_id == tenant_id,
                room_user_skills.c.tenant_id == tenant_id,
                room_user_skills.c.skill_id.in_(ids),
            )
        )
        rows = await session.execute(attached.union(in_rooms))
        return sorted(row[0] for row in rows.all())

    async def usable_attachments_by_agent(
        self, session: AsyncSession, agent_ids: Collection[str], *, sharing_on: bool
    ) -> dict[str, list[tuple[str, str]]]:
        """``(skill id, short name)`` of the Library skills attached to each
        agent that it is delivered (with sharing off, only its owner's own),
        ordered by short name as its assignment orders them."""
        if not agent_ids:
            return {}
        tenant_id = require_tenant_id()
        stmt = (
            select(agent_skills.c.agent_id, Skill.id, Skill.slug)
            .join(Skill, Skill.id == agent_skills.c.skill_id)
            .join(Agent, Agent.id == agent_skills.c.agent_id)
            .where(
                agent_skills.c.tenant_id == tenant_id,
                agent_skills.c.agent_id.in_(list(agent_ids)),
                Skill.tenant_id == tenant_id,
                Agent.tenant_id == tenant_id,
            )
            .order_by(Skill.slug.asc())
        )
        if not sharing_on:
            stmt = stmt.where(_usable_with_sharing_off())
        result: dict[str, list[tuple[str, str]]] = {}
        for agent_id, skill_id, slug in (await session.execute(stmt)).all():
            result.setdefault(agent_id, []).append((skill_id, slug))
        return result

    async def agents_in_rooms_with(
        self, session: AsyncSession, skill_ids: Collection[str]
    ) -> list[str]:
        """The agents in a room any of ``skill_ids`` is on: whose rooms'
        skills change when one of these is shared, unshared or goes."""
        if not skill_ids:
            return []
        tenant_id = require_tenant_id()
        rows = await session.execute(
            select(room_agents.c.agent_id)
            .join(
                room_user_skills,
                room_user_skills.c.room_id == room_agents.c.room_id,
            )
            .where(
                room_agents.c.tenant_id == tenant_id,
                room_user_skills.c.tenant_id == tenant_id,
                room_user_skills.c.skill_id.in_(list(skill_ids)),
            )
            .distinct()
        )
        return sorted(row[0] for row in rows.all())

    async def room_bundles_for_agents(
        self,
        session: AsyncSession,
        agent_ids: Collection[str],
        *,
        sharing_on: bool,
        skip_invalid: bool = True,
        with_content: bool = True,
    ) -> dict[str, list[RoomAttachments]]:
        """Each agent's active rooms that have skills, with when it last used
        each (its last connect, else the room's making) and those skills as
        the agent would receive them, for `room_skills.resolve_room_skills`.

        A skill the agent's owner may use comes with its bundle, header cut
        down for an owner who didn't write it, exactly as for the agent's own
        attachments; one they may not use comes without (`wire` None), so the
        resolver can say why it isn't sent without its content being read.
        An unreadable skill is left out when ``skip_invalid``.
        """
        if not agent_ids:
            return {}
        tenant_id = require_tenant_id()
        rows = await session.execute(
            select(
                room_agents.c.agent_id,
                Agent.owner_id,
                Room.id,
                func.coalesce(room_agents.c.last_connected_at, Room.created_at),
            )
            .join(Agent, Agent.id == room_agents.c.agent_id)
            .join(Room, Room.id == room_agents.c.room_id)
            .where(
                room_agents.c.tenant_id == tenant_id,
                room_agents.c.agent_id.in_(list(agent_ids)),
                Agent.tenant_id == tenant_id,
                Room.tenant_id == tenant_id,
                # An archived room delivers nothing, and doesn't count.
                Room.archived_at.is_(None),
            )
        )
        memberships = rows.all()
        attachments = await self.list_room_attachments(
            session, {room_id for _, _, room_id, _ in memberships}
        )
        if not attachments:
            return {}
        by_room: dict[str, list[RoomAttachment]] = {}
        for attachment in attachments:
            by_room.setdefault(attachment.room_id, []).append(attachment)
        wanted: list[tuple[tuple[str, str, str], str | None, Skill]] = []
        for agent_id, owner_id, room_id, _created in memberships:
            for attachment in by_room.get(room_id, ()):
                if owner_id is not None and can_read_skill(
                    attachment.skill, owner_id, sharing_on=sharing_on
                ):
                    wanted.append(
                        (
                            (agent_id, room_id, attachment.skill.id),
                            owner_id,
                            attachment.skill,
                        )
                    )
        bundles = (
            {
                key: bundle
                for key, bundle in await self._bundles_as_delivered(
                    session, wanted, skip_invalid=skip_invalid
                )
            }
            if with_content
            else {}
        )
        result: dict[str, list[RoomAttachments]] = {}
        for agent_id, owner_id, room_id, used_at in sorted(
            memberships, key=lambda row: (row[0], row[2])
        ):
            room_skills: list[RoomSkill] = []
            for attachment in by_room.get(room_id, ()):
                skill = attachment.skill
                readable = owner_id is not None and can_read_skill(
                    skill, owner_id, sharing_on=sharing_on
                )
                bundle = bundles.get((agent_id, room_id, skill.id))
                # A readable skill whose bundle the loader left out (logged
                # there) comes without one: `skill_unavailable`.
                room_skills.append(
                    RoomSkill(
                        skill_id=skill.id,
                        name=skill.slug,
                        owner_id=skill.owner_id,
                        read_visibility=skill.read_visibility,
                        kept_from_skill_id=skill.kept_from_skill_id,
                        attached_at=attachment.attached_at,
                        wire=(
                            # Without content: a stand-in that says only that
                            # it is the owner's to use.
                            {"name": skill.slug}
                            if readable and not with_content
                            else bundle_wire(bundle)
                            if readable and bundle is not None
                            else None
                        ),
                    )
                )
            if room_skills:
                result.setdefault(agent_id, []).append(
                    RoomAttachments(
                        room_id=room_id, used_at=used_at, skills=room_skills
                    )
                )
        return result

    async def room_wires(
        self,
        session: AsyncSession,
        wanted: Sequence[tuple[_K, str | None, str]],
    ) -> dict[_K, dict[str, Any] | None]:
        """Each ``(key, receiving owner, skill id)`` with the skill as an agent
        of that owner receives it (`bundle_wire`), reading only those skills'
        files: for the room skills decided to be sent. None for one the server
        can't load (logged where it was read), or that no longer exists."""
        if not wanted:
            return {}
        tenant_id = require_tenant_id()
        skills = {
            skill.id: skill
            for skill in (
                await session.execute(
                    select(Skill).where(
                        Skill.tenant_id == tenant_id,
                        Skill.id.in_(list({skill_id for _, _, skill_id in wanted})),
                    )
                )
            )
            .scalars()
            .all()
        }
        bundles = dict(
            await self._bundles_as_delivered(
                session,
                [
                    (key, owner_id, skills[skill_id])
                    for key, owner_id, skill_id in wanted
                    if skill_id in skills
                ],
                skip_invalid=True,
            )
        )
        return {
            key: bundle_wire(bundles[key]) if key in bundles else None
            for key, _, _ in wanted
        }

    async def piece_digest_keys(
        self,
        session: AsyncSession,
        wanted: Sequence[tuple[_K, str | None, str]],
    ) -> dict[_K, PieceDigestKey]:
        """Each ``(key, receiving owner, skill id)`` with what the skill's
        digest for an agent of that owner depends on (`piece_digests`), from
        its row and its files' manifest: no file is read. A skill that no
        longer exists is left out."""
        if not wanted:
            return {}
        tenant_id = require_tenant_id()
        ids = list({skill_id for _, _, skill_id in wanted})
        skills = {
            skill.id: skill
            for skill in (
                await session.execute(
                    select(Skill).where(Skill.tenant_id == tenant_id, Skill.id.in_(ids))
                )
            )
            .scalars()
            .all()
        }
        files: dict[str, list[tuple[str, str]]] = {}
        for skill_id, path, sha in (
            await session.execute(
                select(
                    SkillFile.skill_id, SkillFile.path, SkillFile.content_sha256
                ).where(SkillFile.tenant_id == tenant_id, SkillFile.skill_id.in_(ids))
            )
        ).all():
            files.setdefault(skill_id, []).append((path, sha))
        content = {
            skill.id: piece_digests.content_key(
                skill.slug, skill.title, skill.description, files.get(skill.id, [])
            )
            for skill in skills.values()
        }
        return {
            key: piece_digests.key(
                skill_id,
                content[skill_id],
                "others"
                if skills[skill_id].is_kept_copy
                or skills[skill_id].owner_id != owner_id
                else "author",
            )
            for key, owner_id, skill_id in wanted
            if skill_id in skills
        }

    async def list_skill_agents(
        self, session: AsyncSession, skill_id: str
    ) -> list[Agent]:
        """Return agents that have this skill attached, ordered by name."""
        tenant_id = require_tenant_id()
        result = await session.execute(
            select(Agent)
            .join(agent_skills, agent_skills.c.agent_id == Agent.id)
            .where(
                agent_skills.c.tenant_id == tenant_id,
                agent_skills.c.skill_id == skill_id,
                Agent.tenant_id == tenant_id,
            )
            .order_by(Agent.name.asc())
        )
        return list(result.scalars().all())

    async def list_skill_agents_of_owner(
        self, session: AsyncSession, skill_id: str, owner_id: str
    ) -> list[Agent]:
        """``owner_id``'s own agents that have this skill attached, by name.

        This is the list a response may carry. ``list_skill_agents`` has no
        owner filter and is only for deciding which agents to restart.
        """
        tenant_id = require_tenant_id()
        result = await session.execute(
            select(Agent)
            .join(agent_skills, agent_skills.c.agent_id == Agent.id)
            .where(
                agent_skills.c.tenant_id == tenant_id,
                agent_skills.c.skill_id == skill_id,
                Agent.tenant_id == tenant_id,
                Agent.owner_id == owner_id,
            )
            .order_by(Agent.name.asc())
        )
        return list(result.scalars().all())

    async def usage_counts(
        self, session: AsyncSession, skill_ids: list[str], user_id: str
    ) -> dict[str, SkillUsage]:
        """Per skill: how many of ``user_id``'s agents use it, and how many
        agents of how many other people. A skill nobody uses is absent."""
        if not skill_ids:
            return {}
        tenant_id = require_tenant_id()
        others = Agent.owner_id.is_distinct_from(user_id)
        result = await session.execute(
            select(
                agent_skills.c.skill_id,
                func.count().filter(Agent.owner_id == user_id),
                func.count().filter(others),
                func.count(Agent.owner_id.distinct()).filter(others),
            )
            .join(Agent, Agent.id == agent_skills.c.agent_id)
            .where(
                agent_skills.c.tenant_id == tenant_id,
                agent_skills.c.skill_id.in_(skill_ids),
                Agent.tenant_id == tenant_id,
            )
            .group_by(agent_skills.c.skill_id)
        )
        usage = {
            row[0]: SkillUsage(
                own_agents=int(row[1]),
                others_agents=int(row[2]),
                others_people=int(row[3]),
            )
            for row in result.all()
        }
        for skill_id, rooms in await self.room_counts(session, skill_ids):
            usage.setdefault(skill_id, SkillUsage()).rooms = rooms
        return usage

    async def skills_with_scripts(
        self, session: AsyncSession, skill_ids: list[str]
    ) -> set[str]:
        """Of ``skill_ids``, the skills that carry a file an agent can run."""
        if not skill_ids:
            return set()
        result = await session.execute(
            select(SkillFile.skill_id, SkillFile.path).where(
                SkillFile.tenant_id == require_tenant_id(),
                SkillFile.skill_id.in_(skill_ids),
            )
        )
        return {
            skill_id
            for skill_id, path in result.all()
            if is_executable_skill_file(path)
        }

    async def file_counts(
        self, session: AsyncSession, skill_ids: list[str]
    ) -> dict[str, int]:
        """Total file count per skill (SKILL.md plus any companion files)."""
        if not skill_ids:
            return {}
        tenant_id = require_tenant_id()
        result = await session.execute(
            select(SkillFile.skill_id, func.count())
            .where(
                SkillFile.tenant_id == tenant_id,
                SkillFile.skill_id.in_(skill_ids),
            )
            .group_by(SkillFile.skill_id)
        )
        return {row[0]: int(row[1]) for row in result.all()}

    async def attached_bytes_by_agent(
        self, session: AsyncSession, agent_ids: list[str], *, sharing_on: bool
    ) -> dict[str, int]:
        """Per agent, stored bytes of every file of every Library skill
        attached to it (with ``sharing_on`` False, only those its owner may
        use with sharing off, as `list_agent_skills`), not capped at the skill
        limit, in one statement; an agent with none attached is left out."""
        if not agent_ids:
            return {}
        tenant_id = require_tenant_id()
        stmt = (
            select(agent_skills.c.agent_id, func.sum(SkillFile.size_bytes))
            .join(Skill, Skill.id == agent_skills.c.skill_id)
            .join(SkillFile, SkillFile.skill_id == Skill.id)
            .where(
                agent_skills.c.tenant_id == tenant_id,
                agent_skills.c.agent_id.in_(agent_ids),
                Skill.tenant_id == tenant_id,
                SkillFile.tenant_id == tenant_id,
            )
            .group_by(agent_skills.c.agent_id)
        )
        if not sharing_on:
            stmt = stmt.join(Agent, Agent.id == agent_skills.c.agent_id).where(
                Agent.tenant_id == tenant_id, _usable_with_sharing_off()
            )
        result = await session.execute(stmt)
        return {str(agent_id): int(total or 0) for agent_id, total in result.all()}

    async def main_contents(
        self, session: AsyncSession, skill_ids: list[str]
    ) -> dict[str, str]:
        """Return ``{skill_id: SKILL.md text}`` for the requested skills."""
        if not skill_ids:
            return {}
        tenant_id = require_tenant_id()
        result = await session.execute(
            select(SkillFile.skill_id, SkillFile.content_sha256).where(
                SkillFile.tenant_id == tenant_id,
                SkillFile.skill_id.in_(skill_ids),
                SkillFile.path == SKILL_MAIN_PATH,
            )
        )
        hash_by_skill = {str(row[0]): str(row[1]) for row in result.all()}
        blobs = await self._blobs.get_blobs(session, set(hash_by_skill.values()))
        out: dict[str, str] = {}
        for sid, digest in hash_by_skill.items():
            raw = blobs.get(digest)
            if raw is not None:
                out[sid] = raw.decode("utf-8", errors="replace")
        return out
