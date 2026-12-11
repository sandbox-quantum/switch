from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from sqlalchemy import (
    ColumnElement,
    Text,
    and_,
    cast,
    delete,
    func,
    or_,
    select,
    update,
)
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from switch_core.db.fingerprint import Fingerprint, row_hash
from switch_core.db.models import (
    AgentController,
    AgentControllerEnrollmentCode,
    SealedProviderLogin,
    User,
)


@dataclass(frozen=True)
class ControllerConnection:
    """What a process acts on of a controller's row to know who holds its
    socket (`AgentControllerStore.connections`)."""

    id: str
    tenant_id: str
    connection_id: str | None
    connection_process_id: str | None
    disconnected_at: datetime | None
    disconnect_reason: str | None
    open_connection_id: str | None
    open_process_id: str | None


@dataclass(frozen=True)
class HeldControllerState:
    """What the periodic re-check tells a controller whose socket this
    process holds (`AgentControllerStore.held_states`)."""

    assignment_revision: int
    revoked: bool
    owner_suspended: bool


_CONNECTION_COLUMNS = (
    AgentController.id,
    AgentController.tenant_id,
    AgentController.connection_id,
    AgentController.connection_process_id,
    AgentController.disconnected_at,
    AgentController.disconnect_reason,
    AgentController.open_connection_id,
    AgentController.open_process_id,
)

_HAS_CONNECTION = or_(
    AgentController.connection_id.is_not(None),
    AgentController.open_connection_id.is_not(None),
)


def _connection_hash() -> ColumnElement[int]:
    """A controller's connection columns, the ones `ControllerConnection`
    holds. NULL hashes as the empty string, which no id or time is."""
    return row_hash(
        AgentController.id,
        func.coalesce(AgentController.connection_id, ""),
        func.coalesce(AgentController.connection_process_id, ""),
        func.coalesce(cast(AgentController.disconnected_at, Text), ""),
        func.coalesce(AgentController.disconnect_reason, ""),
        func.coalesce(AgentController.open_connection_id, ""),
        func.coalesce(AgentController.open_process_id, ""),
    )


