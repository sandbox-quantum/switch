"""Persistence for Library skills, their file manifests, blobs, and agent attachments."""

from __future__ import annotations

import hashlib
import logging
import mimetypes
from dataclasses import dataclass
from datetime import UTC, datetime

from sqlalchemy import CursorResult, delete, func, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from switch_core.db.models import (
    Agent,
    Skill,
    SkillFile,
    require_tenant_id,
)
from switch_core.db.models import (
    agent_user_skills as agent_skills,
)
from switch_core.db.stores.skill_blob_store import (
    PostgresSkillBlobStore,
    SkillBlobStore,
)

logger = logging.getLogger(__name__)
SKILL_MAIN_PATH = "SKILL.md"
_UNSET = object()


@dataclass(slots=True)
class SkillBundle:
    """A skill row paired with its decoded ``SKILL.md`` and companion text files."""

    skill: Skill
    content: str
    files: dict[str, str]
    file_count: int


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
            raise ValueError(f"Missing blob for skill {skill.id} file {entry.path!r}")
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


class SkillStore:
    def __init__(self, blob_store: SkillBlobStore | None = None) -> None:
        self._blobs: SkillBlobStore = blob_store or PostgresSkillBlobStore()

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
        manifest: list[SkillFile] = []
        for path, raw in all_files:
            digest, size = await self._blobs.put_blob(session, raw)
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
        tenant_id = require_tenant_id()
        skill = await self.get(session, skill_id, for_update=for_update)
        if skill is None:
            return None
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

    async def get_by_owner_template_key(
        self,
        session: AsyncSession,
        owner_id: str,
        template_id: str,
        template_skill_key: str,
    ) -> Skill | None:
        tenant_id = require_tenant_id()
        result = await session.execute(
            select(Skill).where(
                Skill.tenant_id == tenant_id,
                Skill.owner_id == owner_id,
                Skill.template_id == template_id,
                Skill.template_skill_key == template_skill_key,
            )
        )
        return result.scalar_one_or_none()

    async def list_for_user(self, session: AsyncSession, user_id: str) -> list[Skill]:
        """List a user's private skills, ordered by slug."""
        tenant_id = require_tenant_id()
        result = await session.execute(
            select(Skill)
            .where(Skill.tenant_id == tenant_id, Skill.owner_id == user_id)
            .order_by(Skill.slug.asc())
        )
        return list(result.scalars().all())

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
        source_url: str | None | object = _UNSET,
        source_kind: str | None | object = _UNSET,
        imported_content_sha256: str | None | object = _UNSET,
        imported_at: datetime | None | object = _UNSET,
        trust_status: str | None | object = _UNSET,
        trust_note: str | None | object = _UNSET,
        trust_checked_sha256: str | None | object = _UNSET,
        saved_by_agent_id: str | None | object = _UNSET,
        template_id: str | None | object = _UNSET,
        template_skill_key: str | None | object = _UNSET,
        template_content_sha256: str | None | object = _UNSET,
    ) -> SkillBundle:
        tenant_id = require_tenant_id()
        bundle = await self.get_bundle(session, skill_id)
        if bundle is None:
            raise ValueError(f"Skill not found: {skill_id}")
        skill = bundle.skill
        if slug is not None:
            skill.slug = slug
        if title is not None:
            skill.title = title
        if description is not None:
            skill.description = description
        if source_url is not _UNSET:
            skill.source_url = source_url  # type: ignore[assignment]
        if source_kind is not _UNSET:
            skill.source_kind = source_kind  # type: ignore[assignment]
        if imported_content_sha256 is not _UNSET:
            skill.imported_content_sha256 = imported_content_sha256  # type: ignore[assignment]
        if imported_at is not _UNSET:
            skill.imported_at = imported_at  # type: ignore[assignment]
        if trust_status is not _UNSET:
            skill.trust_status = trust_status  # type: ignore[assignment]
        if trust_note is not _UNSET:
            skill.trust_note = trust_note  # type: ignore[assignment]
        if trust_checked_sha256 is not _UNSET:
            skill.trust_checked_sha256 = trust_checked_sha256  # type: ignore[assignment]
        if saved_by_agent_id is not _UNSET:
            skill.saved_by_agent_id = saved_by_agent_id  # type: ignore[assignment]
        if template_id is not _UNSET:
            skill.template_id = template_id  # type: ignore[assignment]
        if template_skill_key is not _UNSET:
            skill.template_skill_key = template_skill_key  # type: ignore[assignment]
        if template_content_sha256 is not _UNSET:
            skill.template_content_sha256 = template_content_sha256  # type: ignore[assignment]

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
        """Delete a skill, prune unreferenced blobs, and return attached agent IDs."""
        tenant_id = require_tenant_id()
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
        return agent_ids

    async def attach_to_agent(
        self, session: AsyncSession, agent_id: str, skill_id: str
    ) -> bool:
        """Attach a skill to an agent. Returns True if newly attached."""
        stmt = (
            pg_insert(agent_skills)
            .values(
                tenant_id=require_tenant_id(),
                agent_id=agent_id,
                skill_id=skill_id,
            )
            .on_conflict_do_nothing(index_elements=["agent_id", "skill_id"])
        )
        result: CursorResult[object] = await session.execute(stmt)  # type: ignore[assignment]
        await session.flush()
        return (result.rowcount or 0) > 0

    async def detach_from_agent(
        self, session: AsyncSession, agent_id: str, skill_id: str
    ) -> bool:
        """Detach a skill from an agent. Returns True if it was attached."""
        tenant_id = require_tenant_id()
        result: CursorResult[object] = await session.execute(  # type: ignore[assignment]
            delete(agent_skills).where(
                agent_skills.c.tenant_id == tenant_id,
                agent_skills.c.agent_id == agent_id,
                agent_skills.c.skill_id == skill_id,
            )
        )
        await session.flush()
        return (result.rowcount or 0) > 0

    async def list_agent_skills(
        self, session: AsyncSession, agent_id: str
    ) -> list[Skill]:
        """Return Library skills attached to an agent (metadata only), ordered by slug."""
        tenant_id = require_tenant_id()
        result = await session.execute(
            select(Skill)
            .join(agent_skills, agent_skills.c.skill_id == Skill.id)
            .where(
                agent_skills.c.tenant_id == tenant_id,
                agent_skills.c.agent_id == agent_id,
                Skill.tenant_id == tenant_id,
            )
            .order_by(Skill.slug.asc())
        )
        return list(result.scalars().all())

    async def agent_skill_attached_at(
        self,
        session: AsyncSession,
        agent_id: str,
        skill_ids: list[str],
    ) -> dict[str, datetime]:
        """Return `{skill_id: attached_at}` for the given agent's attached skills."""
        if not skill_ids:
            return {}
        tenant_id = require_tenant_id()
        rows = (
            await session.execute(
                select(agent_skills.c.skill_id, agent_skills.c.attached_at).where(
                    agent_skills.c.tenant_id == tenant_id,
                    agent_skills.c.agent_id == agent_id,
                    agent_skills.c.skill_id.in_(skill_ids),
                )
            )
        ).all()
        return {skill_id: attached_at for skill_id, attached_at in rows}

    async def list_bundles_for_agents(
        self,
        session: AsyncSession,
        agent_ids: list[str],
        *,
        skip_invalid: bool = True,
    ) -> dict[str, list[SkillBundle]]:
        """Batch-load Library skill bundles attached to any of ``agent_ids``.

        When ``skip_invalid`` is True (the default, used by controller
        assignments and ``read_skill``), an unreadable or non-text skill is
        logged and skipped so one bad skill cannot stall other skills or other
        agents on the same controller.
        """
        if not agent_ids:
            return {}
        tenant_id = require_tenant_id()
        rows = await session.execute(
            select(agent_skills.c.agent_id, Skill)
            .join(Skill, agent_skills.c.skill_id == Skill.id)
            .where(
                agent_skills.c.tenant_id == tenant_id,
                agent_skills.c.agent_id.in_(agent_ids),
                Skill.tenant_id == tenant_id,
            )
            .order_by(Skill.slug.asc())
        )
        pairs = list(rows.all())
        if not pairs:
            return {}

        skill_ids = list(dict.fromkeys(skill.id for _, skill in pairs))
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
        grouped: dict[str, list[SkillBundle]] = {}
        for agent_id, skill in pairs:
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
            if bundle is not None:
                grouped.setdefault(agent_id, []).append(bundle)
        return grouped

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

    async def attached_agent_counts(
        self, session: AsyncSession, skill_ids: list[str]
    ) -> dict[str, int]:
        if not skill_ids:
            return {}
        tenant_id = require_tenant_id()
        result = await session.execute(
            select(agent_skills.c.skill_id, func.count())
            .where(
                agent_skills.c.tenant_id == tenant_id,
                agent_skills.c.skill_id.in_(skill_ids),
            )
            .group_by(agent_skills.c.skill_id)
        )
        return {row[0]: int(row[1]) for row in result.all()}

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

    async def bundle_hashes(
        self, session: AsyncSession, skill_ids: list[str]
    ) -> dict[str, str]:
        """Compute canonical bundle SHA-256 per skill from `skill_files` hashes."""
        if not skill_ids:
            return {}
        tenant_id = require_tenant_id()
        result = await session.execute(
            select(SkillFile.skill_id, SkillFile.path, SkillFile.content_sha256)
            .where(
                SkillFile.tenant_id == tenant_id,
                SkillFile.skill_id.in_(skill_ids),
            )
            .order_by(SkillFile.skill_id.asc(), SkillFile.path.asc())
        )
        by_skill: dict[str, list[tuple[str, str]]] = {}
        for skill_id, path, digest in result.all():
            by_skill.setdefault(skill_id, []).append((path, digest))
        out: dict[str, str] = {}
        for skill_id, entries in by_skill.items():
            main_hash = hashlib.sha256(b"").hexdigest()
            extras: list[tuple[str, str]] = []
            for path, digest in entries:
                if path == SKILL_MAIN_PATH:
                    main_hash = digest
                else:
                    extras.append((path, digest))
            h = hashlib.sha256()
            h.update(f"SKILL.md\0{main_hash}\n".encode())
            for path, digest in sorted(extras):
                h.update(f"{path}\0{digest}\n".encode())
            out[skill_id] = h.hexdigest()
        return out

    async def saved_by_agent_names(
        self, session: AsyncSession, skills: list[Skill]
    ) -> dict[str, str]:
        """Map `saved_by_agent_id` values present on `skills` to display_name or name."""
        agent_ids = sorted(
            {s.saved_by_agent_id for s in skills if s.saved_by_agent_id is not None}
        )
        if not agent_ids:
            return {}
        tenant_id = require_tenant_id()
        rows = await session.execute(
            select(Agent.id, Agent.display_name, Agent.name).where(
                Agent.tenant_id == tenant_id,
                Agent.id.in_(agent_ids),
            )
        )
        return {
            agent_id: (display_name or name)
            for agent_id, display_name, name in rows.all()
        }
