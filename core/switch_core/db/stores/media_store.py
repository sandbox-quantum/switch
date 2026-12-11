from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from switch_core.db.models import MediaBlob, require_tenant_id


class MediaStore:
    async def put(self, session: AsyncSession, blob: MediaBlob) -> MediaBlob:
        session.add(blob)
        await session.flush()
        return blob

    async def get(self, session: AsyncSession, uri: str) -> MediaBlob | None:
        result = await session.execute(
            select(MediaBlob).where(
                MediaBlob.tenant_id == require_tenant_id(), MediaBlob.uri == uri
            )
        )
        return result.scalar_one_or_none()

    async def stored_bytes(self, session: AsyncSession) -> int:
        """What the bound workspace stores in files, in bytes."""
        result = await session.execute(
            select(func.coalesce(func.sum(MediaBlob.size), 0)).where(
                MediaBlob.tenant_id == require_tenant_id()
            )
        )
        return int(result.scalar_one())
