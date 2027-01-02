"""Official Switch Apps catalog: global storage + lazy per-workspace sync.

Official apps (`buzz-but-switch`, `designs`, `grok-bot-but-switch`, `studio`)
are synced once into the global `official_app_releases`, `official_app_files`,
and `official_app_blobs` tables (zero per-workspace blob duplication).

When any workspace with Apps enabled lists its apps, `ensure_workspace_materialized`
idempotently:
- Creates workspace `App` rows for each current official release not in
  `hidden_official_apps`, setting `official_slug = rel.slug` and
  `live_version = rel.version`.
- Auto-updates unpinned official apps (`official_pinned_version is None`) when
  a newer official release is published, preserving workspace `app_looks.setup`
  and look overrides.
- Adopts pre-existing apps (e.g. from pilot) with matching slug when they have
  no user-uploaded versions.
"""

from __future__ import annotations

import hashlib
import json
import logging
from pathlib import Path
from typing import TYPE_CHECKING, Any

from sqlalchemy import delete, func, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core.apps.actions import check_manifest
from switch_core.apps.apps_address import hosted_url, kept_url
from switch_core.apps.bundle import manifest_of
from switch_core.apps.files import content_type_of
from switch_core.apps.manifest import AppError
from switch_core.apps.packages import AppPackages, compute_content_hash
from switch_core.apps.service import Apps, new_secret
from switch_core.db.audit import ServerAuditAction, record_server_audit_event
from switch_core.db.models import (
    App,
    HiddenOfficialApp,
    OfficialAppBlob,
    OfficialAppFile,
    OfficialAppRelease,
    require_tenant_id,
)
from switch_core.db.stores.app_file_store import AppVersionStore, NewFile
from switch_core.db.stores.app_store import AppStore
from switch_core.tenant_context import no_tenant

if TYPE_CHECKING:
    from switch_core.keys import Keyring

logger = logging.getLogger(__name__)


