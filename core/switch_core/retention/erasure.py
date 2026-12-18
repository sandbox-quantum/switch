"""Erasing a person from a workspace.

A workspace admin queues a request naming one or more platform identities
(`ErasureStore.queue`), and any former participants: people from a chat app
since disconnected, whose identity rows went with it. For those only their
messages, files, approval answers and direct-room names are left to erase
(`_erase_former`). A request can also name member clients, through which
people take part from Switch Console: what such a client sent is erased the
same way, and the client stays, because its account may still be in use, or
is a deleted account's, already renamed (`_erase_member`). `erasure_loop`
works the queue: for each identity it

1. deletes every message the identity sent, in every room, archived ones
   included, in batches with their attachments, bridge post mappings and the
   copies stored as events for agents, noting on the request the files those
   messages carried;
2. stops the client that stood in for them in rooms;
3. in one transaction, scrubs their name and words from approval answers and
   their name from direct rooms' names, deletes their identity row (its
   claims go by cascade), their room memberships and their client, and then
   anything they sent meanwhile;
4. tells the bridge to forget them, so writing again provisions a new
   identity, and has what its platform side keeps about them forgotten
   there. What is to forget there is on the request from the transaction
   in step 3 until it is done, so a request resumed after a restart redoes
   it; a failure there is the request's error.

Last, the request deletes the files it noted that nothing refers to any more.

Every step is safe to repeat, and a request is claimed before it is worked,
so one interrupted by a restart is resumed by the next pass and two processes
never work the same one. Whatever a step needs from an earlier one is on the
request or still in the database, never only in memory, so a resumed request
finishes what the interrupted one started. Kept: what other people wrote, including quotes and mentions of
them; copies on the chat platforms; their Switch account and membership,
which have their own actions. `docs/design/data-retention.md` covers why.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime
from typing import Protocol

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core.db.audit import AuditAction, record_audit_event
from switch_core.db.models import PersonErasure, require_tenant_id
from switch_core.db.session_scope import tenant_session
from switch_core.db.stores.erasure_store import (
    ErasureStore,
    FormerParticipant,
    Member,
    Person,
    PlatformForget,
)
from switch_core.db.stores.message_store import MessageStore
from switch_core.db.stores.retention_store import RetentionStore
from switch_core.db.tenant_lookup import tenants_with_open_erasures
from switch_core.retention.health import SweepHealth
from switch_core.tenant_context import no_tenant, tenant_scope

logger = logging.getLogger(__name__)

ERASURE_INTERVAL_SECONDS = 5.0
MESSAGE_BATCH = 1000


class ClientControl(Protocol):
    async def stop(self, client_id: str) -> None: ...

    async def delete_record(self, session: AsyncSession, client_id: str) -> None: ...


class BridgeMemory(Protocol):
    async def forget_human(
        self, bridge_id: str, external_user_id: str, transport_user_id: str
    ) -> None: ...


class ErasureService:
    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        clients: ClientControl,
        bridges: BridgeMemory,
    ) -> None:
        self._sessions = session_factory
        self._clients = clients
        self._bridges = bridges
        self._erasures = ErasureStore()
        self._messages = MessageStore()
        self._retention = RetentionStore()

    async def work_once(self, now: datetime) -> PersonErasure | None:
        """Claim the bound tenant's oldest pending request and work it to its
        end. Returns it as finished, done or failed, or None if there was none.

        A failure before an identity's rows are deleted marks the request
        failed, with the error, and leaves that identity in place to be queued
        again. A bridge that could not forget an identity on its platform side
        fails it too, once every identity is done: the identity is gone, so
        that is the only place it is said. A resumed request first redoes the
        platform forgets the stopped one left on it. Counts are added in the
        transaction that did the work, so a request resumed after a restart
        reports everything it deleted.

        Once everything in Switch is erased the audit log records the
        request as completed, with its counts and the number of identities
        whose platform still has what it kept about them
        (`left_on_platform`), even when that is what failed it.
        """
        tenant_id = require_tenant_id()
        async with tenant_session(self._sessions, tenant_id) as db, db.begin():
            erasure = await self._erasures.claim_next(db, now)
        if erasure is None:
            return None

        error: str | None = None
        left_on_platform: list[str] = []
        try:
            for forget in self._erasures.platform_forgets(erasure):
                left = await self._forget(tenant_id, erasure.id, forget)
                if left is not None:
                    left_on_platform.append(left)
            async with tenant_session(self._sessions, tenant_id) as db:
                people = await self._erasures.people_with_ids(
                    db, erasure.external_user_ids
                )
            for person in people:
                left = await self._erase(tenant_id, erasure.id, person)
                if left is not None:
                    left_on_platform.append(left)
            if erasure.former_sender_ids:
                async with tenant_session(self._sessions, tenant_id) as db:
                    former = await self._erasures.former_with_ids(
                        db, erasure.former_sender_ids
                    )
                for participant in former:
                    await self._erase_former(tenant_id, erasure.id, participant)
            if erasure.member_client_ids:
                async with tenant_session(self._sessions, tenant_id) as db:
                    members = await self._erasures.members_with_ids(
                        db, erasure.member_client_ids
                    )
                for member in members:
                    await self._erase_member(tenant_id, erasure.id, member)
        except Exception as exc:
            logger.exception("Erasure %s in tenant %s failed", erasure.id, tenant_id)
            error = f"{type(exc).__name__}: {exc}"
        # Also after a failure: the messages already deleted are gone either
        # way, and so should be the files only they carried.
        try:
            await self._delete_files(tenant_id, erasure.id)
        except Exception as exc:
            logger.exception(
                "Erasure %s in tenant %s could not delete its files",
                erasure.id,
                tenant_id,
            )
            error = error or f"{type(exc).__name__}: {exc}"
        erased_from_switch = error is None
        if left_on_platform:
            said = list(dict.fromkeys(left_on_platform))
            error = " ".join([*([error] if error else []), *said])

        async with tenant_session(self._sessions, tenant_id) as db, db.begin():
            finished = await self._erasures.finish(db, erasure.id, error=error)
            if erased_from_switch:
                await record_audit_event(
                    db,
                    tenant_id=tenant_id,
                    actor_user_id=finished.requested_by_user_id,
                    action=AuditAction.PERSON_ERASURE_COMPLETED,
                    target_type="person_erasure",
                    target_id=finished.id,
                    details={
                        "messages_deleted": finished.messages_deleted,
                        "files_deleted": finished.files_deleted,
                        "identities_erased": finished.identities_erased,
                        "left_on_platform": len(left_on_platform),
                    },
                )
        if error is None:
            logger.info(
                "Erasure %s in tenant %s done: %d identities, %d messages, %d files",
                finished.id,
                tenant_id,
                finished.identities_erased,
                finished.messages_deleted,
                finished.files_deleted,
            )
        return finished

    async def _erase(
        self, tenant_id: str, erasure_id: str, person: Person
    ) -> str | None:
        """Erase one identity. Returns what its bridge could not forget on
        its platform side, said for the request's record, or None."""
        while True:
            async with tenant_session(self._sessions, tenant_id) as db, db.begin():
                count = await self._delete_batch(
                    db, erasure_id, person.transport_user_id
                )
            if count < MESSAGE_BATCH:
                break

        # Stopping the client ends its delivery but not, by itself, a send
        # already under way. The final transaction deletes the client before
        # it looks for messages a last time: the delete waits for any insert
        # naming the client to commit, and once it has committed no insert can
        # name it, so nothing they send outlives this transaction.
        await self._clients.stop(person.client_id)
        forget = PlatformForget(
            identity_id=person.external_user_id,
            bridge_id=person.bridge_id,
            bridge_name=person.bridge_name,
            platform_user_id=person.platform_user_id,
            transport_user_id=person.transport_user_id,
        )
        async with tenant_session(self._sessions, tenant_id) as db, db.begin():
            await self._erasures.scrub_approval_answers(db, person.transport_user_id)
            await self._erasures.scrub_card_answers(db, person)
            await self._erasures.scrub_direct_rooms(db, person)
            await self._erasures.delete_identity(db, person.external_user_id)
            await self._erasures.remember_platform_forget(db, erasure_id, forget)
            await self._clients.delete_record(db, person.client_id)
            while (
                await self._delete_batch(db, erasure_id, person.transport_user_id)
                == MESSAGE_BATCH
            ):
                pass
            await self._erasures.add_progress(
                db, erasure_id, messages=0, files=0, identities=1
            )

        return await self._forget(tenant_id, erasure_id, forget)

    async def _forget(
        self, tenant_id: str, erasure_id: str, forget: PlatformForget
    ) -> str | None:
        """Have an erased identity's bridge forget them, and take that off the
        request once done. Returns what it could not forget on its platform
        side, said for the request's record, or None.

        The copy of the bridge in this process forgets them in memory. A copy
        in another process (the one holding the bridge, say) still has their
        deleted client until they next write, when it finds the client gone
        and provisions them afresh (a member listing that passes over them
        as known only drops it); one that starts later loads its people
        from the database, where they no longer are. What the platform side
        keeps (a linked device's contact) is forgotten whether or not the
        bridge runs here, and is left if that fails: the request's error,
        worded so the record still names no one."""
        try:
            await self._bridges.forget_human(
                forget.bridge_id, forget.platform_user_id, forget.transport_user_id
            )
        except Exception as exc:
            logger.error(
                "Erasure %s: bridge %s could not forget identity %s on its "
                "platform side; what it keeps there about them is left",
                erasure_id,
                forget.bridge_id,
                forget.identity_id,
                exc_info=True,
            )
            return (
                f"Erased from Switch, but the {forget.bridge_name} connection "
                "could not forget them on its platform, which still has what "
                f"it kept about them ({type(exc).__name__}). The server's log "
                "has the error."
            )
        async with tenant_session(self._sessions, tenant_id) as db, db.begin():
            await self._erasures.drop_platform_forget(
                db, erasure_id, forget.identity_id
            )
        return None

    async def _erase_former(
        self, tenant_id: str, erasure_id: str, participant: FormerParticipant
    ) -> None:
        """Erase someone whose chat app was disconnected. Their identity, client
        and memberships went with the app; what is left is their messages,
        their name on approval answers, and their name on direct rooms.

        Their messages are all that still finds them, so their names go first,
        while the rooms they wrote in can still be read off those messages: a
        request resumed after its last batch would not find them again."""
        async with tenant_session(self._sessions, tenant_id) as db, db.begin():
            room_ids = await self._erasures.rooms_sent_in(db, participant.sender_id)
            await self._erasures.scrub_approval_answers(db, participant.sender_id)
            await self._erasures.scrub_former_direct_rooms(db, participant, room_ids)
            await self._erasures.add_progress(
                db, erasure_id, messages=0, files=0, identities=1
            )
        while True:
            async with tenant_session(self._sessions, tenant_id) as db, db.begin():
                count = await self._delete_batch(db, erasure_id, participant.sender_id)
            if count < MESSAGE_BATCH:
                break

    async def _erase_member(
        self, tenant_id: str, erasure_id: str, member: Member
    ) -> None:
        """Erase what a member client sent: its messages, their files, and its
        answers to approvals. The client and its room memberships stay; a
        person whose account is still in use can go on writing."""
        while True:
            async with tenant_session(self._sessions, tenant_id) as db, db.begin():
                count = await self._delete_batch(
                    db, erasure_id, member.transport_user_id
                )
            if count < MESSAGE_BATCH:
                break
        async with tenant_session(self._sessions, tenant_id) as db, db.begin():
            await self._erasures.scrub_approval_answers(db, member.transport_user_id)
            await self._erasures.add_progress(
                db, erasure_id, messages=0, files=0, identities=1
            )

    async def _delete_files(self, tenant_id: str, erasure_id: str) -> None:
        async with tenant_session(self._sessions, tenant_id) as db, db.begin():
            files = await self._erasures.delete_remembered_files(db, erasure_id)
            await self._erasures.add_progress(
                db, erasure_id, messages=0, files=files, identities=0
            )

    async def _delete_batch(
        self, db: AsyncSession, erasure_id: str, transport_user_id: str
    ) -> int:
        deleted = await self._messages.delete_sent_by(
            db, transport_user_id=transport_user_id, limit=MESSAGE_BATCH
        )
        await self._retention.delete_bridge_mappings(db, deleted.event_ids)
        await self._retention.delete_agent_copies(db, deleted.message_keys)
        await self._erasures.remember_files(db, erasure_id, deleted.uris)
        await self._erasures.add_progress(
            db, erasure_id, messages=len(deleted.event_ids), files=0, identities=0
        )
        return len(deleted.event_ids)