class AgentControllerStore:
    """Agent controllers and the one-time codes they enroll with.

    Every read names its tenant as well as relying on the policy, for the
    reason `JoinDomainStore` gives: the owner connection the tests (and an
    unrestricted deployment) run on is exempt from row-level security.
    """

    async def create(
        self,
        session: AsyncSession,
        *,
        owner_id: str,
        name: str,
        description: str | None,
        kind: str,
        platform: dict[str, Any] | None,
        version: str | None,
        public_key: dict[str, Any] | None,
        api_key_id: str,
        device_hash: str | None,
    ) -> AgentController:
        controller = AgentController(
            owner_id=owner_id,
            name=name,
            description=description,
            kind=kind,
            platform=platform,
            version=version,
            public_key=public_key,
            api_key_id=api_key_id,
            device_hash=device_hash,
        )
        session.add(controller)
        await session.flush()
        await session.refresh(controller)
        return controller

    async def get(
        self, session: AsyncSession, tenant_id: str, controller_id: str
    ) -> AgentController | None:
        result = await session.execute(
            select(AgentController).where(
                AgentController.tenant_id == tenant_id,
                AgentController.id == controller_id,
            )
        )
        return result.scalar_one_or_none()

    async def held_states(
        self, session: AsyncSession, tenant_id: str, controller_ids: Sequence[str]
    ) -> dict[str, HeldControllerState]:
        """Each of the tenant's `controller_ids` that still has a row: its
        assignment revision, whether it is revoked, and whether its owner is
        suspended, in one query."""
        result = await session.execute(
            select(
                AgentController.id,
                AgentController.assignment_revision,
                AgentController.revoked_at.is_not(None),
                User.suspended_at.is_not(None),
            )
            .outerjoin(User, User.id == AgentController.owner_id)
            .where(
                AgentController.tenant_id == tenant_id,
                AgentController.id.in_(controller_ids),
            )
        )
        return {
            controller_id: HeldControllerState(
                assignment_revision=revision,
                revoked=bool(revoked),
                owner_suspended=bool(suspended),
            )
            for controller_id, revision, revoked, suspended in result.all()
        }

    async def locked(
        self, session: AsyncSession, tenant_id: str, controller_id: str
    ) -> AgentController | None:
        """The controller, its row locked until the caller's transaction ends,
        and read afresh: two changes to it take turns, and the second sees
        what the first left."""
        result = await session.execute(
            select(AgentController)
            .where(
                AgentController.tenant_id == tenant_id,
                AgentController.id == controller_id,
            )
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        return result.scalar_one_or_none()

    async def lock_same_device(
        self,
        session: AsyncSession,
        tenant_id: str,
        *,
        owner_id: str,
        kind: str,
        device_hash: str,
    ) -> list[AgentController]:
        """The owner's controllers of `kind` in the workspace on the machine
        and account `device_hash` names, not revoked, each row locked until
        the caller's transaction ends and read afresh: two controllers
        enrolling on the same device take turns."""
        result = await session.execute(
            select(AgentController)
            .where(
                AgentController.tenant_id == tenant_id,
                AgentController.owner_id == owner_id,
                AgentController.kind == kind,
                AgentController.device_hash == device_hash,
                AgentController.revoked_at.is_(None),
                AgentController.api_key_id.is_not(None),
            )
            .order_by(AgentController.id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        return list(result.scalars().all())

    async def take_over(
        self,
        session: AsyncSession,
        controller: AgentController,
        *,
        api_key_id: str,
        platform: dict[str, Any],
        version: str,
        public_key: dict[str, Any] | None,
    ) -> None:
        """Hand a locked controller (`lock_same_device`) to a new process on
        the same device: its credential and sealing key, and none of what the
        old process last reported. Its id, name, description and agents stay."""
        controller.api_key_id = api_key_id
        controller.platform = platform
        controller.version = version
        controller.public_key = public_key
        controller.status = None
        controller.status_seq = None
        await session.flush()

    async def get_by_api_key(
        self, session: AsyncSession, tenant_id: str, api_key_id: str
    ) -> AgentController | None:
        result = await session.execute(
            select(AgentController).where(
                AgentController.tenant_id == tenant_id,
                AgentController.api_key_id == api_key_id,
            )
        )
        return result.scalar_one_or_none()

    async def list_for_owner(
        self, session: AsyncSession, tenant_id: str, owner_id: str
    ) -> list[AgentController]:
        result = await session.execute(
            select(AgentController)
            .where(
                AgentController.tenant_id == tenant_id,
                AgentController.owner_id == owner_id,
            )
            .order_by(AgentController.created_at, AgentController.id)
        )
        return list(result.scalars().all())

    async def list_for_tenant(
        self, session: AsyncSession, tenant_id: str
    ) -> list[AgentController]:
        """Every controller in the workspace, whoever owns it."""
        result = await session.execute(
            select(AgentController)
            .where(AgentController.tenant_id == tenant_id)
            .order_by(AgentController.created_at, AgentController.id)
        )
        return list(result.scalars().all())

    async def update_details(
        self,
        session: AsyncSession,
        tenant_id: str,
        controller_id: str,
        changes: dict[str, str | None],
    ) -> AgentController:
        """Set the controller's `name` and/or `description` and return the row."""
        unknown = set(changes) - {"name", "description"}
        if unknown:
            raise ValueError(f"Not editable on a controller: {sorted(unknown)}")
        controller = await self.get(session, tenant_id, controller_id)
        if controller is None:
            raise LookupError(f"No such controller: {controller_id}")
        for key, value in changes.items():
            setattr(controller, key, value)
        await session.flush()
        await session.refresh(controller)
        return controller

    async def set_public_key(
        self,
        session: AsyncSession,
        tenant_id: str,
        controller_id: str,
        public_key: dict[str, Any],
    ) -> AgentController:
        """Record the key provider logins are sealed to, and return the row."""
        controller = await self.get(session, tenant_id, controller_id)
        if controller is None:
            raise LookupError(f"No such controller: {controller_id}")
        controller.public_key = public_key
        await session.flush()
        await session.refresh(controller)
        return controller

    async def sealed_login(
        self, session: AsyncSession, tenant_id: str, controller_id: str, provider: str
    ) -> SealedProviderLogin | None:
        result = await session.execute(
            select(SealedProviderLogin).where(
                SealedProviderLogin.tenant_id == tenant_id,
                SealedProviderLogin.controller_id == controller_id,
                SealedProviderLogin.provider == provider,
            )
        )
        return result.scalar_one_or_none()

    async def sealed_logins(
        self, session: AsyncSession, tenant_id: str, controller_id: str
    ) -> list[SealedProviderLogin]:
        rows = await session.scalars(
            select(SealedProviderLogin)
            .where(
                SealedProviderLogin.tenant_id == tenant_id,
                SealedProviderLogin.controller_id == controller_id,
            )
            .order_by(SealedProviderLogin.provider)
        )
        return list(rows)

    async def put_sealed_login(
        self,
        session: AsyncSession,
        tenant_id: str,
        controller_id: str,
        provider: str,
        sealed: dict[str, Any],
        sealed_by: str,
    ) -> SealedProviderLogin:
        """Store the controller's login for `provider`, replacing any before it
        under the next revision, and return the row."""
        statement = (
            insert(SealedProviderLogin)
            .values(
                tenant_id=tenant_id,
                controller_id=controller_id,
                provider=provider,
                revision=1,
                sealed=sealed,
                sealed_by=sealed_by,
            )
            .on_conflict_do_update(
                index_elements=["controller_id", "provider"],
                set_={
                    "revision": SealedProviderLogin.revision + 1,
                    "sealed": sealed,
                    "sealed_by": sealed_by,
                    "updated_at": func.now(),
                },
            )
        )
        await session.execute(statement)
        row = await self.sealed_login(session, tenant_id, controller_id, provider)
        if row is None:
            raise LookupError(
                f"The {provider} login for {controller_id} was not stored"
            )
        await session.refresh(row)
        return row

    async def replace_sealed_login(
        self,
        session: AsyncSession,
        tenant_id: str,
        controller_id: str,
        provider: str,
        sealed: dict[str, Any],
        replaces: int,
        sealed_by: str,
    ) -> SealedProviderLogin | None:
        """Store `sealed` under the next revision only while the login is still
        at revision `replaces` and `sealed_by`'s, keeping who gave it; None when
        it isn't (another login was given or it was withdrawn since)."""
        result = await session.execute(
            update(SealedProviderLogin)
            .where(
                SealedProviderLogin.tenant_id == tenant_id,
                SealedProviderLogin.controller_id == controller_id,
                SealedProviderLogin.provider == provider,
                SealedProviderLogin.revision == replaces,
                SealedProviderLogin.sealed_by == sealed_by,
            )
            .values(
                revision=SealedProviderLogin.revision + 1,
                sealed=sealed,
                updated_at=func.now(),
            )
            .returning(SealedProviderLogin.revision)
            .execution_options(synchronize_session=False)
        )
        if result.scalar_one_or_none() is None:
            return None
        row = await self.sealed_login(session, tenant_id, controller_id, provider)
        if row is not None:
            await session.refresh(row)
        return row

    async def delete_sealed_logins(
        self,
        session: AsyncSession,
        tenant_id: str,
        controller_id: str,
        provider: str | None,
    ) -> int:
        """Delete the controller's login for `provider`, or every one of its
        logins when `provider` is None. Returns how many went."""
        statement = delete(SealedProviderLogin).where(
            SealedProviderLogin.tenant_id == tenant_id,
            SealedProviderLogin.controller_id == controller_id,
        )
        if provider is not None:
            statement = statement.where(SealedProviderLogin.provider == provider)
        result = await session.execute(statement)
        return int(result.rowcount or 0)  # type: ignore[attr-defined]

    async def bump_assignment_revision(
        self, session: AsyncSession, tenant_id: str, controller_id: str
    ) -> int:
        """Increment and return the controller's assignment revision.

        In SQL rather than read-modify-write, so two changes landing together
        each get a revision of their own.
        """
        result = await session.execute(
            update(AgentController)
            .where(
                AgentController.tenant_id == tenant_id,
                AgentController.id == controller_id,
            )
            .values(assignment_revision=AgentController.assignment_revision + 1)
            .returning(AgentController.assignment_revision)
            .execution_options(synchronize_session=False)
        )
        revision = result.scalar_one_or_none()
        if revision is None:
            raise LookupError(f"No such controller: {controller_id}")
        return int(revision)

    async def lock_previous_report(
        self, session: AsyncSession, tenant_id: str, controller_id: str
    ) -> tuple[datetime | None, dict[str, Any] | None]:
        """When the controller's last accepted report arrived, and that report,
        with the row locked until the caller's transaction ends, so two reports
        racing each other can't both count from the same moment."""
        row = (
            await session.execute(
                select(AgentController.last_seen_at, AgentController.status)
                .where(
                    AgentController.tenant_id == tenant_id,
                    AgentController.id == controller_id,
                )
                .with_for_update()
            )
        ).one_or_none()
        if row is None:
            return None, None
        return row[0], row[1]

    async def record_status(
        self,
        session: AsyncSession,
        tenant_id: str,
        controller_id: str,
        *,
        seq: int,
        status: dict[str, Any],
        version: str,
        features: list[str] | None,
        platform: dict[str, Any],
        device_hash: str | None,
        seen_at: datetime,
    ) -> bool:
        """Store a status report unless one at or past `seq` is already stored.
        A `device_hash` replaces the one kept, so a controller enrolled before
        it could say, or whose data moved to another machine, is matched by
        where it runs now; None leaves the kept one as it is.

        Returns whether it was stored. The comparison is in the `UPDATE`
        itself, so two reports racing each other cannot leave the older one
        standing.
        """
        values: dict[str, Any] = {
            "status": status,
            "status_seq": seq,
            "last_seen_at": seen_at,
            "version": version,
            "features": features,
            "platform": platform,
        }
        if device_hash is not None:
            values["device_hash"] = device_hash
        result = await session.execute(
            update(AgentController)
            .where(
                AgentController.tenant_id == tenant_id,
                AgentController.id == controller_id,
                or_(
                    AgentController.status_seq.is_(None),
                    AgentController.status_seq < seq,
                ),
            )
            .values(**values)
            .returning(AgentController.id)
            .execution_options(synchronize_session=False)
        )
        return result.scalar_one_or_none() is not None

    async def record_connected(
        self,
        session: AsyncSession,
        tenant_id: str,
        controller_id: str,
        *,
        connection_id: str,
        process_id: str,
        connected_at: datetime,
    ) -> bool:
        """Record that the controller's socket attached to this connection,
        held by this process. Written only while the row names this
        connection as the one the controller opened last (`record_opened`),
        held by this process, so an attach to an earlier connection whose
        write lands late leaves the newer one standing. A row naming no
        opened connection was never opened through a process that records
        opens, and is written as it always was. Returns whether the row was
        written. `updated_at` is left alone: connecting is not an edit."""
        result = await session.execute(
            update(AgentController)
            .where(
                AgentController.tenant_id == tenant_id,
                AgentController.id == controller_id,
                or_(
                    AgentController.open_connection_id.is_(None),
                    and_(
                        AgentController.open_connection_id == connection_id,
                        AgentController.open_process_id == process_id,
                    ),
                ),
            )
            .values(
                connection_id=connection_id,
                connection_process_id=process_id,
                connected_at=connected_at,
                disconnected_at=None,
                disconnect_reason=None,
                updated_at=AgentController.updated_at,
            )
            .returning(AgentController.id)
            .execution_options(synchronize_session=False)
        )
        return result.scalar_one_or_none() is not None

    async def record_disconnected(
        self,
        session: AsyncSession,
        tenant_id: str,
        controller_id: str,
        *,
        connection_id: str,
        process_id: str,
        disconnected_at: datetime,
        reason: str,
        resume_cursors: dict[str, int | None],
    ) -> bool:
        """Record that the controller's socket on this connection went, and
        why. Written only while the row still names this connection held by
        this process, so a process closing a connection the controller has
        since replaced, or reattached through another process, leaves the
        newer one standing. Where the connection's stream resumes each agent is
        kept with it, for whichever process the socket reattaches to. Returns
        whether the row was written."""
        result = await session.execute(
            update(AgentController)
            .where(
                AgentController.tenant_id == tenant_id,
                AgentController.id == controller_id,
                AgentController.connection_id == connection_id,
                AgentController.connection_process_id == process_id,
            )
            .values(
                disconnected_at=disconnected_at,
                disconnect_reason=reason,
                updated_at=AgentController.updated_at,
            )
            .returning(AgentController.id)
            .execution_options(synchronize_session=False)
        )
        written = result.scalar_one_or_none() is not None
        if written:
            await session.execute(
                update(AgentController)
                .where(
                    AgentController.tenant_id == tenant_id,
                    AgentController.id == controller_id,
                    AgentController.open_connection_id == connection_id,
                )
                .values(
                    open_cursors=resume_cursors,
                    updated_at=AgentController.updated_at,
                )
                .execution_options(synchronize_session=False)
            )
        return written

    async def record_opened(
        self,
        session: AsyncSession,
        tenant_id: str,
        controller_id: str,
        *,
        connection_id: str,
        generation: int,
        process_id: str,
        resume_cursors: dict[str, int | None],
    ) -> None:
        """Record the connection the controller just opened through this
        process, so whichever process its socket reaches can hold it. Its
        socket attaching is recorded separately (`record_connected`): opened
        is not connected."""
        await session.execute(
            update(AgentController)
            .where(
                AgentController.tenant_id == tenant_id,
                AgentController.id == controller_id,
            )
            .values(
                open_connection_id=connection_id,
                open_generation=generation,
                open_process_id=process_id,
                open_cursors=resume_cursors,
                updated_at=AgentController.updated_at,
            )
            .execution_options(synchronize_session=False)
        )

    async def record_taken_up(
        self,
        session: AsyncSession,
        tenant_id: str,
        controller_id: str,
        *,
        connection_id: str,
        process_id: str,
    ) -> bool:
        """Record that this process now holds the connection the controller
        last opened. Written only while it is still that connection. Returns
        whether it was."""
        result = await session.execute(
            update(AgentController)
            .where(
                AgentController.tenant_id == tenant_id,
                AgentController.id == controller_id,
                AgentController.open_connection_id == connection_id,
            )
            .values(open_process_id=process_id, updated_at=AgentController.updated_at)
            .returning(AgentController.id)
            .execution_options(synchronize_session=False)
        )
        return result.scalar_one_or_none() is not None

    async def connections(
        self, session: AsyncSession, tenant_id: str
    ) -> tuple[list[ControllerConnection], Fingerprint]:
        """The connection columns of every controller of the tenant that has
        opened a connection, and the fingerprint of those rows, from one
        statement and so one snapshot. The rest of each row, its status and
        platform among them, is not read: a process reading who holds each
        socket acts on none of it."""
        result = await session.execute(
            select(
                *_CONNECTION_COLUMNS,
                func.count().over(),
                func.sum(_connection_hash()).over(),
            ).where(AgentController.tenant_id == tenant_id, _HAS_CONNECTION)
        )
        rows = result.all()
        if not rows:
            return [], (0, 0)
        return (
            [ControllerConnection(*row[: len(_CONNECTION_COLUMNS)]) for row in rows],
            (int(rows[0][-2]), int(rows[0][-1])),
        )

    async def connections_fingerprint(
        self, session: AsyncSession, tenant_id: str
    ) -> Fingerprint:
        """The fingerprint `connections` returns, without the rows."""
        result = await session.execute(
            select(func.count(), func.coalesce(func.sum(_connection_hash()), 0)).where(
                AgentController.tenant_id == tenant_id, _HAS_CONNECTION
            )
        )
        count, total = result.one()
        return int(count), int(total)

    async def set_credential(
        self,
        session: AsyncSession,
        tenant_id: str,
        controller_id: str,
        api_key_id: str | None,
    ) -> None:
        await session.execute(
            update(AgentController)
            .where(
                AgentController.tenant_id == tenant_id,
                AgentController.id == controller_id,
            )
            .values(api_key_id=api_key_id)
            .execution_options(synchronize_session=False)
        )

    async def mark_revoked(
        self,
        session: AsyncSession,
        tenant_id: str,
        controller_id: str,
        revoked_at: datetime,
        revoked_by: str | None = None,
    ) -> None:
        await session.execute(
            update(AgentController)
            .where(
                AgentController.tenant_id == tenant_id,
                AgentController.id == controller_id,
            )
            .values(revoked_at=revoked_at, api_key_id=None, revoked_by=revoked_by)
            .execution_options(synchronize_session=False)
        )

    async def clear_revoked_by(
        self, session: AsyncSession, tenant_id: str, controller_id: str
    ) -> None:
        """A later revoke for another reason: the hosted block is no longer why
        it's revoked, so no lift may wake its box."""
        await session.execute(
            update(AgentController)
            .where(
                AgentController.tenant_id == tenant_id,
                AgentController.id == controller_id,
            )
            .values(revoked_by=None)
            .execution_options(synchronize_session=False)
        )

    # ── Enrollment codes ──────────────────────────────────────────────────────

    async def create_enrollment_code(
        self,
        session: AsyncSession,
        *,
        owner_id: str,
        api_key_id: str,
        expires_at: datetime,
        machine_workspace_id: str | None,
    ) -> AgentControllerEnrollmentCode:
        code = AgentControllerEnrollmentCode(
            owner_id=owner_id,
            api_key_id=api_key_id,
            expires_at=expires_at,
            machine_workspace_id=machine_workspace_id,
        )
        session.add(code)
        await session.flush()
        return code

    async def consume_enrollment_code(
        self,
        session: AsyncSession,
        tenant_id: str,
        api_key_id: str,
        now: datetime,
    ) -> AgentControllerEnrollmentCode | None:
        """Mark the code behind `api_key_id` used, if it is unused and unexpired.

        Returns the code, or None when there is no such code or it is spent or
        expired. The conditions are in the `UPDATE`, so of two enrollments
        racing on one code exactly one gets it.
        """
        result = await session.execute(
            update(AgentControllerEnrollmentCode)
            .where(
                AgentControllerEnrollmentCode.tenant_id == tenant_id,
                AgentControllerEnrollmentCode.api_key_id == api_key_id,
                AgentControllerEnrollmentCode.used_at.is_(None),
                AgentControllerEnrollmentCode.expires_at > now,
            )
            .values(used_at=now)
            .returning(AgentControllerEnrollmentCode)
            .execution_options(synchronize_session=False)
        )
        return result.scalar_one_or_none()

    async def complete_enrollment(
        self,
        session: AsyncSession,
        tenant_id: str,
        code_id: str,
        controller_id: str,
    ) -> None:
        """Record what a used code enrolled, and detach the code's own key."""
        await session.execute(
            update(AgentControllerEnrollmentCode)
            .where(
                AgentControllerEnrollmentCode.tenant_id == tenant_id,
                AgentControllerEnrollmentCode.id == code_id,
            )
            .values(controller_id=controller_id, api_key_id=None)
            .execution_options(synchronize_session=False)
        )