def _read_app_folder(folder: Path) -> tuple[dict[str, Any], list[NewFile]]:
    """Read `<folder>/app.json` and all files under `<folder>/ui/`."""
    manifest_path = folder / "app.json"
    if not manifest_path.is_file():
        raise ValueError(f"Missing app.json in {folder}")
    raw = json.loads(manifest_path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise ValueError(f"app.json in {folder} must be a JSON object")
    ui_root = folder / "ui"
    if not (ui_root / "index.html").is_file():
        raise ValueError(f"Missing ui/index.html in {folder}")
    ui_files: list[NewFile] = []
    for file_path in sorted(ui_root.rglob("*")):
        if not file_path.is_file():
            continue
        rel = file_path.relative_to(ui_root).as_posix()
        ui_files.append(
            NewFile(
                path=rel,
                content_type=content_type_of(rel),
                data=file_path.read_bytes(),
            )
        )
    return raw, ui_files


async def sync_official_apps_from_directory(
    session_factory: async_sessionmaker[AsyncSession],
    directory: Path,
    *,
    actor_user_id: str | None = None,
) -> list[dict[str, Any]]:
    """Load every built official app folder under `directory` into the global
    catalog tables. Idempotent: skips creating a new release version when
    `content_hash` matches the current release."""
    if not directory.is_dir():
        raise FileNotFoundError(f"Official apps directory does not exist: {directory}")

    results: list[dict[str, Any]] = []
    candidates = sorted(
        p for p in directory.iterdir() if p.is_dir() and (p / "app.json").is_file()
    )
    with no_tenant():
        async with session_factory() as session:
            for folder in candidates:
                raw, ui_files = _read_app_folder(folder)
                checked = check_manifest(manifest_of(raw))
                if not checked.hosted:
                    raise ValueError(
                        f"Official app {checked.slug!r} must have screens.hosted=true"
                    )
                digest = compute_content_hash(raw, ui_files)
                current = await session.scalar(
                    select(OfficialAppRelease).where(
                        OfficialAppRelease.slug == checked.slug,
                        OfficialAppRelease.is_current.is_(True),
                    )
                )
                if current is not None and current.content_hash == digest:
                    results.append(
                        {
                            "slug": checked.slug,
                            "version": current.version,
                            "status": "unchanged",
                        }
                    )
                    continue

                max_ver = await session.scalar(
                    select(func.max(OfficialAppRelease.version)).where(
                        OfficialAppRelease.slug == checked.slug
                    )
                )
                next_ver = int(max_ver or 0) + 1

                # Upsert content-addressed global blobs.
                blobs: dict[str, bytes] = {}
                file_rows: list[dict[str, Any]] = []
                for f in ui_files:
                    sha = hashlib.sha256(f.data).hexdigest()
                    blobs[sha] = f.data
                    file_rows.append(
                        {
                            "slug": checked.slug,
                            "version": next_ver,
                            "path": f.path,
                            "sha256": sha,
                            "size": len(f.data),
                            "content_type": f.content_type,
                        }
                    )
                blob_rows = [
                    {"sha256": sha, "size": len(data), "data": data}
                    for sha, data in blobs.items()
                ]
                for start in range(0, len(blob_rows), 200):
                    await session.execute(
                        pg_insert(OfficialAppBlob)
                        .values(blob_rows[start : start + 200])
                        .on_conflict_do_nothing(
                            index_elements=[OfficialAppBlob.sha256]
                        )
                    )
                await session.execute(
                    update(OfficialAppRelease)
                    .where(
                        OfficialAppRelease.slug == checked.slug,
                        OfficialAppRelease.is_current.is_(True),
                    )
                    .values(is_current=False)
                )
                session.add(
                    OfficialAppRelease(
                        slug=checked.slug,
                        version=next_ver,
                        manifest=raw,
                        content_hash=digest,
                        is_current=True,
                    )
                )
                await session.flush()
                for start in range(0, len(file_rows), 500):
                    await session.execute(
                        pg_insert(OfficialAppFile), file_rows[start : start + 500]
                    )
                results.append(
                    {
                        "slug": checked.slug,
                        "version": next_ver,
                        "status": "published",
                        "files": len(ui_files),
                    }
                )
            await record_server_audit_event(
                session,
                actor_user_id=actor_user_id,
                action=ServerAuditAction.OFFICIAL_APPS_SYNCED,
                target_type="server",
                target_id="official_apps",
                details={"apps": results},
            )
            await session.commit()
    return results


async def ensure_workspace_official_apps(
    session: AsyncSession,
    *,
    apps: Apps,
    packages: AppPackages,
    keyring: Keyring | None,
    apps_url: str | None,
) -> bool:
    """Lazily materialize and auto-update official catalog apps in the bound
    workspace. Returns True if any workspace row was created or updated."""
    if apps_url is None or keyring is None:
        return False
    releases = list(
        await session.scalars(
            select(OfficialAppRelease).where(
                OfficialAppRelease.is_current.is_(True)
            )
        )
    )
    if not releases:
        return False

    tenant_id = require_tenant_id()
    app_store = AppStore()
    version_store = AppVersionStore()

    hidden_slugs = set(
        await session.scalars(
            select(HiddenOfficialApp.slug).where(
                HiddenOfficialApp.tenant_id == tenant_id
            )
        )
    )
    existing_by_slug = {a.slug: a for a in await app_store.list_all(session)}

    # Fast path: nothing to create or update.
    needs_work = False
    for rel in releases:
        if rel.slug in hidden_slugs:
            continue
        cur = existing_by_slug.get(rel.slug)
        if cur is None:
            needs_work = True
            break
        if cur.official_slug == rel.slug and cur.official_pinned_version is None:
            if cur.live_version != rel.version:
                needs_work = True
                break
        elif cur.official_slug is None:
            # Check for pilot adoption candidate (no custom versions uploaded).
            if await version_store.count_for_slug(session, rel.slug) == 0:
                needs_work = True
                break
    if not needs_work:
        return False

    await app_store.lock(session)
    changed = False
    for rel in releases:
        if rel.slug in hidden_slugs:
            continue
        cur = await app_store.get_by_slug(session, rel.slug)
        checked = check_manifest(manifest_of(rel.manifest))
        if cur is None:
            import uuid

            app_id = uuid.uuid4().hex
            secret = new_secret() if checked.has_store else None
            values = checked.values()
            values["urls"] = [hosted_url(apps_url, tenant_id, checked.slug)]
            if checked.kept:
                values["base_url"] = kept_url(apps_url, app_id)
            values["encrypted_secret"] = (
                keyring.encrypt(secret) if secret is not None else None
            )
            values["live_version"] = rel.version
            values["official_slug"] = rel.slug
            created = await app_store.put(
                session,
                new_id=app_id,
                slug=checked.slug,
                values=values,
                created_by=None,
            )
            await packages.keep_choices(session, created)
            changed = True
        elif cur.official_slug is None:
            if await version_store.count_for_slug(session, rel.slug) == 0:
                cur.official_slug = rel.slug
                await session.flush()
                changed = True
        elif cur.official_slug == rel.slug and cur.official_pinned_version is None:
            if cur.live_version != rel.version:
                values = checked.values()
                values["urls"] = [hosted_url(apps_url, tenant_id, checked.slug)]
                if checked.kept:
                    values["base_url"] = kept_url(apps_url, cur.id)
                encrypted = cur.encrypted_secret
                if checked.has_store and encrypted is None:
                    encrypted = keyring.encrypt(new_secret())
                elif not checked.has_store:
                    encrypted = None
                values["encrypted_secret"] = encrypted
                values["live_version"] = rel.version
                values["official_slug"] = rel.slug
                updated = await app_store.put(
                    session,
                    new_id=cur.id,
                    slug=checked.slug,
                    values=values,
                    created_by=cur.created_by,
                )
                await packages.keep_choices(session, updated)
                changed = True
    if changed:
        await session.commit()
        apps.written()
    return changed


async def hide_official_app(
    session: AsyncSession, slug: str, *, user_id: str, apps: Apps
) -> None:
    """Hide an official app from this workspace and remove its materialized row."""
    tenant_id = require_tenant_id()
    app = await apps.find(session, slug)
    if app is None or app.official_slug is None:
        raise AppError(
            404,
            "NO_SUCH_OFFICIAL_APP",
            f"There is no official app {slug!r} in this workspace.",
        )
    await session.execute(
        pg_insert(HiddenOfficialApp)
        .values(tenant_id=tenant_id, slug=slug, hidden_by=user_id)
        .on_conflict_do_nothing(
            index_elements=[HiddenOfficialApp.tenant_id, HiddenOfficialApp.slug]
        )
    )
    await apps.remove(session, slug)


async def restore_official_app(
    session: AsyncSession,
    slug: str,
    *,
    apps: Apps,
    packages: AppPackages,
    keyring: Keyring,
    apps_url: str | None,
) -> App:
    """Unhide an official app and re-materialize it immediately."""
    tenant_id = require_tenant_id()
    await session.execute(
        delete(HiddenOfficialApp).where(
            HiddenOfficialApp.tenant_id == tenant_id,
            HiddenOfficialApp.slug == slug,
        )
    )
    await session.flush()
    await ensure_workspace_official_apps(
        session, apps=apps, packages=packages, keyring=keyring, apps_url=apps_url
    )
    return await apps.get(session, slug)


async def list_hidden_official_apps(session: AsyncSession) -> list[dict[str, Any]]:
    """Hidden official apps in the bound workspace, with catalog name/description."""
    tenant_id = require_tenant_id()
    hidden = list(
        await session.scalars(
            select(HiddenOfficialApp).where(
                HiddenOfficialApp.tenant_id == tenant_id
            )
        )
    )
    if not hidden:
        return []
    slugs = [h.slug for h in hidden]
    releases = {
        r.slug: r
        for r in await session.scalars(
            select(OfficialAppRelease).where(
                OfficialAppRelease.slug.in_(slugs),
                OfficialAppRelease.is_current.is_(True),
            )
        )
    }
    out: list[dict[str, Any]] = []
    for h in hidden:
        rel = releases.get(h.slug)
        manifest = rel.manifest if rel is not None else {}
        out.append(
            {
                "slug": h.slug,
                "name": str(manifest.get("name", h.slug)),
                "description": manifest.get("description"),
                "hiddenAt": h.hidden_at.isoformat(),
            }
        )
    return sorted(out, key=lambda x: x["name"].lower())
