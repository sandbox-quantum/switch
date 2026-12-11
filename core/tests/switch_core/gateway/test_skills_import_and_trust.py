"""Tests for PR 1 step 3: chunked Switch Trust, skill import, and re-import routes."""

from __future__ import annotations

import io
import zipfile
from typing import Any
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core.db.models import (
    AuditEvent,
    Organization,
    Tenant,
    User,
    require_tenant_id,
)
from switch_core.feature_flags import SKILLS_GITHUB_IMPORT
from switch_core.gateway.auth import get_current_user
from switch_core.gateway.dependencies import (
    get_config,
    get_session,
    get_session_factory,
    get_trust_client,
)
from switch_core.gateway.skills import router as skills_router
from switch_core.skill_import import ImportedSkillDraft
from switch_core.skill_validation import extract_frontmatter_name
from switch_core.trust.client import (
    Role,
    TrustCheckResult,
    TrustClient,
    TrustFinding,
)
from switch_core.trust.skills import (
    SKILL_TRUST_CHUNK_OVERLAP,
    SKILL_TRUST_CHUNK_SIZE,
    check_skill_trust,
    chunk_skill_text,
    skills_trust_session_id,
)
from tests.switch_core.gateway.agent_route_harness import add_user


class _FakeTrustClient(TrustClient):
    def __init__(
        self,
        *,
        active: bool = True,
        outcomes: list[TrustCheckResult] | None = None,
        block_substring: str | None = None,
        redact_substring: str | None = None,
        alert_substring: str | None = None,
        error_substring: str | None = None,
    ) -> None:
        self._active = active
        self._outcomes = list(outcomes or [])
        self._block_substring = block_substring
        self._redact_substring = redact_substring
        self._alert_substring = alert_substring
        self._error_substring = error_substring
        self.calls: list[dict[str, Any]] = []

    async def is_active(self, tenant_id: str) -> bool:
        return self._active

    async def check(
        self,
        *,
        tenant_id: str,
        role: Role,
        content: str,
        room_id: str,
    ) -> TrustCheckResult:
        self.calls.append(
            {
                "tenant_id": tenant_id,
                "role": role,
                "content": content,
                "room_id": room_id,
            }
        )
        if self._outcomes:
            return self._outcomes.pop(0)
        if self._block_substring and self._block_substring in content:
            return TrustCheckResult(
                outcome="blocked",
                policy_id="pol-1",
                policy_name="No Secrets",
                findings=(
                    TrustFinding(
                        category="secrets",
                        detector_name="secret-scan",
                        severity="high",
                    ),
                ),
            )
        if self._redact_substring and self._redact_substring in content:
            return TrustCheckResult(
                outcome="redacted",
                policy_id="pol-1",
                policy_name="No PII",
                redacted_content="[REDACTED]",
                findings=(
                    TrustFinding(
                        category="pii",
                        detector_name="pii-scan",
                        severity="medium",
                    ),
                ),
            )
        if self._error_substring and self._error_substring in content:
            return TrustCheckResult(outcome="errored", policy_id=None, policy_name=None)
        if self._alert_substring and self._alert_substring in content:
            return TrustCheckResult(
                outcome="alerted",
                policy_id="pol-1",
                policy_name="Review",
                findings=(
                    TrustFinding(
                        category="prompt_injection",
                        detector_name="pi-scan",
                        severity="medium",
                    ),
                ),
            )
        return TrustCheckResult(outcome="ok", policy_id="pol-1", policy_name="Default")


