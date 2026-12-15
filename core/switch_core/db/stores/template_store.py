from collections.abc import Callable, Collection
from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import Enum
from typing import Literal

from sqlalchemy import ColumnElement, delete, exists, func, or_, select, text
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from switch_core.authz import Principal
from switch_core.db.models import (
    HiddenOfficialTemplate,
    Template,
    TemplateRunRecord,
    require_tenant_id,
)

_LIKE_ESCAPE = "\\"


# How long a person's own report of a run is not believed again for the same
# template: a report is only a report, so without this a reader could count
# as many runs as they liked. Long enough to cover the report Switch Console
# sends straight after a run the server already counted.
REPORTED_RUN_WINDOW = timedelta(minutes=10)


class _Keep(Enum):
    KEEP = "keep"


# What `update_fields` is given for a nullable field it should leave alone,
# where None means "clear it".
KEEP = _Keep.KEEP


class TemplateNameTaken(ValueError):
    """This owner already has a template by that name.

    A ValueError, so a caller that only knows the house convention still
    catches it, but distinguishable so a router can answer 409 rather than
    folding it in with "not found".
    """


def _like_needle(text: str) -> str:
    escaped = (
        text.replace(_LIKE_ESCAPE, _LIKE_ESCAPE * 2)
        .replace("%", f"{_LIKE_ESCAPE}%")
        .replace("_", f"{_LIKE_ESCAPE}_")
    )
    return f"%{escaped}%"


@dataclass(frozen=True)
class TemplateListing:
    """One row of the catalogue — everything but the document itself.

    The document is the whole reason a listing has to be careful: reading a
    thousand templates to render a thousand names would drag a thousand
    documents through Postgres and into memory with them. The size is measured
    in the database instead, so a listing costs the same whatever is stored.
    """

    id: str
    owner_id: str
    name: str
    description: str
    kind: str
    use_case: str | None
    read_visibility: str
    write_visibility: str
    version: int
    size_bytes: int
    created_at: object
    updated_at: object
    created_by_agent_id: str | None = None


@dataclass(frozen=True)
class TemplateRuns:
    """How often a template has been run in this tenant, and when last."""

    count: int
    last_run_at: datetime


