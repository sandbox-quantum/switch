"""Process-global registry for the active :class:`SkillBlobStore`.

Follows the same process-global pattern as :mod:`switch_core.skill_limits`:
``SkillStore`` resolves the active store on every call via
:func:`get_skill_blob_store` (unless a store was explicitly injected into its
constructor), so module-level ``SkillStore()`` instances follow whatever
startup configures.
"""

from __future__ import annotations

from switch_core.db.stores.skill_blob_store import (
    DefaultSkillBlobStore,
    SkillBlobStore,
)

_DEFAULT_STORE: SkillBlobStore = DefaultSkillBlobStore()
_active_store: SkillBlobStore = _DEFAULT_STORE


def get_skill_blob_store() -> SkillBlobStore:
    """Return the active skill blob store for this process."""
    return _active_store


def set_skill_blob_store(store: SkillBlobStore) -> None:
    """Install the active skill blob store for this process."""
    global _active_store
    _active_store = store


def reset_skill_blob_store() -> None:
    """Restore the default database-only skill blob store."""
    global _active_store
    _active_store = _DEFAULT_STORE
