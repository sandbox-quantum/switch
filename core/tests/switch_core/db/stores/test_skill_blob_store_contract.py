"""What a skill blob store does, whichever store it is.

A skill's files are kept by their SHA-256, one copy per workspace: the bytes
either in the database row, or in S3 with the row as their index. The code
that saves and reads skills does not know which, so what it relies on is
written once here and run against each: the database store, and the S3 store
over an in-memory object client.

What only the S3 store does (an object that is missing, corrupt or out of
reach, deadlines, the delete queue, orphans) is in
`tests/switch_core/test_skill_s3_store.py` and
`tests/switch_core/test_skill_s3_deletion.py`.
"""

from __future__ import annotations

import hashlib
import uuid

import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core.db.models import Skill, SkillBlob, Tenant, require_tenant_id
from switch_core.db.stores.skill_blob_store import (
    DefaultSkillBlobStore,
    SkillBlobStore,
)
from switch_core.db.stores.skill_store import SkillStore
from switch_core.skill_object_client import InMemoryObjectClient
from switch_core.tenant_context import tenant_scope
from tests.switch_core.gateway.agent_route_harness import add_user

_SCRIPT = b"#!/bin/sh\necho collect\n"


@pytest.fixture(params=["database", "s3"])
def store(request: pytest.FixtureRequest) -> SkillBlobStore:
    if request.param == "database":
        return DefaultSkillBlobStore()
    return DefaultSkillBlobStore(
        write_mode="s3",
        object_client=InMemoryObjectClient(),
        key_prefix="contract",
        cache_max_bytes=1024 * 1024,
    )


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


async def _put(
    store: SkillBlobStore,
    session_factory: async_sessionmaker[AsyncSession],
    data: bytes,
) -> str:
    async with session_factory() as session:
        digest, _size = await store.put_blob(session, data)
        await session.commit()
    return digest


async def _read(
    store: SkillBlobStore,
    session_factory: async_sessionmaker[AsyncSession],
    digest: str,
) -> bytes | None:
    async with session_factory() as session:
        return await store.get_blob(session, digest)


async def test_bytes_are_read_back_by_their_sha256(
    store: SkillBlobStore, session_factory: async_sessionmaker[AsyncSession]
) -> None:
    async with session_factory() as session:
        digest, size = await store.put_blob(session, _SCRIPT)
        await session.commit()
    assert (digest, size) == (_sha256(_SCRIPT), len(_SCRIPT))

    never_stored = _sha256(b"never stored")
    async with session_factory() as session:
        assert await store.get_blob(session, digest) == _SCRIPT
        assert await store.get_blob(session, never_stored) is None
        # A digest nobody stored is left out, not answered with nothing.
        assert await store.get_blobs(session, [digest, never_stored]) == {
            digest: _SCRIPT
        }


async def test_the_same_bytes_twice_are_one_blob(
    store: SkillBlobStore, session_factory: async_sessionmaker[AsyncSession]
) -> None:
    first = await _put(store, session_factory, _SCRIPT)
    items = [b"notes", _SCRIPT, b"notes"]
    async with session_factory() as session:
        # Answered in the order given, a repeat and one already stored too.
        assert await store.put_blobs(session, items) == [
            (_sha256(item), len(item)) for item in items
        ]
        await session.commit()

    async with session_factory() as session:
        rows = await session.execute(
            select(SkillBlob.content_sha256, func.count())
            .where(SkillBlob.tenant_id == require_tenant_id())
            .group_by(SkillBlob.content_sha256)
        )
        assert dict(rows.all()) == {first: 1, _sha256(b"notes"): 1}
    assert await _read(store, session_factory, first) == _SCRIPT


