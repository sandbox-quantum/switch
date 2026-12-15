"""Process-global registry and configuration for :class:`SkillBlobStore`.

Follows the same process-global pattern as :mod:`switch_core.skill_limits`:
``SkillStore`` resolves the active store on every call via
:func:`get_skill_blob_store` (unless a store was explicitly injected into its
constructor), so module-level ``SkillStore()`` instances follow whatever
startup configures.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Literal

from switch_core.skill_object_client import (
    ObjectStorageMisconfiguredError,
    ObjectStorageUnavailableError,
    S3ObjectClient,
    build_tenant_prefix,
    normalize_skill_s3_prefix,
    probe_object_client,
    validate_skill_s3_bucket,
    validate_skill_s3_endpoint_url,
)

if TYPE_CHECKING:
    from switch_core.config import SwitchConfig
    from switch_core.db.stores.skill_blob_store import SkillBlobStore

logger = logging.getLogger(__name__)

DEFAULT_SKILL_S3_CACHE_MAX_BYTES = 64 * 1024 * 1024


@dataclass(frozen=True, slots=True)
class SkillStorageSettings:
    """Validated skill blob storage settings."""

    storage: Literal["database", "s3"] = "database"
    bucket: str | None = None
    prefix: str = ""
    region: str | None = None
    endpoint_url: str | None = None
    allow_insecure_endpoint: bool = False
    addressing_style: Literal["auto", "path", "virtual"] = "auto"
    kms_key_id: str | None = None
    cache_max_bytes: int = DEFAULT_SKILL_S3_CACHE_MAX_BYTES

    def validate(self) -> None:
        if self.storage not in ("database", "s3"):
            raise ValueError(
                f"SKILL_STORAGE must be 'database' or 's3', got {self.storage!r}."
            )
        if self.storage == "s3" and not self.bucket:
            raise ValueError("SKILL_S3_BUCKET is required when SKILL_STORAGE=s3.")
        if self.bucket:
            validate_skill_s3_bucket(self.bucket)
        if self.prefix:
            normalize_skill_s3_prefix(self.prefix)
        if self.endpoint_url:
            validate_skill_s3_endpoint_url(
                self.endpoint_url, allow_insecure=self.allow_insecure_endpoint
            )
        if self.addressing_style not in ("auto", "path", "virtual"):
            raise ValueError(
                "SKILL_S3_ADDRESSING_STYLE must be 'auto', 'path', or 'virtual', "
                f"got {self.addressing_style!r}."
            )
        if self.cache_max_bytes < 0:
            raise ValueError("SKILL_S3_CACHE_MAX_BYTES must be >= 0.")


_default_store: SkillBlobStore | None = None
_active_store: SkillBlobStore | None = None
_active_s3_client: S3ObjectClient | None = None


def _get_default_store() -> SkillBlobStore:
    global _default_store
    if _default_store is None:
        from switch_core.db.stores.skill_blob_store import DefaultSkillBlobStore

        _default_store = DefaultSkillBlobStore()
    return _default_store


def get_skill_blob_store() -> SkillBlobStore:
    """Return the active skill blob store for this process."""
    if _active_store is None:
        return _get_default_store()
    return _active_store


def set_skill_blob_store(store: SkillBlobStore) -> None:
    """Install the active skill blob store for this process."""
    global _active_store
    _active_store = store


def reset_skill_blob_store() -> None:
    """Restore the default database-only skill blob store and close any S3 pool."""
    global _active_store, _active_s3_client
    if _active_s3_client is not None:
        _active_s3_client.close()
        _active_s3_client = None
    _active_store = None


def configure_skill_storage(
    config: SwitchConfig,
    session_factory: Any = None,
) -> SkillBlobStore:
    """Configure and install the process-global skill blob store from ``config``.

    When ``SKILL_S3_BUCKET`` is unset, installs the default database-only store
    without importing ``boto3``.
    """
    global _active_store, _active_s3_client
    _ = session_factory  # Used in Step 3 for the after-commit delete worker.
    settings = getattr(config, "skill_storage_settings", None)
    if settings is None:
        settings = SkillStorageSettings()
    settings.validate()

    if _active_s3_client is not None:
        _active_s3_client.close()
        _active_s3_client = None

    if not settings.bucket:
        _active_store = None
        return _get_default_store()

    from switch_core.db.stores.skill_blob_store import DefaultSkillBlobStore

    client = S3ObjectClient(
        bucket=settings.bucket,
        region=settings.region,
        endpoint_url=settings.endpoint_url,
        addressing_style=settings.addressing_style,
        kms_key_id=settings.kms_key_id,
    )
    _active_s3_client = client
    _active_store = DefaultSkillBlobStore(
        write_mode=settings.storage,
        object_client=client,
        key_prefix=normalize_skill_s3_prefix(settings.prefix),
        cache_max_bytes=settings.cache_max_bytes,
        session_factory=session_factory,
    )
    return _active_store


async def drain_skill_storage(timeout: float | None = 5.0) -> int:
    """Drain any queued after-commit S3 skill blob deletes before shutdown/exit."""
    from switch_core.db.stores.skill_blob_store import DefaultSkillBlobStore

    store = get_skill_blob_store()
    if isinstance(store, DefaultSkillBlobStore):
        return await store.drain_deletes(timeout=timeout)
    return 0


def skill_object_storage_configured() -> bool:
    """Return True when the active skill blob store has an object client."""
    from switch_core.db.stores.skill_blob_store import DefaultSkillBlobStore

    store = get_skill_blob_store()
    return isinstance(store, DefaultSkillBlobStore) and store.object_client is not None


async def delete_workspace_skill_objects(tenant_id: str) -> int:
    """List and delete every S3 skill object under ``<prefix>/<tenant_id>/``.

    Called only AFTER the workspace's database rows have been deleted and
    committed. Returns the number of objects deleted; returns 0 if no object
    store is configured or the prefix is empty. Raises
    :class:`ObjectStorageUnavailableError` if listing or deletion fails.
    """
    from switch_core.db.stores.skill_blob_store import DefaultSkillBlobStore

    store = get_skill_blob_store()
    if not isinstance(store, DefaultSkillBlobStore) or store.object_client is None:
        return 0
    prefix = build_tenant_prefix(store.key_prefix, tenant_id)
    objects = await store.object_client.list(prefix, deadline=None)
    if not objects:
        return 0
    keys = [obj.key for obj in objects]
    failed = await store.object_client.delete_many(keys, deadline=None)
    if failed:
        raise ObjectStorageUnavailableError(
            f"Failed to delete {len(failed)} of {len(keys)} skill object(s) "
            f"for workspace {tenant_id}."
        )
    return len(keys)


async def best_effort_delete_workspace_skill_objects(tenant_id: str) -> int:
    """Best-effort list-and-delete for plain workspace deletion and account reset."""
    try:
        return await delete_workspace_skill_objects(tenant_id)
    except Exception as exc:
        logger.warning(
            "Best-effort S3 skill object cleanup failed for workspace %s "
            "(left for sweep): %s",
            tenant_id,
            exc,
        )
        return 0


async def probe_skill_storage(config: SwitchConfig) -> None:
    """Run the startup S3 probe when a bucket is configured.

    Raises :class:`ObjectStorageMisconfiguredError` on static misconfiguration
    (missing credentials, access denied, missing bucket) so startup refuses to
    proceed; logs and continues on transient unavailability (network/5xx/STS).
    """
    settings = config.skill_storage_settings
    if not settings.bucket:
        return
    from switch_core.db.stores.skill_blob_store import DefaultSkillBlobStore

    store = get_skill_blob_store()
    if not isinstance(store, DefaultSkillBlobStore) or store.object_client is None:
        logger.error(
            "SKILL_S3_BUCKET (%s) is set, but the active skill blob store has no "
            "S3 object client configured; skipping startup probe.",
            settings.bucket,
        )
        return
    try:
        await probe_object_client(store.object_client, prefix=store.key_prefix)
    except ObjectStorageMisconfiguredError:
        raise
    except ObjectStorageUnavailableError as exc:
        logger.error(
            "Skill storage S3 startup probe failed due to transient unavailability; "
            "starting anyway (skill storage requests may return 503 until recovered): %s",
            exc,
        )
