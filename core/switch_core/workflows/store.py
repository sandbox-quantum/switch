"""Postgres store for Switch Workflows (`workflow_drafts`)."""

from __future__ import annotations

from sqlalchemy import CursorResult, delete, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from switch_core.db.models import (
    Message,
    Room,
    WorkflowDraft,
    require_tenant_id,
)

ACTIVE_SANDBOX_LIFECYCLES = ("draft", "sandbox_fork")


class WorkflowRevisionConflict(RuntimeError):
    """Raised when an optimistic-locking update sees a stale `revision`."""

    def __init__(self, workflow_id: str, expected: int, actual: int | None) -> None:
        self.workflow_id = workflow_id
        self.expected = expected
        self.actual = actual
        super().__init__(
            f"Workflow {workflow_id} revision conflict: expected {expected}, "
            f"current is {actual}."
        )


class WorkflowDraftStore:
    """Tenant-scoped CRUD and optimistic-locking updates for `workflow_drafts`."""

    async def create(
        self, session: AsyncSession, draft: WorkflowDraft
    ) -> WorkflowDraft:
        session.add(draft)
        await session.flush()
        return draft

    async def get(
        self, session: AsyncSession, workflow_id: str
    ) -> WorkflowDraft | None:
        result = await session.execute(
            select(WorkflowDraft)
            .where(
                WorkflowDraft.tenant_id == require_tenant_id(),
                WorkflowDraft.id == workflow_id,
            )
            .execution_options(populate_existing=True)
        )
        return result.scalar_one_or_none()

    async def list_for_owner(
        self,
        session: AsyncSession,
        owner_id: str,
        *,
        include_archived: bool = False,
    ) -> list[WorkflowDraft]:
        stmt = select(WorkflowDraft).where(
            WorkflowDraft.tenant_id == require_tenant_id(),
            WorkflowDraft.owner_id == owner_id,
        )
        if not include_archived:
            stmt = stmt.where(WorkflowDraft.lifecycle != "archived")
        stmt = stmt.order_by(WorkflowDraft.updated_at.desc(), WorkflowDraft.id.asc())
        return list(await session.scalars(stmt))

    async def count_active_sandboxes(self, session: AsyncSession, owner_id: str) -> int:
        result = await session.execute(
            select(func.count())
            .select_from(WorkflowDraft)
            .where(
                WorkflowDraft.tenant_id == require_tenant_id(),
                WorkflowDraft.owner_id == owner_id,
                WorkflowDraft.lifecycle.in_(ACTIVE_SANDBOX_LIFECYCLES),
            )
        )
        return int(result.scalar_one())

    async def update_with_revision(
        self,
        session: AsyncSession,
        workflow_id: str,
        *,
        expected_revision: int,
        title: str | None = None,
        lifecycle: str | None = None,
        spec_json: dict | None = None,
        compiled_yaml: str | None = None,
        group_id: str | None = None,
        set_group_id: bool = False,
    ) -> WorkflowDraft:
        """Atomically update a workflow only when its `revision` matches `expected_revision`."""
        values: dict[str, object] = {
            "revision": WorkflowDraft.revision + 1,
            "updated_at": func.now(),
        }
        if title is not None:
            values["title"] = title
        if lifecycle is not None:
            values["lifecycle"] = lifecycle
        if spec_json is not None:
            values["spec_json"] = spec_json
        if compiled_yaml is not None:
            values["compiled_yaml"] = compiled_yaml
        if set_group_id:
            values["group_id"] = group_id

        result = await session.execute(
            update(WorkflowDraft)
            .where(
                WorkflowDraft.tenant_id == require_tenant_id(),
                WorkflowDraft.id == workflow_id,
                WorkflowDraft.revision == expected_revision,
            )
            .values(**values)
            .returning(WorkflowDraft),
            execution_options={"populate_existing": True},
        )
        updated = result.scalar_one_or_none()
        if updated is None:
            current = await self.get(session, workflow_id)
            raise WorkflowRevisionConflict(
                workflow_id,
                expected_revision,
                None if current is None else current.revision,
            )
        return updated

    async def list_workflow_rooms(
        self, session: AsyncSession, workflow_id: str
    ) -> list[Room]:
        return list(
            await session.scalars(
                select(Room)
                .where(
                    Room.tenant_id == require_tenant_id(),
                    Room.workflow_id == workflow_id,
                )
                .order_by(Room.created_at.asc(), Room.id.asc())
                .execution_options(populate_existing=True)
            )
        )

    async def room_message_counts(
        self, session: AsyncSession, room_ids: list[str]
    ) -> dict[str, int]:
        if not room_ids:
            return {}
        rows = (
            await session.execute(
                select(Message.room_id, func.count(Message.id))
                .where(
                    Message.tenant_id == require_tenant_id(),
                    Message.room_id.in_(room_ids),
                )
                .group_by(Message.room_id)
            )
        ).all()
        return {str(room_id): int(count) for room_id, count in rows}

    async def delete(self, session: AsyncSession, workflow_id: str) -> bool:
        result: CursorResult = await session.execute(  # type: ignore[assignment]
            delete(WorkflowDraft).where(
                WorkflowDraft.tenant_id == require_tenant_id(),
                WorkflowDraft.id == workflow_id,
            )
        )
        return result.rowcount > 0