async def test_another_workspace_has_its_own_copy_or_none(
    store: SkillBlobStore, session_factory: async_sessionmaker[AsyncSession]
) -> None:
    # This workspace's copy is one a skill uses.
    async with session_factory() as session:
        ada = await add_user(session, name="ada-two-workspaces")
        await SkillStore(blob_store=store).create_with_files(
            session,
            Skill(owner_id=ada.id, slug="collect", title="Collect"),
            content="# Steps\n\nRun it.\n",
            files={"scripts/collect.sh": _SCRIPT.decode()},
        )
        await session.commit()
    digest = _sha256(_SCRIPT)
    # Read it here first, so a store that remembers what it read has it.
    assert await _read(store, session_factory, digest) == _SCRIPT

    other = str(uuid.uuid4())
    async with session_factory() as session:
        session.add(Tenant(id=other, name="Other", slug=f"other-{other[:8]}"))
        await session.commit()

    with tenant_scope(other):
        async with session_factory() as session:
            assert await store.get_blob(session, digest) is None
            assert await store.get_blobs(session, [digest]) == {}
        # The other workspace stores the same bytes, twice, then drops them:
        # no skill of its own uses them.
        assert await _put(store, session_factory, _SCRIPT) == digest
        assert await _put(store, session_factory, _SCRIPT) == digest
        assert await _read(store, session_factory, digest) == _SCRIPT
        async with session_factory() as session:
            assert await store.delete_unreferenced_blobs(session, [digest]) == 1
            await session.commit()
        assert await _read(store, session_factory, digest) is None

    # This workspace's copy was never the other's to drop.
    assert await _read(store, session_factory, digest) == _SCRIPT


async def test_delete_takes_only_what_no_skill_file_uses(
    store: SkillBlobStore, session_factory: async_sessionmaker[AsyncSession]
) -> None:
    text = "# Steps\n\nRun it.\n"
    async with session_factory() as session:
        ada = await add_user(session, name="ada-blobs")
        await SkillStore(blob_store=store).create_with_files(
            session,
            Skill(owner_id=ada.id, slug="collect", title="Collect"),
            content=text,
            files={"scripts/collect.sh": _SCRIPT.decode()},
        )
        loose, _size = await store.put_blob(session, b"left by an earlier save")
        await session.commit()
    used = [_sha256(text.encode()), _sha256(_SCRIPT)]

    async with session_factory() as session:
        candidates = [*used, loose, _sha256(b"never stored")]
        # The count is of what was deleted, not of what was asked about.
        assert await store.delete_unreferenced_blobs(session, candidates) == 1
        await session.commit()

    async with session_factory() as session:
        assert await store.get_blobs(session, [*used, loose]) == {
            used[0]: text.encode(),
            used[1]: _SCRIPT,
        }


async def test_a_put_that_is_rolled_back_leaves_nothing(
    store: SkillBlobStore, session_factory: async_sessionmaker[AsyncSession]
) -> None:
    async with session_factory() as session:
        digest, _size = await store.put_blob(session, _SCRIPT)
        # Inside the transaction it is there to read.
        assert await store.get_blob(session, digest) == _SCRIPT
        await session.rollback()

    async with session_factory() as session:
        assert await store.get_blob(session, digest) is None
        assert await store.get_blobs(session, [digest]) == {}


async def test_a_delete_that_is_rolled_back_leaves_the_blob(
    store: SkillBlobStore, session_factory: async_sessionmaker[AsyncSession]
) -> None:
    digest = await _put(store, session_factory, _SCRIPT)

    # In a savepoint that is rolled back, under a transaction that commits.
    async with session_factory() as session:
        with pytest.raises(RuntimeError, match="abort the savepoint"):
            async with session.begin_nested():
                assert await store.delete_unreferenced_blobs(session, [digest]) == 1
                raise RuntimeError("abort the savepoint")
        await session.commit()
    assert await _read(store, session_factory, digest) == _SCRIPT

    # And in a transaction that is rolled back whole.
    async with session_factory() as session:
        assert await store.delete_unreferenced_blobs(session, [digest]) == 1
        await session.rollback()
    assert await _read(store, session_factory, digest) == _SCRIPT

    # Committed, it is gone.
    async with session_factory() as session:
        assert await store.delete_unreferenced_blobs(session, [digest]) == 1
        await session.commit()
    assert await _read(store, session_factory, digest) is None