class TemplateStore:
    async def create(self, session: AsyncSession, template: Template) -> Template:
        owner_id, name = template.owner_id, template.name
        try:
            # Savepoint: a duplicate name must not poison the caller's transaction.
            async with session.begin_nested():
                session.add(template)
                await session.flush()
        except IntegrityError as exc:
            clash = await session.execute(
                select(Template.id).where(
                    Template.tenant_id == require_tenant_id(),
                    Template.owner_id == owner_id,
                    Template.name == name,
                )
            )
            if clash.scalar_one_or_none() is not None:
                raise TemplateNameTaken(
                    f"You already have a template named '{name}'"
                ) from exc
            raise
        return template

    async def get(self, session: AsyncSession, template_id: str) -> Template | None:
        return await session.get(Template, template_id)

    async def list_all(
        self,
        session: AsyncSession,
        *,
        viewer: Principal,
        query: str | None = None,
        kind: str | None = None,
        owner_id: str | None = None,
    ) -> list[TemplateListing]:
        """The catalogue as `viewer` may see it, newest first, without the
        documents: every shared template, plus the viewer's own private ones,
        and everything for the operator. Administering the workspace adds
        nothing.

        The tenant boundary is the database's to enforce, not this query's:
        row-level security filters it, so a filter here would be a second
        answer to a question already answered, and the wrong place to notice
        if the two disagreed.
        """
        conditions: list[ColumnElement[bool]] = []
        if not viewer.is_operator:
            conditions.append(
                or_(
                    Template.read_visibility == "public", Template.owner_id == viewer.id
                )
            )
        if query:
            needle = _like_needle(query)
            conditions.append(
                or_(
                    Template.name.ilike(needle, escape=_LIKE_ESCAPE),
                    Template.description.ilike(needle, escape=_LIKE_ESCAPE),
                )
            )
        if kind:
            conditions.append(Template.kind == kind)
        if owner_id:
            conditions.append(Template.owner_id == owner_id)

        stmt = (
            select(
                Template.id,
                Template.owner_id,
                Template.name,
                Template.description,
                Template.kind,
                Template.use_case,
                Template.read_visibility,
                Template.write_visibility,
                Template.version,
                # Bytes, not characters — `length()` would undercount anything
                # outside ASCII and disagree with the upload limit.
                func.octet_length(Template.content).label("size_bytes"),
                Template.created_at,
                Template.updated_at,
                Template.created_by_agent_id,
            )
            .where(*conditions)
            .order_by(Template.created_at.desc(), Template.id.asc())
        )
        result = await session.execute(stmt)
        # By name, not by position: bound positionally, reordering either the
        # select or the dataclass would land a timestamp in `size_bytes` and
        # say nothing about it.
        return [TemplateListing(**row) for row in result.mappings()]

    async def documents(
        self, session: AsyncSession, template_ids: Collection[str]
    ) -> list[tuple[str, int, str]]:
        """The stored document of each of these templates, with its id and
        revision: for the few a caller has not already read at that revision,
        never the whole catalogue (see ``TemplateListing``)."""
        if not template_ids:
            return []
        result = await session.execute(
            select(Template.id, Template.version, Template.content).where(
                Template.id.in_(template_ids)
            )
        )
        return list(result.tuples())

    async def update_fields(
        self,
        session: AsyncSession,
        template_id: str,
        *,
        name: str | None = None,
        description: str | None = None,
        kind: str | None = None,
        content: str | None = None,
        use_case: str | None | Literal[_Keep.KEEP] = KEEP,
        read_visibility: str | None = None,
        write_visibility: str | None = None,
        guard: Callable[[Template], None] | None = None,
    ) -> Template:
        """Change a stored template. Replacing the content bumps ``version``.

                ``guard`` is called on the row once it is locked and may raise to
        refuse the change. Authorization belongs here rather than on a row
        read earlier: an access change committed before the lock is taken
        is seen here and not by an earlier read.

        ``use_case`` may be cleared, so it is left alone by ``KEEP`` rather
        than by None.

        Metadata-only edits leave the revision alone: the document someone
        fetched is still the document they would fetch now.

        The row is locked for the read-modify-write. Bumping a revision means
        reading the old one first, so two edits racing on an unlocked row would
        both compute the same next number and the later write would drop the
        earlier one silently — the one failure mode worse than an error.

        ``populate_existing`` is what makes the lock worth taking: the caller
        has usually loaded this row already to check ownership, and without it
        the refreshed values are free to lose to the copy sitting in the
        identity map. Locking a row and then computing from a stale read of it
        would be the same lost update, behind a lock that looks like it stopped
        one.
        """
        template = await session.get(
            Template, template_id, with_for_update=True, populate_existing=True
        )
        if template is None:
            raise ValueError(f"Template not found: {template_id}")
        if guard is not None:
            guard(template)

        if name is not None and name != template.name:
            # Asked before anything is mutated: a flush that fails the unique
            # constraint deactivates the caller's transaction, and a session in
            # that state cannot even be asked what went wrong.
            clash = await session.execute(
                select(Template.id).where(
                    Template.tenant_id == template.tenant_id,
                    Template.owner_id == template.owner_id,
                    Template.name == name,
                    Template.id != template_id,
                )
            )
            if clash.scalar_one_or_none() is not None:
                raise TemplateNameTaken(f"You already have a template named '{name}'")
            template.name = name

        if content is not None and content != template.content:
            template.content = content
            template.version += 1
        if description is not None:
            template.description = description
        if kind is not None:
            template.kind = kind
        if use_case is not KEEP:
            template.use_case = use_case
        if read_visibility is not None:
            template.read_visibility = read_visibility
        if write_visibility is not None:
            template.write_visibility = write_visibility

        # Read off the object now: after a failed flush, touching it again can
        # lazy-load against a session that is no longer in a state to answer.
        owner_id, final_name = template.owner_id, template.name

        try:
            # The lock serialises edits to this row, but says nothing about a
            # *different* row claiming the name first, so the constraint is
            # still the arbiter and the savepoint keeps its refusal survivable.
            async with session.begin_nested():
                await session.flush()
        except IntegrityError as exc:
            # Confirm it really is the name before saying so, the same way
            # `create` does. Reporting every constraint this row could ever
            # violate as a name clash would be a confident wrong answer.
            clash = await session.execute(
                select(Template.id).where(
                    Template.owner_id == owner_id,
                    Template.name == final_name,
                    Template.id != template_id,
                )
            )
            if clash.scalar_one_or_none() is not None:
                raise TemplateNameTaken(
                    f"You already have a template named '{final_name}'"
                ) from exc
            raise

        # `updated_at` is computed by Postgres, so the flush leaves it expired.
        # Reload here, where there is a running event loop, rather than leaving
        # the caller to trip a lazy load from synchronous code.
        await session.refresh(template)
        return template

    async def delete(self, session: AsyncSession, template_id: str) -> None:
        """Delete a stored template, and the count of its runs with it."""
        template = await session.get(Template, template_id)
        if template is None:
            raise ValueError(f"Template not found: {template_id}")
        await session.execute(
            delete(TemplateRunRecord).where(
                TemplateRunRecord.tenant_id == require_tenant_id(),
                TemplateRunRecord.template_id == template_id,
            )
        )
        await session.delete(template)
        await session.flush()

    async def record_run(
        self, session: AsyncSession, template_id: str, *, run_by: str | None
    ) -> None:
        """Count one run of a template, official or stored, in this tenant,
        that the server made itself: an agent's (``run_by`` None) or a
        person's. Always counted, since it happened."""
        session.add(TemplateRunRecord(template_id=template_id, run_by=run_by))
        await session.flush()

    async def record_reported_run(
        self, session: AsyncSession, template_id: str, user_id: str
    ) -> bool:
        """Count a run a person's client reports, unless a run of this
        template was counted for them in the last ``REPORTED_RUN_WINDOW``,
        whether reported or made by the server. True when it was counted.

        Two reports side by side are taken one at a time, held to the commit,
        so both cannot find nothing and both count."""
        tenant_id = require_tenant_id()
        await session.execute(
            text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"),
            {"key": f"template-run-report:{tenant_id}:{template_id}:{user_id}"},
        )
        recent = await session.scalar(
            select(
                exists().where(
                    TemplateRunRecord.tenant_id == tenant_id,
                    TemplateRunRecord.template_id == template_id,
                    TemplateRunRecord.run_by == user_id,
                    TemplateRunRecord.created_at > func.now() - REPORTED_RUN_WINDOW,
                )
            )
        )
        if recent:
            return False
        await self.record_run(session, template_id, run_by=user_id)
        return True

    async def run_stats(
        self, session: AsyncSession, template_ids: Collection[str]
    ) -> dict[str, TemplateRuns]:
        """How many times each of these templates has been run in this tenant,
        and when last, by id. A template never run is absent."""
        if not template_ids:
            return {}
        result = await session.execute(
            select(
                TemplateRunRecord.template_id,
                func.count(),
                func.max(TemplateRunRecord.created_at),
            )
            .where(
                TemplateRunRecord.tenant_id == require_tenant_id(),
                TemplateRunRecord.template_id.in_(template_ids),
            )
            .group_by(TemplateRunRecord.template_id)
        )
        return {
            template_id: TemplateRuns(count=count, last_run_at=last)
            for template_id, count, last in result.tuples()
        }

    async def run_count(self, session: AsyncSession, template_id: str) -> int:
        result = await session.execute(
            select(func.count()).where(
                TemplateRunRecord.tenant_id == require_tenant_id(),
                TemplateRunRecord.template_id == template_id,
            )
        )
        return int(result.scalar_one())

    # ── Official templates removed from the workspace ──────────────────────
    # Named by tenant as well as left to the policy: these also run on the
    # owner connection the policy does not apply to.

    async def hidden_official_slugs(self, session: AsyncSession) -> set[str]:
        result = await session.execute(
            select(HiddenOfficialTemplate.slug).where(
                HiddenOfficialTemplate.tenant_id == require_tenant_id()
            )
        )
        return set(result.scalars().all())

    async def hide_official(
        self, session: AsyncSession, slug: str, hidden_by: str
    ) -> None:
        """Remove an official template from the bound workspace; removing it
        again changes nothing."""
        await session.execute(
            insert(HiddenOfficialTemplate)
            .values(tenant_id=require_tenant_id(), slug=slug, hidden_by=hidden_by)
            .on_conflict_do_nothing()
        )