async def erase_once(service: ErasureService, tenant_ids: list[str]) -> bool:
    """Work each tenant's queue to its end. Returns whether anything failed:
    a tenant's upkeep, or a request, which is left failed with its error."""
    failed = False
    for tenant_id in tenant_ids:
        with tenant_scope(tenant_id):
            try:
                while (
                    finished := await service.work_once(datetime.now(UTC))
                ) is not None:
                    failed = failed or finished.error is not None
            except Exception:
                # One tenant's failure must not stop the others' erasures.
                logger.exception("Erasure upkeep failed for tenant %s", tenant_id)
                failed = True
    return failed


async def erase_due(
    session_factory: async_sessionmaker[AsyncSession], service: ErasureService
) -> bool:
    """One pass: work the erasure queue of every tenant with a request queued
    or running. Whether it failed in any of them."""
    return await erase_once(service, await tenants_with_open_erasures(session_factory))


async def erasure_loop(
    session_factory: async_sessionmaker[AsyncSession],
    service: ErasureService,
    health: SweepHealth,
) -> None:
    """`erase_due` every few seconds, reporting each pass in `health` while
    it runs (`retention/health.py`)."""
    health.start(("erasure",))
    try:
        with no_tenant():
            while True:
                try:
                    failed = await erase_due(session_factory, service)
                except Exception:
                    logger.exception("Erasure upkeep could not list tenants")
                    failed = True
                health.record("erasure", failed=failed)
                await asyncio.sleep(ERASURE_INTERVAL_SECONDS)
    finally:
        health.stop(("erasure",))
