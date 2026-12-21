"""Tests for the skill blob storage seam (Step 1: dynamic resolution and default store)."""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from types import SimpleNamespace

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core.bridges.agent.operations.callctx import CallContext, call_context
from switch_core.bridges.agent.operations.context import init_operations_protocol
from switch_core.bridges.agent.operations.skills import read_skill
from switch_core.db.models import SkillBlob, require_tenant_id
from switch_core.db.stores.agent_store import AgentStore
from switch_core.db.stores.skill_blob_store import (
    DefaultSkillBlobStore,
    SkillBlobStorageUnavailableError,
)
from switch_core.gateway.skills import (
    SkillCreateRequest,
    attach_skill_to_agent,
    create_skill,
    get_skill_store,
)
from switch_core.skill_storage import reset_skill_blob_store, set_skill_blob_store
from tests.switch_core.gateway.agent_route_harness import add_agent, add_user


class _RecordingBlobStore:
    """Delegates to ``DefaultSkillBlobStore`` while recording calls."""

    def __init__(self) -> None:
        self._inner = DefaultSkillBlobStore()
        self.put_blobs_calls: list[list[bytes]] = []
        self.get_blobs_calls: list[list[str]] = []

    async def put_blob(self, session: AsyncSession, data: bytes) -> tuple[str, int]:
        return await self._inner.put_blob(session, data)

    async def put_blobs(
        self, session: AsyncSession, items: Sequence[bytes]
    ) -> list[tuple[str, int]]:
        self.put_blobs_calls.append(list(items))
        return await self._inner.put_blobs(session, items)

    async def get_blob(
        self, session: AsyncSession, content_sha256: str
    ) -> bytes | None:
        return await self._inner.get_blob(session, content_sha256)

    async def get_blobs(
        self, session: AsyncSession, content_sha256s: Iterable[str]
    ) -> dict[str, bytes]:
        hashes = list(content_sha256s)
        self.get_blobs_calls.append(hashes)
        return await self._inner.get_blobs(session, hashes)

    async def delete_unreferenced_blobs(
        self, session: AsyncSession, candidate_sha256s: Iterable[str]
    ) -> int:
        return await self._inner.delete_unreferenced_blobs(session, candidate_sha256s)


async def test_import_time_stores_resolve_configured_blob_store(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Both module-level ``SkillStore()`` instances (gateway and ``read_skill``)
    must use whatever store ``set_skill_blob_store`` installs after import."""
    recording = _RecordingBlobStore()
    set_skill_blob_store(recording)
    try:
        async with session_factory() as session:
            alice = await add_user(session, name="seam-alice")
            agent = await add_agent(session, name="seam-bot", owner_id=alice.id)
            await session.commit()

            created = await create_skill(
                SkillCreateRequest(
                    slug="seam-check",
                    description="Verify dynamic blob store resolution.",
                    content="# Seam\nHello from the seam test.\n",
                    files={"notes/extra.md": "Extra note"},
                ),
                alice,
                session,
                get_skill_store(),
            )
            assert len(recording.put_blobs_calls) == 1
            assert len(recording.put_blobs_calls[0]) == 2

            await attach_skill_to_agent(
                agent.id,
                created.id,
                alice,
                session,
                AgentStore(),
                get_skill_store(),
            )
            await session.commit()

            recording.get_blobs_calls.clear()
            init_operations_protocol(
                SimpleNamespace(  # type: ignore[arg-type]
                    session_factory=session_factory,
                    config=SimpleNamespace(feature_flags={"skills": True}),
                )
            )
            with call_context(
                CallContext(agent_id=agent.id, session_key=None, session=None)
            ):
                res = await read_skill("seam-check")
            assert "Hello from the seam test." in res["content"]
            assert res["files"] == ["notes/extra.md"]
            assert len(recording.get_blobs_calls) >= 1
    finally:
        reset_skill_blob_store()


async def test_default_store_raises_unavailable_for_s3_rows(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Without an object client, reading an ``s3`` row raises unavailable rather
    than returning empty/None."""
    store = DefaultSkillBlobStore()
    digest = "a" * 64
    async with session_factory() as session:
        session.add(
            SkillBlob(
                tenant_id=require_tenant_id(),
                content_sha256=digest,
                storage="s3",
                data=None,
                size_bytes=42,
            )
        )
        await session.flush()

        with pytest.raises(SkillBlobStorageUnavailableError):
            await store.get_blob(session, digest)
        with pytest.raises(SkillBlobStorageUnavailableError):
            await store.get_blobs(session, [digest])
