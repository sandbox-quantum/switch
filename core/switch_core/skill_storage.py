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
    force_path_style: bool = False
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
    settings = config.skill_storage_settings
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
        force_path_style=settings.force_path_style,
        kms_key_id=settings.kms_key_id,
    )
    _active_s3_client = client
    _active_store = DefaultSkillBlobStore(
        write_mode=settings.storage,
        object_client=client,
        key_prefix=normalize_skill_s3_prefix(settings.prefix),
        cache_max_bytes=settings.cache_max_bytes,
    )
    return _active_store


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