def _make_zip(entries: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for name, data in entries.items():
            zf.writestr(name, data)
    return buf.getvalue()


def _build_app(
    session_factory: async_sessionmaker[AsyncSession],
    user: User,
    trust_client: TrustClient,
    config: Any = None,
) -> FastAPI:
    app = FastAPI()
    app.include_router(skills_router, prefix="/gateway")

    async def _get_session():
        async with session_factory() as s:
            yield s

    class _DefaultConfig:
        feature_flags: dict[str, bool] = {}
        deployment_kind: str = "self_hosted"

    app.dependency_overrides[get_current_user] = lambda: user
    from switch_core.db.stores.user_store import UserStore
    from switch_core.gateway.dependencies import get_user_store

    app.dependency_overrides[get_session] = _get_session
    app.dependency_overrides[get_user_store] = lambda: UserStore()
    app.dependency_overrides[get_session_factory] = lambda: session_factory
    app.dependency_overrides[get_trust_client] = lambda: trust_client
    app.dependency_overrides[get_config] = lambda: config or _DefaultConfig()
    return app


class TestChunkedSkillTrust:
    def test_chunk_skill_text_overlaps_at_20k_boundary(self) -> None:
        secret = "SECRET_TOKEN_AT_BOUNDARY"
        # Place secret straddling the 20,000-character mark.
        prefix = "a" * (SKILL_TRUST_CHUNK_SIZE - 10)
        text = prefix + secret + ("b" * 1000)
        chunks = chunk_skill_text(text)
        assert len(chunks) == 2
        assert len(chunks[0]) == SKILL_TRUST_CHUNK_SIZE
        # Chunk 2 overlaps by SKILL_TRUST_CHUNK_OVERLAP and contains the whole secret.
        assert secret in chunks[1]
        assert (
            chunks[0][-SKILL_TRUST_CHUNK_OVERLAP:]
            == chunks[1][:SKILL_TRUST_CHUNK_OVERLAP]
        )

    @pytest.mark.asyncio
    async def test_trust_blocks_secret_past_20k_and_audits_as_skill(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        tenant_id = require_tenant_id()
        client = _FakeTrustClient(block_substring="SUPER_SECRET_PAST_20K")
        big_content = ("x" * 25_000) + "SUPER_SECRET_PAST_20K"
        verdict = await check_skill_trust(
            client,
            session_factory,
            tenant_id=tenant_id,
            target_id="skill-123",
            slug="big-skill",
            title="Big Skill",
            description="desc",
            content=big_content,
            files={"notes.md": "clean companion"},
        )
        assert verdict.blocked is True
        assert verdict.status == "blocked"
        assert all(
            call["room_id"] == skills_trust_session_id(tenant_id)
            for call in client.calls
        )

        async with session_factory() as session:
            rows = list(
                await session.scalars(
                    select(AuditEvent).where(
                        AuditEvent.tenant_id == tenant_id,
                        AuditEvent.target_type == "skill",
                        AuditEvent.target_id == "skill-123",
                    )
                )
            )
            assert len(rows) == 1

    @pytest.mark.asyncio
    async def test_trust_errored_chunk_never_marks_clean_and_redacted_blocks(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        tenant_id = require_tenant_id()
        err_client = _FakeTrustClient(
            error_substring="TRIGGER_ERR", alert_substring="TRIGGER_ALERT"
        )
        err_verdict = await check_skill_trust(
            err_client,
            session_factory,
            tenant_id=tenant_id,
            target_id="skill-err",
            slug="err-skill",
            title="Err Skill",
            description="desc",
            content="# Clean main\nTRIGGER_ALERT",
            files={"sub.md": "TRIGGER_ERR"},
        )
        assert err_verdict.blocked is False
        assert err_verdict.status == "errored"
        assert err_verdict.note is not None
        assert "Switch Trust also flagged it (prompt_injection)" in err_verdict.note

        red_client = _FakeTrustClient(redact_substring="SSN-123-45-6789")
        red_verdict = await check_skill_trust(
            red_client,
            session_factory,
            tenant_id=tenant_id,
            target_id="skill-red",
            slug="red-skill",
            title="Red Skill",
            description="desc",
            content="SSN-123-45-6789",
            files={},
        )
        assert red_verdict.blocked is True
        assert red_verdict.status == "blocked"


class TestSkillImportReimportAndTrustRoutes:
    @pytest.mark.asyncio
    async def test_create_and_update_enforce_trust_verdicts(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        async with session_factory() as session:
            alice = await add_user(session, name="alice-trust")
            await session.commit()

        trust = _FakeTrustClient(
            block_substring="FORBIDDEN_SECRET",
            alert_substring="FLAG_ME",
        )
        app = _build_app(session_factory, alice, trust)
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://test"
        ) as http:
            # Blocked create -> 422 trust_blocked, nothing saved
            r_block = await http.post(
                "/gateway/skills",
                json={
                    "slug": "blocked-skill",
                    "content": "# Bad\nFORBIDDEN_SECRET\n",
                },
            )
            assert r_block.status_code == 422
            assert r_block.json()["detail"]["code"] == "trust_blocked"

            # Alerted create -> 201 with trust_status="alerted"
            r_alert = await http.post(
                "/gateway/skills",
                json={
                    "slug": "alerted-skill",
                    "content": "# Flagged\nFLAG_ME\n",
                },
            )
            assert r_alert.status_code == 201
            body = r_alert.json()
            assert body["trust_status"] == "alerted"
            assert "prompt_injection" in (body["trust_note"] or "")

            # Clean update clears alert -> trust_status="clean", trust_note=None
            r_clean = await http.patch(
                f"/gateway/skills/{body['id']}",
                json={"content": "# Clean now\nSafe body.\n"},
            )
            assert r_clean.status_code == 200
            assert r_clean.json()["trust_status"] == "clean"
            assert r_clean.json()["trust_note"] is None

    @pytest.mark.asyncio
    async def test_folder_import_rewrites_frontmatter_slug_extracts_title_and_autosuffixes(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        async with session_factory() as session:
            alice = await add_user(session, name="alice-import")
            await session.commit()

        app = _build_app(session_factory, alice, _FakeTrustClient(active=False))
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://test"
        ) as http:
            payload = {
                "source": "folder",
                "files": {
                    "SKILL.md": (
                        "---\nname: Release Checklist\ndescription: Cut a release.\n---\n"
                        "# Release Checklist Guide\n\nFollow the steps.\n"
                    ),
                    "references/guide.md": "# Ref\n",
                },
            }
            # Step 1: preview (always confirmation_required even with no skipped files)
            r1_prev = await http.post("/gateway/skills/import", json=payload)
            assert r1_prev.status_code == 200
            p1 = r1_prev.json()
            assert p1["status"] == "confirmation_required"
            assert p1["slug"] == "release-checklist"
            assert p1["title"] == "Release Checklist Guide"
            assert p1["renamed_from"] is None

            # Confirm without preview_sha256 -> 400 preview_required
            r1_nosha = await http.post(
                "/gateway/skills/import", json={**payload, "confirm": True}
            )
            assert r1_nosha.status_code == 400
            assert r1_nosha.json()["detail"]["code"] == "preview_required"

            # Confirm with matching preview_sha256 -> 201 imported
            r1 = await http.post(
                "/gateway/skills/import",
                json={
                    **payload,
                    "confirm": True,
                    "preview_sha256": p1["preview_sha256"],
                },
            )
            assert r1.status_code == 201
            d1 = r1.json()
            assert d1["status"] == "imported"
            assert d1["slug"] == "release-checklist"
            assert d1["title"] == "Release Checklist Guide"
            assert d1["renamed_from"] is None
            assert (
                extract_frontmatter_name(d1["skill"]["content"]) == "release-checklist"
            )
            assert d1["skill"]["edited_since_import"] is False

            # Second import of same slug auto-suffixes -2 and rewrites frontmatter name.
            r2_prev = await http.post("/gateway/skills/import", json=payload)
            assert r2_prev.status_code == 200
            p2 = r2_prev.json()
            assert p2["slug"] == "release-checklist-2"
            assert p2["renamed_from"] == "release-checklist"
            r2 = await http.post(
                "/gateway/skills/import",
                json={
                    **payload,
                    "confirm": True,
                    "preview_sha256": p2["preview_sha256"],
                },
            )
            assert r2.status_code == 201
            d2 = r2.json()
            assert d2["slug"] == "release-checklist-2"
            assert d2["renamed_from"] == "release-checklist"
            assert (
                extract_frontmatter_name(d2["skill"]["content"])
                == "release-checklist-2"
            )

    @pytest.mark.asyncio
    async def test_zip_import_with_skipped_files_requires_confirm(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        async with session_factory() as session:
            alice = await add_user(session, name="alice-zip")
            await session.commit()

        raw_zip = _make_zip(
            {
                "my-skill/SKILL.md": b"---\nname: zip-skill\n---\n# Zip Title\nBody\n",
                "my-skill/notes.md": b"Keep me",
                "my-skill/scripts/run.py": b"print('skip')",
            }
        )
        app = _build_app(session_factory, alice, _FakeTrustClient(active=False))
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://test"
        ) as http:
            r_preview = await http.post(
                "/gateway/skills/import",
                files={"file": ("my-skill.zip", raw_zip, "application/zip")},
                data={"confirm": "false"},
            )
            assert r_preview.status_code == 200
            p_body = r_preview.json()
            assert p_body["status"] == "confirmation_required"
            assert p_body["skill"] is None
            assert [s["path"] for s in p_body["skipped_files"]] == ["scripts/run.py"]

            # Nothing saved yet
            r_list = await http.get("/gateway/skills")
            assert r_list.json() == []

            # Confirm with stale preview_sha256 -> 409 preview_changed
            r_stale = await http.post(
                "/gateway/skills/import",
                files={"file": ("my-skill.zip", raw_zip, "application/zip")},
                data={"confirm": "true", "preview_sha256": "stale-sha"},
            )
            assert r_stale.status_code == 409
            assert r_stale.json()["detail"]["code"] == "preview_changed"

            # Confirm with matching preview_sha256 saves the skill
            r_confirm = await http.post(
                "/gateway/skills/import",
                files={"file": ("my-skill.zip", raw_zip, "application/zip")},
                data={
                    "confirm": "true",
                    "preview_sha256": p_body["preview_sha256"],
                },
            )
            assert r_confirm.status_code == 201
            c_body = r_confirm.json()
            assert c_body["status"] == "imported"
            assert c_body["skill"]["slug"] == "zip-skill"
            assert c_body["skill"]["files"] == {"notes.md": "Keep me"}

    @pytest.mark.asyncio
    async def test_reimport_always_confirms_returns_diff_edited_warning_and_gates_by_fetch_source(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        tenant_id = require_tenant_id()
        async with session_factory() as session:
            alice = await add_user(session, name="alice-reimport")
            tenant = await session.get(Tenant, tenant_id)
            assert tenant is not None
            tenant.skills_github_import_enabled = True
            if tenant.organization_id:
                org = await session.get(Organization, tenant.organization_id)
                if org is not None:
                    org.skills_github_import_enabled = True
            await session.commit()

        # Mock feature flag ON initially for GitHub import.
        from switch_core.gateway import skills as skills_mod

        class _FakeConfig:
            def __init__(self, flags: dict[str, bool]) -> None:
                self.feature_flags = flags
                self.deployment_kind = "self_hosted"

        fake_config = _FakeConfig({SKILLS_GITHUB_IMPORT: True})

        gh_draft = ImportedSkillDraft(
            slug="gh-skill",
            title="gh-skill",
            description="From GitHub",
            content="---\nname: gh-skill\n---\n# GH Skill\nV1\n",
            files={"a.md": "v1", "old.md": "drop me"},
            skipped_files=(),
            source_url="https://github.com/acme/repo/tree/main/gh-skill",
            source_kind="github",
            original_frontmatter_name="gh-skill",
        )
        monkeypatch.setattr(
            skills_mod, "fetch_github_skill", AsyncMock(return_value=gh_draft)
        )

        app = _build_app(
            session_factory, alice, _FakeTrustClient(active=False), config=fake_config
        )
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://test"
        ) as http:
            # 1. Import from GitHub succeeds (preview -> confirm) when all 3 gates are on.
            r_imp_prev = await http.post(
                "/gateway/skills/import",
                json={
                    "source": "github",
                    "url": "https://github.com/acme/repo/tree/main/gh-skill",
                },
            )
            assert r_imp_prev.status_code == 200
            r_imp = await http.post(
                "/gateway/skills/import",
                json={
                    "source": "github",
                    "url": "https://github.com/acme/repo/tree/main/gh-skill",
                    "confirm": True,
                    "preview_sha256": r_imp_prev.json()["preview_sha256"],
                },
            )
            assert r_imp.status_code == 201
            skill_id = r_imp.json()["skill"]["id"]

            # 2. Local edit (including custom Title) flips edited_since_import to True.
            r_edit = await http.patch(
                f"/gateway/skills/{skill_id}",
                json={
                    "title": "My Custom Title",
                    "content": "---\nname: gh-skill\n---\n# GH Skill\nLocal edit\n",
                },
            )
            assert r_edit.status_code == 200
            assert r_edit.json()["edited_since_import"] is True

            # 3. Turn server GitHub flag OFF -> both GitHub import and re-import are refused with 403 + structured code.
            fake_config.feature_flags = {SKILLS_GITHUB_IMPORT: False}
            for confirm_val in (False, True):
                r_imp_blocked = await http.post(
                    "/gateway/skills/import",
                    json={
                        "source": "github",
                        "url": "https://github.com/acme/repo/tree/main/gh-skill",
                        "confirm": confirm_val,
                    },
                )
                assert r_imp_blocked.status_code == 403
                assert (
                    r_imp_blocked.json()["detail"]["code"] == "github_import_disabled"
                )
                assert r_imp_blocked.json()["detail"]["disabled_by"] == "server_flag"
                r_blocked = await http.post(
                    f"/gateway/skills/{skill_id}/reimport",
                    json={"confirm": confirm_val},
                )
                assert r_blocked.status_code == 403
                assert r_blocked.json()["detail"]["code"] == "github_import_disabled"
                assert r_blocked.json()["detail"]["disabled_by"] == "server_flag"

            # 4. Same GitHub-origin skill CAN be re-imported from a folder upload while GitHub flag is OFF!
            folder_v2: dict[str, Any] = {
                "source": "folder",
                "files": {
                    "SKILL.md": "---\nname: different-upstream-name\n---\n# GH Skill V2\nV2\n",
                    "a.md": "v2",
                    "new.md": "added",
                },
                "confirm": False,
            }
            # Even with zero skipped files, re-import ALWAYS requires confirmation first.
            r_prev = await http.post(
                f"/gateway/skills/{skill_id}/reimport", json=folder_v2
            )
            assert r_prev.status_code == 200
            prev = r_prev.json()
            assert prev["status"] == "confirmation_required"
            assert prev["edited_since_import"] is True
            assert prev["renamed_from"] == "different-upstream-name"
            assert prev["diff"] == {"changed": 2, "added": 1, "removed": 1}
            assert prev["skipped_files"] == []
            assert prev["preview_sha256"]

            # Confirm without matching preview_sha256 -> 409 preview_changed
            r_mismatch = await http.post(
                f"/gateway/skills/{skill_id}/reimport",
                json={**folder_v2, "confirm": True, "preview_sha256": "wrong"},
            )
            assert r_mismatch.status_code == 409
            assert r_mismatch.json()["detail"]["code"] == "preview_changed"

            # 5. Confirm applies update in place, keeps original slug AND custom Title, resets edited_since_import.
            r_apply = await http.post(
                f"/gateway/skills/{skill_id}/reimport",
                json={
                    **folder_v2,
                    "confirm": True,
                    "preview_sha256": prev["preview_sha256"],
                },
            )
            assert r_apply.status_code == 200
            applied = r_apply.json()
            assert applied["status"] == "reimported"
            assert applied["edited_since_import"] is False
            assert applied["renamed_from"] == "different-upstream-name"
            assert applied["skill"]["id"] == skill_id
            assert applied["skill"]["slug"] == "gh-skill"
            assert applied["skill"]["title"] == "My Custom Title"
            assert extract_frontmatter_name(applied["skill"]["content"]) == "gh-skill"
            assert applied["skill"]["files"] == {"a.md": "v2", "new.md": "added"}
            assert applied["skill"]["edited_since_import"] is False

    async def test_reimport_preview_rejects_confirm_when_skill_edited_between_preview_and_confirm(
        self,
        session_factory: async_sessionmaker[AsyncSession],
    ) -> None:
        async with session_factory() as session:
            alice = await add_user(session, name="alice-race")
            await session.commit()

        trust_client = _FakeTrustClient()
        app = _build_app(session_factory, alice, trust_client)
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://test"
        ) as http:
            imp_payload = {
                "source": "folder",
                "files": {
                    "SKILL.md": "---\nname: race-skill\ndescription: v1\n---\n# V1\n"
                },
            }
            r_imp_prev = await http.post(
                "/gateway/skills/import",
                json={**imp_payload, "confirm": False},
            )
            assert r_imp_prev.status_code == 200
            r_imp = await http.post(
                "/gateway/skills/import",
                json={
                    **imp_payload,
                    "confirm": True,
                    "preview_sha256": r_imp_prev.json()["preview_sha256"],
                },
            )
            assert r_imp.status_code in (200, 201), r_imp.text
            skill_id = r_imp.json()["skill"]["id"]

            reimport_payload = {
                "source": "folder",
                "files": {
                    "SKILL.md": "---\nname: race-skill\ndescription: v2\n---\n# V2\n"
                },
                "confirm": False,
            }
            r_prev = await http.post(
                f"/gateway/skills/{skill_id}/reimport", json=reimport_payload
            )
            assert r_prev.status_code == 200
            stale_sha = r_prev.json()["preview_sha256"]

            # Edit the skill between preview and confirm.
            r_patch = await http.patch(
                f"/gateway/skills/{skill_id}",
                json={
                    "content": "---\nname: race-skill\ndescription: v1\n---\n# Local edit must survive\n"
                },
            )
            assert r_patch.status_code == 200

            # Confirm with the stale preview_sha256 -> 409 preview_changed.
            r_confirm = await http.post(
                f"/gateway/skills/{skill_id}/reimport",
                json={
                    **reimport_payload,
                    "confirm": True,
                    "preview_sha256": stale_sha,
                },
            )
            assert r_confirm.status_code == 409
            assert r_confirm.json()["detail"]["code"] == "preview_changed"

            # Verify the PATCH edit survived untouched.
            r_get = await http.get(f"/gateway/skills/{skill_id}")
            assert r_get.status_code == 200
            assert "# Local edit must survive" in r_get.json()["content"]

            # Re-previewing produces a new preview_sha256 that succeeds on confirm.
            r_prev2 = await http.post(
                f"/gateway/skills/{skill_id}/reimport", json=reimport_payload
            )
            assert r_prev2.status_code == 200
            fresh_sha = r_prev2.json()["preview_sha256"]
            assert fresh_sha != stale_sha
            r_confirm2 = await http.post(
                f"/gateway/skills/{skill_id}/reimport",
                json={
                    **reimport_payload,
                    "confirm": True,
                    "preview_sha256": fresh_sha,
                },
            )
            assert r_confirm2.status_code == 200
            assert r_confirm2.json()["status"] == "reimported"

    async def test_import_rejects_unusual_frontmatter_and_accepts_bom(
        self,
        session_factory: async_sessionmaker[AsyncSession],
    ) -> None:
        async with session_factory() as session:
            alice = await add_user(session, name="alice-fm")
            await session.commit()

        trust_client = _FakeTrustClient()
        app = _build_app(session_factory, alice, trust_client)
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://test"
        ) as http:
            bad_cases = [
                # Flow-style YAML mapping
                "---\n{name: flow-skill, description: flow desc}\n---\n# Flow\n",
                # Indented keys
                "---\n  name: indented-skill\n  description: indented desc\n---\n# Indented\n",
                # description as indented list
                "---\nname: list-desc\ndescription:\n  - one\n  - two\n---\n# List\n",
                # description as unindented list
                "---\nname: list-desc-flat\ndescription:\n- one\n- two\n---\n# List\n",
            ]
            for idx, bad_md in enumerate(bad_cases):
                r_bad = await http.post(
                    "/gateway/skills/import",
                    json={
                        "source": "folder",
                        "files": {"SKILL.md": bad_md},
                        "confirm": True,
                    },
                )
                assert r_bad.status_code == 422, (
                    f"case {idx} got {r_bad.status_code}: {r_bad.text}"
                )

            # UTF-8 BOM parses cleanly and keeps its frontmatter name (not 'imported-skill').
            bom_md = "\ufeff---\nname: bom-skill\ndescription: BOM description\n---\n# BOM Body\n"
            bom_payload = {"source": "folder", "files": {"SKILL.md": bom_md}}
            r_bom_prev = await http.post(
                "/gateway/skills/import",
                json={**bom_payload, "confirm": False},
            )
            assert r_bom_prev.status_code == 200, r_bom_prev.text
            r_bom = await http.post(
                "/gateway/skills/import",
                json={
                    **bom_payload,
                    "confirm": True,
                    "preview_sha256": r_bom_prev.json()["preview_sha256"],
                },
            )
            assert r_bom.status_code in (200, 201), r_bom.text
            skill = r_bom.json()["skill"]
            assert skill["slug"] == "bom-skill"
            assert skill["description"] == "BOM description"
            assert not skill["content"].startswith("\ufeff")
            assert "# BOM Body" in skill["content"]

    async def test_bad_import_inputs_return_4xx_and_422_strips_input_echo(
        self,
        session_factory: async_sessionmaker[AsyncSession],
    ) -> None:
        async with session_factory() as session:
            alice = await add_user(session, name="alice-bad-inp")
            await session.commit()

        class _GhOnConfig:
            feature_flags = {SKILLS_GITHUB_IMPORT: True}
            deployment_kind = "self_hosted"

        trust_client = _FakeTrustClient()
        app = _build_app(session_factory, alice, trust_client, config=_GhOnConfig())
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://test"
        ) as http:
            # 1. Reserved slug via frontmatter name: switch -> 422 (not 500)
            r1 = await http.post(
                "/gateway/skills/import",
                json={
                    "source": "folder",
                    "files": {"SKILL.md": "---\nname: switch\n---\n# Reserved\n"},
                    "confirm": False,
                },
            )
            assert r1.status_code == 422
            assert "reserved" in r1.text.lower()

            # 2. Reserved slug via folder named switch -> 422 (not 500)
            r2 = await http.post(
                "/gateway/skills/import",
                json={
                    "source": "folder",
                    "folder_name": "switch",
                    "files": {"SKILL.md": "# No frontmatter\n"},
                    "confirm": False,
                },
            )
            assert r2.status_code == 422
            assert "reserved" in r2.text.lower()

            # 3. Malformed GitHub URLs that raise ValueError in urlsplit/port -> 400 (not 500)
            for bad_url in (
                "https://github.com:abc/o/r",
                "https://[github.com/o/r",
            ):
                r_url = await http.post(
                    "/gateway/skills/import",
                    json={"source": "github", "url": bad_url, "confirm": False},
                )
                assert r_url.status_code == 400, f"{bad_url} -> {r_url.status_code}"

            # 4. Pydantic 422 on import JSON must go through public_errors (no raw input echoed)
            r_val = await http.post(
                "/gateway/skills/import",
                json={"source": "secret-bogus-input", "confirm": False},
            )
            assert r_val.status_code == 422
            assert "secret-bogus-input" not in r_val.text
            for err in r_val.json()["detail"]:
                assert "input" not in err

    async def test_stale_trust_status_hidden_after_out_of_band_edit(
        self,
        session_factory: async_sessionmaker[AsyncSession],
    ) -> None:
        from sqlalchemy import update

        from switch_core.db.models import Skill

        async with session_factory() as session:
            alice = await add_user(session, name="alice-stale-trust")
            await session.commit()

        trust_client = _FakeTrustClient(active=True)
        app = _build_app(session_factory, alice, trust_client)
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://test"
        ) as http:
            r_create = await http.post(
                "/gateway/skills",
                json={"slug": "trust-bound", "content": "# Clean content\n"},
            )
            assert r_create.status_code == 201
            skill_id = r_create.json()["id"]
            assert r_create.json()["trust_status"] == "clean"

            # Verify list endpoint also reports clean while hash matches.
            r_list1 = await http.get("/gateway/skills")
            assert r_list1.status_code == 200
            assert r_list1.json()[0]["trust_status"] == "clean"

            # Simulate an older pod updating description without updating trust_checked_sha256.
            async with session_factory() as session:
                await session.execute(
                    update(Skill)
                    .where(Skill.id == skill_id)
                    .values(description="Edited by older pod")
                )
                await session.commit()

            r_detail = await http.get(f"/gateway/skills/{skill_id}")
            assert r_detail.status_code == 200
            assert r_detail.json()["trust_status"] is None
            assert r_detail.json()["trust_note"] is None

            r_list2 = await http.get("/gateway/skills")
            assert r_list2.status_code == 200
            assert r_list2.json()[0]["trust_status"] is None

    async def test_trust_fanout_caps_concurrency_and_writes_single_audit_row(
        self,
        session_factory: async_sessionmaker[AsyncSession],
    ) -> None:
        import asyncio

        from sqlalchemy import func, select

        from switch_core.db.models import AuditEvent, require_tenant_id
        from switch_core.trust.client import TrustCheckResult, TrustFinding
        from switch_core.trust.skills import check_skill_trust

        in_flight = 0
        max_in_flight = 0

        class _SlowBlockingTrustClient:
            async def is_active(self, tenant_id: str) -> bool:
                return True

            async def check(
                self, *, tenant_id: str, role: Role, content: str, room_id: str
            ) -> TrustCheckResult:
                nonlocal in_flight, max_in_flight
                in_flight += 1
                max_in_flight = max(max_in_flight, in_flight)
                try:
                    await asyncio.sleep(0.02)
                finally:
                    in_flight -= 1
                return TrustCheckResult(
                    outcome="blocked",
                    policy_id="pol-fanout",
                    policy_name="No Secrets",
                    findings=(
                        TrustFinding(
                            category="secrets",
                            detector_name="secret-scan",
                            severity="high",
                        ),
                    ),
                )

        # ~240 KB across 12 companion files -> 14+ chunks.
        big_files = {f"part-{i:02d}.md": ("A" * 20_000) for i in range(12)}
        verdict = await check_skill_trust(
            _SlowBlockingTrustClient(),  # type: ignore[arg-type]
            session_factory,
            tenant_id=require_tenant_id(),
            target_id="skill-fanout-test",
            slug="fanout-skill",
            title="Fanout Skill",
            description="240 KB skill",
            content="# Main\n",
            files=big_files,
        )
        assert verdict.blocked is True
        assert max_in_flight <= 4
        assert max_in_flight >= 2

        async with session_factory() as session:
            audit_count = (
                await session.execute(
                    select(func.count())
                    .select_from(AuditEvent)
                    .where(AuditEvent.target_id == "skill-fanout-test")
                )
            ).scalar_one()
        assert audit_count == 1

    async def test_strict_path_validation_rejects_dotdot_and_skill_md_prefix(
        self,
    ) -> None:
        from switch_core.skill_validation import normalize_skill_file_path

        for bad in ("a/../b.md", "SKILL.md/x.md", "skill.md/nested/a.md"):
            with pytest.raises(ValueError):
                normalize_skill_file_path(bad, strict=True)

    async def test_import_skips_dotdot_and_skill_md_prefix_paths(
        self,
        session_factory: async_sessionmaker[AsyncSession],
    ) -> None:
        async with session_factory() as session:
            alice = await add_user(session, name="alice-strict-imp")
            await session.commit()

        trust_client = _FakeTrustClient()
        app = _build_app(session_factory, alice, trust_client)
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://test"
        ) as http:
            r_prev = await http.post(
                "/gateway/skills/import",
                json={
                    "source": "folder",
                    "files": {
                        "SKILL.md": "---\nname: strict-imp\ndescription: ok\n---\n# Body\n",
                        "notes.md": "good",
                        "a/../b.md": "sneaky traversal",
                        "SKILL.md/x.md": "under main",
                    },
                    "confirm": False,
                },
            )
            assert r_prev.status_code == 200, r_prev.text
            data = r_prev.json()
            included_paths = [f["path"] for f in data["files"]]
            assert included_paths == ["SKILL.md", "notes.md"]
            skipped = {(s["path"], s["reason"]) for s in data["skipped_files"]}
            assert ("a/../b.md", "invalid path") in skipped
            assert ("SKILL.md/x.md", "invalid path") in skipped

    async def test_create_rejects_complex_key_frontmatter_name_mismatch(
        self,
        session_factory: async_sessionmaker[AsyncSession],
    ) -> None:
        async with session_factory() as session:
            alice = await add_user(session, name="alice-complex-key")
            await session.commit()

        trust_client = _FakeTrustClient()
        app = _build_app(session_factory, alice, trust_client)
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://test"
        ) as http:
            complex_key_md = "---\n? name\n: other\ndescription: ok\n---\n# Body\n"
            r = await http.post(
                "/gateway/skills",
                json={"slug": "my-skill", "content": complex_key_md},
            )
            assert r.status_code == 422, r.text
            assert "match the skill slug" in r.text

    async def test_session_state_response_carries_gateway_server_declaration(
        self,
        session_factory: async_sessionmaker[AsyncSession],
    ) -> None:
        from types import SimpleNamespace

        from switch_core.gateway.auth import describe_session_state
        from switch_core.version import server_declaration

        async with session_factory() as session:
            alice = await add_user(session, name="alice-sess-decl")
            await session.commit()

        fake_cfg = SimpleNamespace(
            organizations_created_in_directory=False,
            one_organization_one_workspace=False,
            gateway_invite_email_enabled=False,
            invite_email_enabled=False,
            trust_app_url="https://app.switchagents.ai",
            gateway_support_email=None,
            deployment_kind="self_hosted",
            gateway_allow_workspace_creation=True,
            gateway_signup_mode="open",
            hosted_agents_enabled=False,
        )
        state = describe_session_state(
            fake_cfg,  # type: ignore[arg-type]
            alice,
            None,
            [],
            tenants_isolated=False,
            can_manage_connector_apps=False,
            connector_apps_in_dashboard=False,
            linked_organization=False,
            directory_organizations="not_asked",
        )
        expected = server_declaration("gateway-api")
        assert state.server.version == expected["version"]
        assert "gateway-api" in state.server.contracts
        assert state.server.contracts["gateway-api"].speaks >= 16

    async def test_reimport_returns_409_when_skill_edited_during_trust_check(
        self,
        session_factory: async_sessionmaker[AsyncSession],
    ) -> None:
        from switch_core.db.stores.skill_store import SkillStore

        async with session_factory() as session:
            alice = await add_user(session, name="alice-trust-race-edit")
            await session.commit()

        skill_id_holder: list[str] = []
        edited = False

        class _EditingDuringTrustClient(_FakeTrustClient):
            async def check(
                self,
                *,
                tenant_id: str,
                role: Any,
                content: str,
                room_id: str,
            ) -> TrustCheckResult:
                nonlocal edited
                if skill_id_holder and not edited:
                    edited = True
                    async with session_factory() as other_session:
                        await SkillStore().update_fields(
                            other_session,
                            skill_id_holder[0],
                            content="---\nname: race-trust\ndescription: v1\n---\n# Concurrent edit during Trust\n",
                        )
                        await other_session.commit()
                return await super().check(
                    tenant_id=tenant_id, role=role, content=content, room_id=room_id
                )

        trust_client = _EditingDuringTrustClient(active=True)
        app = _build_app(session_factory, alice, trust_client)
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://test"
        ) as http:
            r_create = await http.post(
                "/gateway/skills",
                json={"slug": "race-trust", "content": "# V1\n"},
            )
            assert r_create.status_code == 201
            sid = r_create.json()["id"]

            reimport_payload = {
                "source": "folder",
                "files": {
                    "SKILL.md": "---\nname: race-trust\ndescription: v2\n---\n# V2\n"
                },
                "confirm": False,
            }
            r_prev = await http.post(
                f"/gateway/skills/{sid}/reimport", json=reimport_payload
            )
            assert r_prev.status_code == 200
            sha = r_prev.json()["preview_sha256"]

            # Arm concurrent edit during Trust check on confirm.
            skill_id_holder.append(sid)
            r_conf = await http.post(
                f"/gateway/skills/{sid}/reimport",
                json={**reimport_payload, "confirm": True, "preview_sha256": sha},
            )
            assert r_conf.status_code == 409, r_conf.text
            assert r_conf.json()["detail"]["code"] == "preview_changed"

            r_get = await http.get(f"/gateway/skills/{sid}")
            assert r_get.status_code == 200
            assert "# Concurrent edit during Trust" in r_get.json()["content"]

    async def test_reimport_returns_404_when_skill_deleted_during_trust_check(
        self,
        session_factory: async_sessionmaker[AsyncSession],
    ) -> None:
        from switch_core.db.stores.skill_store import SkillStore

        async with session_factory() as session:
            alice = await add_user(session, name="alice-trust-race-del")
            await session.commit()

        skill_id_holder: list[str] = []
        deleted = False

        class _DeletingDuringTrustClient(_FakeTrustClient):
            async def check(
                self,
                *,
                tenant_id: str,
                role: Any,
                content: str,
                room_id: str,
            ) -> TrustCheckResult:
                nonlocal deleted
                if skill_id_holder and not deleted:
                    deleted = True
                    async with session_factory() as other_session:
                        await SkillStore().delete(other_session, skill_id_holder[0])
                        await other_session.commit()
                return await super().check(
                    tenant_id=tenant_id, role=role, content=content, room_id=room_id
                )

        trust_client = _DeletingDuringTrustClient(active=True)
        app = _build_app(session_factory, alice, trust_client)
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://test"
        ) as http:
            r_create = await http.post(
                "/gateway/skills",
                json={"slug": "race-del", "content": "# V1\n"},
            )
            assert r_create.status_code == 201
            sid = r_create.json()["id"]

            reimport_payload = {
                "source": "folder",
                "files": {
                    "SKILL.md": "---\nname: race-del\ndescription: v2\n---\n# V2\n"
                },
                "confirm": False,
            }
            r_prev = await http.post(
                f"/gateway/skills/{sid}/reimport", json=reimport_payload
            )
            assert r_prev.status_code == 200
            sha = r_prev.json()["preview_sha256"]

            skill_id_holder.append(sid)
            r_conf = await http.post(
                f"/gateway/skills/{sid}/reimport",
                json={**reimport_payload, "confirm": True, "preview_sha256": sha},
            )
            assert r_conf.status_code == 404, r_conf.text

    async def test_patch_allows_unchanged_legacy_files_and_rejects_new_or_changed_disallowed(
        self,
        session_factory: async_sessionmaker[AsyncSession],
    ) -> None:
        from switch_core.db.models import Skill, require_tenant_id
        from switch_core.db.stores.skill_store import SkillStore

        async with session_factory() as session:
            alice = await add_user(session, name="alice-legacy-files")
            legacy_skill = Skill(
                tenant_id=require_tenant_id(),
                slug="legacy-skill",
                title="Legacy Skill",
                description="Old MVP skill",
                owner_id=alice.id,
            )
            created = await SkillStore().create_with_files(
                session,
                legacy_skill,
                content="---\nname: legacy-skill\ndescription: Old MVP skill\n---\n# Legacy\n",
                files={"helper.py": "print('legacy')\n"},
            )
            await session.commit()
            sid = created.skill.id

        trust_client = _FakeTrustClient()
        app = _build_app(session_factory, alice, trust_client)
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://test"
        ) as http:
            # Title-only edit sending unchanged legacy helper.py -> 200 OK
            r_ok = await http.patch(
                f"/gateway/skills/{sid}",
                json={
                    "title": "Renamed Legacy Skill",
                    "files": {"helper.py": "print('legacy')\n"},
                },
            )
            assert r_ok.status_code == 200, r_ok.text
            assert r_ok.json()["title"] == "Renamed Legacy Skill"
            assert r_ok.json()["files"] == {"helper.py": "print('legacy')\n"}

            # Adding a new disallowed file -> 422
            r_new_bad = await http.patch(
                f"/gateway/skills/{sid}",
                json={
                    "files": {
                        "helper.py": "print('legacy')\n",
                        "evil.sh": "echo hi\n",
                    }
                },
            )
            assert r_new_bad.status_code == 422, r_new_bad.text

            # Changing the content of the legacy disallowed file -> 422
            r_mod_bad = await http.patch(
                f"/gateway/skills/{sid}",
                json={"files": {"helper.py": "print('modified')\n"}},
            )
            assert r_mod_bad.status_code == 422, r_mod_bad.text

            # Raw traversal path `a/../b.md` must be rejected with 422 (not silently normalized)
            r_dotdot = await http.patch(
                f"/gateway/skills/{sid}",
                json={
                    "files": {
                        "helper.py": "print('legacy')\n",
                        "a/../b.md": "# traversal\n",
                    }
                },
            )
            assert r_dotdot.status_code == 422, r_dotdot.text
