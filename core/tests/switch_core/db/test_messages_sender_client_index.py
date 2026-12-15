"""Clearing a deleted client from its messages reads them through an index.

Deleting a row of `clients` sets `sender_client_id` to null on what the client
sent (`fk_messages_sender_client`). No index led on the pair it looks them up
by, so each deleted client scanned `messages` whole: seconds a client on a
table in the millions.
"""

from __future__ import annotations

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker


async def test_messages_have_an_index_on_tenant_and_sender_client(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """The foreign key's ON DELETE SET NULL looks rows up by `tenant_id` and
    `sender_client_id` together, so an index has to lead on that pair. The
    plan is not asked for: on a test's near-empty table the planner's choice
    between indexes says nothing about a table of millions."""
    async with session_factory() as session:
        found = await session.execute(
            text(
                "SELECT indexdef FROM pg_indexes "
                "WHERE tablename = 'messages' "
                "AND indexname = 'ix_messages_tenant_sender_client'"
            )
        )
        definition = found.scalar_one()

    assert "(tenant_id, sender_client_id)" in definition
    assert "sender_client_id IS NOT NULL" in definition
