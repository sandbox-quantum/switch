"""Phase 1 Apps production-hardening tests:
- Per-org / per-workspace rollout gate (`AppsAccessGate`) & operator kill-switch
- Official Switch Apps catalog sync, lazy materialization, auto-update, pin, hide/restore
- `/apps/*` admission control (`AppsAdmissionMiddleware`)
- Phase 1 security invariants (`public_apps` default off, `trusted_urls()`,
  monotonic version allocation after deletion)
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import httpx
from fastapi import FastAPI

from switch_core.apps.access import AppsAccessGate
from switch_core.apps.admission import AppsAdmissionMiddleware
from switch_core.apps.official_catalog import (
    ensure_workspace_official_apps,
    hide_official_app,
    list_hidden_official_apps,
    restore_official_app,
    sync_official_apps_from_directory,
)
from switch_core.apps.packages import compute_content_hash
from switch_core.apps.urls import InstalledAppUrls
from switch_core.db.models import Organization, Tenant
from switch_core.db.session_scope import tenant_session
from switch_core.db.stores.app_file_store import NewFile
from switch_core.feature_flags import (
    KNOWN_FEATURE_FLAGS,
    apps_enabled,
    public_apps_enabled,
)
from switch_core.tenant_context import no_tenant
from tests.conftest import TEST_KEYRING
from tests.switch_core.apps.conftest import APPS_HOST, APPS_URL, TENANT, World
from tests.switch_core.apps.test_hosted_apps import package


class _Clock:
    def __init__(self, now: float = 1000.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now


# ── 1. Feature flags ─────────────────────────────────────────────────────────


def test_public_apps_flag_is_registered_and_off_by_default() -> None:
    assert "apps" in KNOWN_FEATURE_FLAGS
    assert "public_apps" in KNOWN_FEATURE_FLAGS
    assert apps_enabled({"apps": True}) is True
    assert public_apps_enabled({"apps": True}) is False
    assert public_apps_enabled({"apps": True, "public_apps": True}) is True


# ── 2. AppsAccessGate (4-tier precedence + kill-switch) ──────────────────────


async def test_access_gate_precedence_and_cache_invalidation(world: World) -> None:
    org_id = "org-apps-test-1"
    with no_tenant():
        async with world.factory() as session:
            session.add(Organization(id=org_id, name="Acme Org", slug="acme-org"))
            tenant = await session.get(Tenant, TENANT)
            assert tenant is not None
            tenant.organization_id = org_id
            await session.commit()

    clock = _Clock()
    # Tier 1: flag off -> disabled everywhere regardless of server default.
    off_gate = AppsAccessGate(
        world.factory,
        flag_enabled=False,
        default_rollout_mode="enabled_by_default",
        clock=clock,
    )
    off_detail = await off_gate.resolve_detail(TENANT)
    assert (off_detail.enabled, off_detail.source) == (False, "flag")

    # Tier 4: flag on + allowlist default -> disabled until explicitly enabled.
    gate = AppsAccessGate(
        world.factory,
        flag_enabled=True,
        default_rollout_mode="allowlist",
        clock=clock,
    )
    d0 = await gate.resolve_detail(TENANT)
    assert (d0.enabled, d0.source, d0.rollout_mode) == (
        False,
        "server_default",
        "allowlist",
    )

    # Tier 3: enabling the organization enables its workspace immediately.
    await gate.set_organization_enabled(
        org_id, True, actor_user_id=world.admin.id, reason="pilot wave 1"
    )
    d1 = await gate.resolve_detail(TENANT)
    assert (d1.enabled, d1.source) == (True, "organization")

    # Tier 2: explicit workspace override (False) wins over org override (True).
    await gate.set_workspace_enabled(
        TENANT, False, actor_user_id=world.admin.id, reason="opt-out"
    )
    d2 = await gate.resolve_detail(TENANT)
    assert (d2.enabled, d2.source) == (False, "workspace")

    # Clearing workspace override falls back to org override (True).
    await gate.set_workspace_enabled(
        TENANT, None, actor_user_id=world.admin.id, reason="inherit"
    )
    d3 = await gate.resolve_detail(TENANT)
    assert (d3.enabled, d3.source) == (True, "organization")

    # Clearing org override + switching rollout mode to enabled_by_default -> True.
    await gate.set_organization_enabled(
        org_id, None, actor_user_id=world.admin.id, reason="inherit"
    )
    assert await gate.is_enabled(TENANT) is False
    await gate.set_rollout_mode(
        "enabled_by_default", actor_user_id=world.admin.id, reason="GA"
    )
    d4 = await gate.resolve_detail(TENANT)
    assert (d4.enabled, d4.source, d4.rollout_mode) == (
        True,
        "server_default",
        "enabled_by_default",
    )

    # Overview lists org & workspace state cleanly.
    overview = await gate.list_rollout_overview()
    assert overview["rolloutMode"] == "enabled_by_default"
    matching_orgs = [o for o in overview["organizations"] if o["id"] == org_id]
    assert len(matching_orgs) == 1
    assert any(w["id"] == TENANT for w in matching_orgs[0]["workspaces"])


async def test_operator_kill_switch_blocks_app_actions(world: World) -> None:
    gate = AppsAccessGate(
        world.factory, flag_enabled=True, default_rollout_mode="enabled_by_default"
    )
    await gate.set_app_operator_disabled(
        TENANT,
        "playground",
        disabled=True,
        actor_user_id=world.admin.id,
        reason="incident-123",
    )
    view = (
        await world.client.get("/apps/playground", headers=world.as_user(world.bob))
    ).json()
    assert view["disabledByOperator"] is True

    # Running an action on a disabled app is refused with 403 APP_DISABLED.
    resp = await world.client.post(
        "/apps/playground/actions/new-project",
        json={"params": {"name": "Blocked"}},
        headers=world.as_user(world.bob),
    )
    assert resp.status_code == 403
    assert resp.json()["detail"]["code"] == "APP_DISABLED"

    # Re-enabling restores access.
    await gate.set_app_operator_disabled(
        TENANT,
        "playground",
        disabled=False,
        actor_user_id=world.admin.id,
        reason="resolved",
    )
    view2 = (
        await world.client.get("/apps/playground", headers=world.as_user(world.bob))
    ).json()
    assert view2["disabledByOperator"] is False


# ── 3. Official Apps catalog sync, materialization, auto-update, pin, hide ───


def _write_official_app(root: Path, slug: str, html: str) -> None:
    folder = root / slug
    (folder / "ui").mkdir(parents=True, exist_ok=True)
    manifest: dict[str, Any] = {
        "slug": slug,
        "name": f"Official {slug}",
        "description": f"Official description for {slug}",
        "screens": {"hosted": True},
        "about": {"color": "blue", "howItWorks": ["Step 1"]},
    }
    (folder / "app.json").write_text(json.dumps(manifest), encoding="utf-8")
    (folder / "ui" / "index.html").write_text(html, encoding="utf-8")


async def test_official_apps_catalog_lifecycle(
    world: World, tmp_path: Path
) -> None:
    _write_official_app(tmp_path, "buzz-demo", "<!doctype html><h1>v1</h1>")

    # Sync v1 -> published.
    r1 = await sync_official_apps_from_directory(
        world.factory, tmp_path, actor_user_id=world.admin.id
    )
    assert r1 == [
        {"slug": "buzz-demo", "version": 1, "status": "published", "files": 1}
    ]

    # Re-sync unchanged -> idempotent.
    r1_again = await sync_official_apps_from_directory(
        world.factory, tmp_path, actor_user_id=world.admin.id
    )
    assert r1_again == [
        {"slug": "buzz-demo", "version": 1, "status": "unchanged"}
    ]

    # Materialize lazily into workspace.
    async with tenant_session(world.factory, TENANT) as session:
        changed = await ensure_workspace_official_apps(
            session,
            apps=world.apps,
            packages=world.packages,
            keyring=TEST_KEYRING,
            apps_url=APPS_URL,
        )
        await session.commit()
    assert changed is True

    # Served from global official blobs on the apps host with CSP!
    page_v1 = await world.client.get(
        f"/apps/{TENANT}/buzz-demo/", headers=APPS_HOST
    )
    assert page_v1.status_code == 200, page_v1.text
    assert b"<h1>v1</h1>" in page_v1.content
    assert "content-security-policy" in page_v1.headers

    # Publish v2 -> unpinned workspace auto-updates on next materialize.
    _write_official_app(tmp_path, "buzz-demo", "<!doctype html><h1>v2</h1>")
    r2 = await sync_official_apps_from_directory(
        world.factory, tmp_path, actor_user_id=world.admin.id
    )
    assert r2[0]["version"] == 2
    assert r2[0]["status"] == "published"

    async with tenant_session(world.factory, TENANT) as session:
        changed2 = await ensure_workspace_official_apps(
            session,
            apps=world.apps,
            packages=world.packages,
            keyring=TEST_KEYRING,
            apps_url=APPS_URL,
        )
        await session.commit()
    assert changed2 is True

    page_v2 = await world.client.get(
        f"/apps/{TENANT}/buzz-demo/", headers=APPS_HOST
    )
    assert page_v2.status_code == 200
    assert b"<h1>v2</h1>" in page_v2.content

    # Pin workspace at v2, publish v3 -> workspace stays on v2.
    pin_resp = await world.client.put(
        "/apps/buzz-demo/official-pin",
        json={"pinned": True},
        headers=world.as_user(world.admin),
    )
    assert pin_resp.status_code == 200, pin_resp.text
    assert pin_resp.json()["officialPinnedVersion"] == 2

    _write_official_app(tmp_path, "buzz-demo", "<!doctype html><h1>v3</h1>")
    await sync_official_apps_from_directory(
        world.factory, tmp_path, actor_user_id=world.admin.id
    )
    async with tenant_session(world.factory, TENANT) as session:
        changed3 = await ensure_workspace_official_apps(
            session,
            apps=world.apps,
            packages=world.packages,
            keyring=TEST_KEYRING,
            apps_url=APPS_URL,
        )
        await session.commit()
    assert changed3 is False
    page_pinned = await world.client.get(
        f"/apps/{TENANT}/buzz-demo/", headers=APPS_HOST
    )
    assert b"<h1>v2</h1>" in page_pinned.content

    # Hide and restore official app.
    async with tenant_session(world.factory, TENANT) as session:
        await hide_official_app(
            session, "buzz-demo", user_id=world.admin.id, apps=world.apps
        )
        await session.commit()
        hidden = await list_hidden_official_apps(session)
        assert [h["slug"] for h in hidden] == ["buzz-demo"]
        restored = await restore_official_app(
            session,
            "buzz-demo",
            apps=world.apps,
            packages=world.packages,
            keyring=TEST_KEYRING,
            apps_url=APPS_URL,
        )
        await session.commit()
    assert restored.slug == "buzz-demo"
    assert restored.live_version == 3


# ── 4. AppsAdmissionMiddleware ───────────────────────────────────────────────


async def test_apps_admission_rate_limit_and_concurrency_caps() -> None:
    gate = asyncio.Event()
    entered = asyncio.Event()
    inner = FastAPI()

    @inner.get("/gateway/ping")
    async def gateway_ping() -> dict[str, bool]:
        return {"ok": True}

    @inner.get("/apps/fast")
    async def apps_fast() -> dict[str, bool]:
        return {"ok": True}

    @inner.get("/apps/slow")
    async def apps_slow() -> dict[str, bool]:
        entered.set()
        await gate.wait()
        return {"ok": True}

    @inner.post("/apps/upload")
    async def apps_upload() -> dict[str, bool]:
        entered.set()
        await gate.wait()
        return {"ok": True}

    clock = _Clock(500.0)
    wrapped = AppsAdmissionMiddleware(
        inner,
        max_concurrent=2,
        max_uploads=1,
        rate_per_second=1.0,
        burst=3,
        clock=clock,
    )

    transport = httpx.ASGITransport(app=wrapped)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        # Non-/apps/ path bypasses admission completely.
        for _ in range(5):
            r = await client.get("/gateway/ping")
            assert r.status_code == 200

        # Burst of 3 succeeds, 4th from same IP gets 429.
        for _ in range(3):
            r = await client.get("/apps/fast", headers={"x-forwarded-for": "1.2.3.4"})
            assert r.status_code == 200
        r4 = await client.get("/apps/fast", headers={"x-forwarded-for": "1.2.3.4"})
        assert r4.status_code == 429
        assert "retry-after" in r4.headers

        # Upload concurrency cap (max_uploads=1): 2nd concurrent POST gets 503.
        t1 = asyncio.create_task(
            client.post("/apps/upload", headers={"x-forwarded-for": "9.9.9.1"})
        )
        await entered.wait()
        r_over = await client.post(
            "/apps/upload", headers={"x-forwarded-for": "9.9.9.2"}
        )
        assert r_over.status_code == 503
        gate.set()
        res1 = await t1
        assert res1.status_code == 200


# ── 5. Security invariants (SEC-02 trusted_urls & SEC-05 monotonic versions) ─


async def test_trusted_urls_excludes_user_declared_external_urls(
    world: World,
) -> None:
    # World has 'playground' installed with external http://localhost:5174/
    # (not declared, not hosted, not official).
    urls = InstalledAppUrls(
        world.factory,
        enabled=True,
        apps_url=APPS_URL,
        clock=_Clock(),
        ttl_seconds=60.0,
    )
    all_urls = await urls.urls()
    trusted = urls.trusted_urls()
    assert "http://localhost:5174/" in all_urls
    assert "http://localhost:5174/" not in trusted
    assert f"{APPS_URL}/apps/" in trusted


async def test_version_numbers_stay_monotonic_after_deleting_latest(
    world: World,
) -> None:
    admin = world.as_user(world.admin)
    up1 = await world.client.post(
        "/apps/packages",
        files={"package": ("p.zip", package(), "application/zip")},
        headers=admin,
    )
    assert up1.status_code == 201
    assert up1.json()["version"] == 1

    up2 = await world.client.post(
        "/apps/packages",
        files={"package": ("p.zip", package(), "application/zip")},
        headers=admin,
    )
    assert up2.status_code == 201
    assert up2.json()["version"] == 2

    # Delete v2 -> next upload MUST be v3, never reusing v2 (SEC-05).
    deleted = await world.client.delete("/apps/studio/versions/2", headers=admin)
    assert deleted.status_code == 204

    up3 = await world.client.post(
        "/apps/packages",
        files={"package": ("p.zip", package(), "application/zip")},
        headers=admin,
    )
    assert up3.status_code == 201
    assert up3.json()["version"] == 3


def test_content_hash_is_deterministic() -> None:
    f1 = [NewFile("a.txt", "text/plain", b"hello"), NewFile("b.txt", "text/plain", b"world")]
    f2 = list(reversed(f1))
    assert compute_content_hash({"b": 2, "a": 1}, f1) == compute_content_hash(
        {"a": 1, "b": 2}, f2
    )
