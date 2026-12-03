from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from switch_core.db.models import ApiKey, require_tenant_id


class ApiKeyStore:
    """The hashes of agent controllers' credentials and enrollment codes
    (`db/models.py`, `CONTROLLER_KEY_TYPE`)."""

    async def create(self, session: AsyncSession, key: ApiKey) -> None:
        session.add(key)
        await session.flush()

    async def get(self, session: AsyncSession, key_id: str) -> ApiKey | None:
        return await session.get(ApiKey, key_id)

    async def get_by_hash(self, session: AsyncSession, key_hash: str) -> ApiKey | None:
        result = await session.execute(
            select(ApiKey).where(ApiKey.key_hash == key_hash)
        )
        return result.scalar_one_or_none()

    async def get_by_user(self, session: AsyncSession, user_id: str) -> list[ApiKey]:
        """`user_id`'s keys in the bound tenant."""
        result = await session.execute(
            select(ApiKey).where(
                ApiKey.tenant_id == require_tenant_id(), ApiKey.user_id == user_id
            )
        )
        return list(result.scalars().all())

    async def delete(self, session: AsyncSession, key_id: str) -> None:
        key = await session.get(ApiKey, key_id)
        if key:
            await session.delete(key)
            await session.flush()
