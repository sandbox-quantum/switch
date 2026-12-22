"""Server-side telemetry events for the Library skill lifecycle."""

from __future__ import annotations

import io
import json
import zipfile
from collections.abc import Awaitable, Callable
from dataclasses import asdict, dataclass
from types import SimpleNamespace
from typing import Any

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core.addressing import owner_only_policy
from switch_core.bridges.agent.agent_change_requests import apply_change_request
from switch_core.bridges.agent.operations import skills as agent_skills_module
from switch_core.bridges.agent.operations.callctx import CallContext, call_context
from switch_core.bridges.agent.operations.context import init_operations_protocol
from switch_core.bridges.agent.operations.skills import (
    attach_skill,
    detach_skill,
    save_skill,
    share_skill,
    unshare_skill,
)
from switch_core.clients.agent_admin import ChangeRequest
from switch_core.db.models import Room, Skill, TenantMember, User, require_tenant_id
from switch_core.db.stores.agent_store import AgentStore
from switch_core.db.stores.room_store import RoomStore
from switch_core.db.stores.skill_store import SkillStore
from switch_core.gateway import room_skills as room_skills_module
from switch_core.gateway import skills as skills_module
from switch_core.skills_service import skill_attach_digest
from switch_core.telemetry.attribution import attributed
from switch_core.telemetry.pseudonyms import Pseudonyms
from switch_core.telemetry.service import TelemetryService
from switch_core.telemetry.sink import TelemetryRecord
from tests.switch_core.gateway.agent_route_harness import add_agent, add_user
from tests.switch_core.gateway.test_skills_routes import _gateway_client
from tests.telemetry_records import RecordingSink, declared, recording_telemetry

_STORE = SkillStore()

_SEED_SLUG = "secret-playbook-slug"
_SEED_TITLE = "Confidential Playbook Title"
_SEED_CONTENT = f"---\nname: {_SEED_SLUG}\ndescription: Internal notes\n---\n# Secret\n"


class _SkillToolProtocol:
    """Minimal protocol stand-in carrying a real recording TelemetryService."""

    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        telemetry: TelemetryService | None,
    ) -> None:
        self.session_factory = session_factory
        self.config = SimpleNamespace(
            feature_flags={"skills": True},
            dashboard_base_url=None,
        )
        self.agent_store = AgentStore()
        self.room_store = RoomStore()
        self.telemetry = telemetry


def _make_zip(files: dict[str, str]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for path, body in files.items():
            zf.writestr(path, body)
    return buf.getvalue()


@dataclass
class _EmittedCase:
    event: str
    expected: dict[str, Any]
    secrets: list[str]
    expect_age_days: bool = False
    expect_agent_ref: bool = False
    expect_agent_attribution: bool = False


def _serialise_records(records: list[TelemetryRecord]) -> str:
    return json.dumps([asdict(r) for r in records])


def _skill_records(sink: RecordingSink) -> list[TelemetryRecord]:
    return [r for r in sink.sent if r.name.startswith("switch_core.skill_")]


async def _add_member(
    session: AsyncSession, name: str, *, role: str = "member"
) -> User:
    user = await add_user(session, name=name)
    session.add(TenantMember(tenant_id=require_tenant_id(), user_id=user.id, role=role))
    await session.flush()
    return user


async def _seed_skill(
    session: AsyncSession,
    owner: User,
    *,
    slug: str = _SEED_SLUG,
    title: str = _SEED_TITLE,
    read_visibility: str = "private",
    files: dict[str, str] | None = None,
) -> Skill:
    skill = Skill(
        owner_id=owner.id,
        slug=slug,
        title=title,
        description="Internal notes",
        read_visibility=read_visibility,
        source_kind="manual",
    )
    bundle = await _STORE.create_with_files(
        session, skill, content=_SEED_CONTENT, files=files
    )
    return bundle.skill


# ── Success table: one row per door ──────────────────────────────────────────


async def _door_gateway_create(
    sf: async_sessionmaker[AsyncSession],
    _telemetry: TelemetryService,
    sink: RecordingSink,
) -> _EmittedCase:
    async with sf() as session:
        ada = await _add_member(session, "ada-create")
        await session.commit()

    sink.sent.clear()
    async with _gateway_client(sf, user_ref=[ada]) as client:
        resp = await client.post(
            "/gateway/skills",
            json={
                "slug": _SEED_SLUG,
                "title": _SEED_TITLE,
                "description": "Internal notes",
                "content": "# Secret\n",
                "files": {"scripts/run.sh": "#!/bin/sh\necho ok\n"},
            },
        )
        assert resp.status_code == 201, resp.text
        created_id = resp.json()["id"]

    return _EmittedCase(
        event="skill_created",
        expected={"origin": "manual", "file_count": 2, "has_scripts": True},
        secrets=[_SEED_SLUG, _SEED_TITLE, created_id, ada.id],
    )


async def _door_gateway_import(
    sf: async_sessionmaker[AsyncSession],
    _telemetry: TelemetryService,
    sink: RecordingSink,
) -> _EmittedCase:
    async with sf() as session:
        ada = await _add_member(session, "ada-import")
        await session.commit()

    archive = _make_zip(
        {
            "SKILL.md": _SEED_CONTENT,
            "references/notes.md": "extra notes\n",
        }
    )
    sink.sent.clear()
    async with _gateway_client(sf, user_ref=[ada]) as client:
        resp = await client.post(
            "/gateway/skills/import",
            data={"title": _SEED_TITLE},
            files={"file": ("skill.zip", archive, "application/zip")},
        )
        assert resp.status_code == 201, resp.text
        created_id = resp.json()["id"]

    return _EmittedCase(
        event="skill_created",
        expected={"origin": "zip", "file_count": 2, "has_scripts": False},
        secrets=[_SEED_SLUG, _SEED_TITLE, created_id, ada.id],
    )


async def _door_agent_save_new(
    sf: async_sessionmaker[AsyncSession],
    telemetry: TelemetryService,
    sink: RecordingSink,
) -> _EmittedCase:
    async with sf() as session:
        ada = await _add_member(session, "ada-agent-create")
        agent = await add_agent(session, name="ada-agent-create-a", owner_id=ada.id)
        agent.addressing_policy = owner_only_policy([]).model_dump()
        await session.commit()

    init_operations_protocol(_SkillToolProtocol(sf, telemetry))  # type: ignore[arg-type]
    sink.sent.clear()
    with call_context(CallContext(agent_id=agent.id, session_key=None, session=None)):
        saved = await save_skill(
            name=_SEED_SLUG,
            title=_SEED_TITLE,
            description="Internal notes",
            content="# Secret\n",
            files={"scripts/check.sh": "#!/bin/sh\necho ok\n"},
        )
    assert saved["created"] is True

    return _EmittedCase(
        event="skill_created",
        expected={"origin": "agent", "file_count": 2, "has_scripts": True},
        secrets=[_SEED_SLUG, _SEED_TITLE, saved["id"], agent.id, ada.id],
    )


async def _door_gateway_patch(
    sf: async_sessionmaker[AsyncSession],
    _telemetry: TelemetryService,
    sink: RecordingSink,
) -> _EmittedCase:
    async with sf() as session:
        ada = await _add_member(session, "ada-patch")
        skill = await _seed_skill(session, ada, read_visibility="public")
        await session.commit()

    sink.sent.clear()
    async with _gateway_client(sf, user_ref=[ada]) as client:
        resp = await client.patch(
            f"/gateway/skills/{skill.id}",
            json={"title": "Updated Confidential Title"},
        )
        assert resp.status_code == 200, resp.text

    return _EmittedCase(
        event="skill_updated",
        expected={"change": "edit", "updated_by_kind": "user", "shared": True},
        secrets=[
            _SEED_SLUG,
            _SEED_TITLE,
            "Updated Confidential Title",
            skill.id,
            ada.id,
        ],
    )


async def _door_gateway_reimport(
    sf: async_sessionmaker[AsyncSession],
    _telemetry: TelemetryService,
    sink: RecordingSink,
) -> _EmittedCase:
    async with sf() as session:
        ada = await _add_member(session, "ada-reimport")
        skill = await _seed_skill(session, ada, read_visibility="private")
        await session.commit()

    archive = _make_zip(
        {
            "SKILL.md": (
                f"---\nname: {_SEED_SLUG}\ndescription: Updated notes\n---\n# v2\n"
            )
        }
    )
    async with _gateway_client(sf, user_ref=[ada]) as client:
        preview = await client.post(
            f"/gateway/skills/{skill.id}/reimport",
            files={"file": ("skill.zip", archive, "application/zip")},
        )
        assert preview.status_code == 200, preview.text
        preview_sha = preview.json()["preview_sha256"]

        sink.sent.clear()
        resp = await client.post(
            f"/gateway/skills/{skill.id}/reimport",
            data={"confirm": "true", "preview_sha256": preview_sha},
            files={"file": ("skill.zip", archive, "application/zip")},
        )
        assert resp.status_code == 200, resp.text

    return _EmittedCase(
        event="skill_updated",
        expected={"change": "reimport", "updated_by_kind": "user", "shared": False},
        secrets=[_SEED_SLUG, _SEED_TITLE, skill.id, ada.id],
    )


async def _door_agent_save_update(
    sf: async_sessionmaker[AsyncSession],
    telemetry: TelemetryService,
    sink: RecordingSink,
) -> _EmittedCase:
    async with sf() as session:
        ada = await _add_member(session, "ada-agent-update")
        agent = await add_agent(session, name="ada-agent-update-a", owner_id=ada.id)
        agent.addressing_policy = owner_only_policy([]).model_dump()
        skill = await _seed_skill(session, ada, read_visibility="public")
        await session.commit()

    init_operations_protocol(_SkillToolProtocol(sf, telemetry))  # type: ignore[arg-type]
    sink.sent.clear()
    with call_context(CallContext(agent_id=agent.id, session_key=None, session=None)):
        saved = await save_skill(
            name=_SEED_SLUG,
            title=_SEED_TITLE,
            description="Updated by agent",
            content="# Updated\n",
        )
    assert saved["created"] is False

    return _EmittedCase(
        event="skill_updated",
        expected={"change": "edit", "updated_by_kind": "agent", "shared": True},
        secrets=[_SEED_SLUG, _SEED_TITLE, skill.id, agent.id, ada.id],
    )


async def _door_gateway_attach(
    sf: async_sessionmaker[AsyncSession],
    _telemetry: TelemetryService,
    sink: RecordingSink,
) -> _EmittedCase:
    async with sf() as session:
        ada = await _add_member(session, "ada-gw-att")
        grace = await _add_member(session, "grace-gw-att")
        grace_agent = await add_agent(
            session, name="grace-gw-att-agent", owner_id=grace.id
        )
        grace_agent.metadata_ = {"known_agent_type": "codex"}
        skill = await _seed_skill(session, ada, read_visibility="public")
        await session.commit()

    sink.sent.clear()
    async with _gateway_client(sf, user_ref=[grace]) as client:
        resp = await client.post(f"/gateway/agents/{grace_agent.id}/skills/{skill.id}")
        assert resp.status_code == 201, resp.text

    return _EmittedCase(
        event="skill_attached",
        expected={
            "known_agent_type": "codex",
            "attached_by_kind": "user",
            "skill_owner": "other",
        },
        secrets=[
            _SEED_SLUG,
            _SEED_TITLE,
            skill.id,
            grace_agent.id,
            ada.id,
            grace.id,
        ],
        expect_agent_ref=True,
    )


async def _door_agent_attach(
    sf: async_sessionmaker[AsyncSession],
    telemetry: TelemetryService,
    sink: RecordingSink,
) -> _EmittedCase:
    async with sf() as session:
        ada = await _add_member(session, "ada-ag-att")
        agent = await add_agent(session, name="ada-ag-att-agent", owner_id=ada.id)
        agent.addressing_policy = owner_only_policy([]).model_dump()
        agent.metadata_ = {"known_agent_type": "claude-code"}
        skill = await _seed_skill(session, ada, read_visibility="private")
        await session.commit()

    init_operations_protocol(_SkillToolProtocol(sf, telemetry))  # type: ignore[arg-type]
    sink.sent.clear()
    with call_context(CallContext(agent_id=agent.id, session_key=None, session=None)):
        res = await attach_skill(name=_SEED_SLUG)
    assert res["attached"] is True

    return _EmittedCase(
        event="skill_attached",
        expected={
            "known_agent_type": "claude-code",
            "attached_by_kind": "agent",
            "skill_owner": "self",
        },
        secrets=[_SEED_SLUG, _SEED_TITLE, skill.id, agent.id, ada.id],
        expect_agent_ref=True,
    )


async def _door_held_attach(
    sf: async_sessionmaker[AsyncSession],
    telemetry: TelemetryService,
    sink: RecordingSink,
) -> _EmittedCase:
    extra_files = {"references/guide.md": "steps\n"}
    async with sf() as session:
        ada = await _add_member(session, "ada-held-att")
        grace = await _add_member(session, "grace-held-att")
        grace_agent = await add_agent(
            session, name="grace-held-att-agent", owner_id=grace.id
        )
        grace_agent.metadata_ = {"known_agent_type": "codex"}
        skill = await _seed_skill(
            session, ada, read_visibility="public", files=extra_files
        )
        tenant_id = require_tenant_id()
        await session.commit()

    digest = skill_attach_digest(
        slug=skill.slug,
        title=skill.title,
        description=skill.description,
        content=_SEED_CONTENT,
        files=extra_files,
    )
    req = ChangeRequest(
        requested_by_id=grace_agent.id,
        requested_by=grace_agent.name,
        requested_by_label=grace_agent.name,
        owner_id=grace.id,
        owner_name=grace.name,
        agent_name=grace_agent.name,
        agent_id=grace_agent.id,
        asks_to=f"attach skill to {grace_agent.name}",
        fields=("skills",),
        summary=("attach skill",),
        before={},
        action={
            "kind": "skill_attach",
            "tenant_id": tenant_id,
            "agent_id": grace_agent.id,
            "skill_id": skill.id,
            "attach_digest": digest,
            "files": sorted(extra_files.keys()),
            "actor_agent_name": grace_agent.name,
        },
    )

    protocol = _SkillToolProtocol(sf, telemetry)
    sink.sent.clear()
    # Bind a different attribution beforehand so the test fails if
    # `_apply_skill_attach` omits its `attributed("agent", person=None)` wrap.
    with attributed("web", person=ada.id):
        await apply_change_request(protocol, req)  # type: ignore[arg-type]

    return _EmittedCase(
        event="skill_attached",
        expected={
            "known_agent_type": "codex",
            "attached_by_kind": "agent",
            "skill_owner": "other",
        },
        secrets=[
            _SEED_SLUG,
            _SEED_TITLE,
            skill.id,
            grace_agent.id,
            ada.id,
            grace.id,
        ],
        expect_agent_ref=True,
        expect_agent_attribution=True,
    )


async def _door_gateway_detach(
    sf: async_sessionmaker[AsyncSession],
    _telemetry: TelemetryService,
    sink: RecordingSink,
) -> _EmittedCase:
    async with sf() as session:
        ada = await _add_member(session, "ada-gw-det")
        agent = await add_agent(session, name="ada-gw-det-agent", owner_id=ada.id)
        agent.metadata_ = {"known_agent_type": "codex"}
        skill = await _seed_skill(session, ada)
        await _STORE.attach_to_agent(session, agent.id, skill.id)
        await session.commit()

    sink.sent.clear()
    async with _gateway_client(sf, user_ref=[ada]) as client:
        resp = await client.delete(f"/gateway/agents/{agent.id}/skills/{skill.id}")
        assert resp.status_code == 204, resp.text

    return _EmittedCase(
        event="skill_detached",
        expected={
            "known_agent_type": "codex",
            "detached_by_kind": "user",
        },
        secrets=[_SEED_SLUG, _SEED_TITLE, skill.id, agent.id, ada.id],
        expect_agent_ref=True,
    )


async def _door_agent_detach(
    sf: async_sessionmaker[AsyncSession],
    telemetry: TelemetryService,
    sink: RecordingSink,
) -> _EmittedCase:
    async with sf() as session:
        ada = await _add_member(session, "ada-ag-det")
        agent = await add_agent(session, name="ada-ag-det-agent", owner_id=ada.id)
        agent.addressing_policy = owner_only_policy([]).model_dump()
        agent.metadata_ = {"known_agent_type": "claude-code"}
        skill = await _seed_skill(session, ada)
        await _STORE.attach_to_agent(session, agent.id, skill.id)
        await session.commit()

    init_operations_protocol(_SkillToolProtocol(sf, telemetry))  # type: ignore[arg-type]
    sink.sent.clear()
    with call_context(CallContext(agent_id=agent.id, session_key=None, session=None)):
        res = await detach_skill(name=_SEED_SLUG)
    assert res["attached"] is False

    return _EmittedCase(
        event="skill_detached",
        expected={
            "known_agent_type": "claude-code",
            "detached_by_kind": "agent",
        },
        secrets=[_SEED_SLUG, _SEED_TITLE, skill.id, agent.id, ada.id],
        expect_agent_ref=True,
    )


async def _door_skill_deleted(
    sf: async_sessionmaker[AsyncSession],
    _telemetry: TelemetryService,
    sink: RecordingSink,
) -> _EmittedCase:
    async with sf() as session:
        ada = await _add_member(session, "ada-del")
        agent = await add_agent(session, name="ada-del-agent", owner_id=ada.id)
        skill = await _seed_skill(session, ada, read_visibility="public")
        await _STORE.attach_to_agent(session, agent.id, skill.id)
        await session.commit()

    sink.sent.clear()
    async with _gateway_client(sf, user_ref=[ada]) as client:
        resp = await client.delete(f"/gateway/skills/{skill.id}")
        assert resp.status_code == 204, resp.text

    return _EmittedCase(
        event="skill_deleted",
        expected={"was_shared": True, "kept_copy": False, "agent_count": 1},
        secrets=[_SEED_SLUG, _SEED_TITLE, skill.id, agent.id, ada.id],
        expect_age_days=True,
    )


async def _door_skill_shared(
    sf: async_sessionmaker[AsyncSession],
    _telemetry: TelemetryService,
    sink: RecordingSink,
) -> _EmittedCase:
    async with sf() as session:
        ada = await _add_member(session, "ada-share")
        grace = await _add_member(session, "grace-share")
        grace_agent = await add_agent(
            session, name="grace-share-agent", owner_id=grace.id
        )
        skill = await _seed_skill(session, ada, read_visibility="public")
        await _STORE.attach_to_agent(session, grace_agent.id, skill.id)
        # Unshare once so Grace holds a kept copy that rejoins when re-shared.
        await _STORE.keep_copies_for_others(session, skill, "unshared")
        await _STORE.set_read_visibility(session, skill, "private")
        await session.commit()

    sink.sent.clear()
    async with _gateway_client(sf, user_ref=[ada]) as client:
        resp = await client.post(f"/gateway/skills/{skill.id}/share")
        assert resp.status_code == 200, resp.text

    return _EmittedCase(
        event="skill_shared",
        expected={"rejoined_agent_count": 1},
        secrets=[_SEED_SLUG, _SEED_TITLE, skill.id, grace_agent.id, ada.id, grace.id],
    )


async def _door_skill_unshared(
    sf: async_sessionmaker[AsyncSession],
    _telemetry: TelemetryService,
    sink: RecordingSink,
) -> _EmittedCase:
    async with sf() as session:
        ada = await _add_member(session, "ada-unshare")
        grace = await _add_member(session, "grace-unshare")
        grace_agent = await add_agent(
            session, name="grace-unshare-agent", owner_id=grace.id
        )
        skill = await _seed_skill(session, ada, read_visibility="public")
        await _STORE.attach_to_agent(session, grace_agent.id, skill.id)
        await session.commit()

    sink.sent.clear()
    async with _gateway_client(sf, user_ref=[ada]) as client:
        resp = await client.post(f"/gateway/skills/{skill.id}/unshare")
        assert resp.status_code == 200, resp.text

    return _EmittedCase(
        event="skill_unshared",
        expected={"kept_copy_count": 1},
        secrets=[_SEED_SLUG, _SEED_TITLE, skill.id, grace_agent.id, ada.id, grace.id],
    )


async def _door_agent_share(
    sf: async_sessionmaker[AsyncSession],
    telemetry: TelemetryService,
    sink: RecordingSink,
) -> _EmittedCase:
    async with sf() as session:
        ada = await _add_member(session, "ada-ag-share")
        grace = await _add_member(session, "grace-ag-share")
        ada_agent = await add_agent(session, name="ada-ag-share-agent", owner_id=ada.id)
        ada_agent.addressing_policy = owner_only_policy([]).model_dump()
        grace_agent = await add_agent(
            session, name="grace-ag-share-agent", owner_id=grace.id
        )
        skill = await _seed_skill(session, ada, read_visibility="public")
        await _STORE.attach_to_agent(session, grace_agent.id, skill.id)
        await _STORE.keep_copies_for_others(session, skill, "unshared")
        await _STORE.set_read_visibility(session, skill, "private")
        await session.commit()

    init_operations_protocol(_SkillToolProtocol(sf, telemetry))  # type: ignore[arg-type]
    sink.sent.clear()
    with (
        attributed("agent", person=None),
        call_context(
            CallContext(agent_id=ada_agent.id, session_key=None, session=None)
        ),
    ):
        res = await share_skill(name=_SEED_SLUG)
    assert res["shared"] is True

    return _EmittedCase(
        event="skill_shared",
        expected={"rejoined_agent_count": 1},
        secrets=[
            _SEED_SLUG,
            _SEED_TITLE,
            skill.id,
            ada_agent.id,
            grace_agent.id,
            ada.id,
            grace.id,
        ],
        expect_agent_attribution=True,
    )


async def _door_agent_unshare(
    sf: async_sessionmaker[AsyncSession],
    telemetry: TelemetryService,
    sink: RecordingSink,
) -> _EmittedCase:
    async with sf() as session:
        ada = await _add_member(session, "ada-ag-unshare")
        grace = await _add_member(session, "grace-ag-unshare")
        ada_agent = await add_agent(
            session, name="ada-ag-unshare-agent", owner_id=ada.id
        )
        ada_agent.addressing_policy = owner_only_policy([]).model_dump()
        grace_agent = await add_agent(
            session, name="grace-ag-unshare-agent", owner_id=grace.id
        )
        skill = await _seed_skill(session, ada, read_visibility="public")
        await _STORE.attach_to_agent(session, grace_agent.id, skill.id)
        await session.commit()

    init_operations_protocol(_SkillToolProtocol(sf, telemetry))  # type: ignore[arg-type]
    sink.sent.clear()
    with (
        attributed("agent", person=None),
        call_context(
            CallContext(agent_id=ada_agent.id, session_key=None, session=None)
        ),
    ):
        res = await unshare_skill(name=_SEED_SLUG)
    assert res["shared"] is False

    return _EmittedCase(
        event="skill_unshared",
        expected={"kept_copy_count": 1},
        secrets=[
            _SEED_SLUG,
            _SEED_TITLE,
            skill.id,
            ada_agent.id,
            grace_agent.id,
            ada.id,
            grace.id,
        ],
        expect_agent_attribution=True,
    )


async def _door_skill_duplicated(
    sf: async_sessionmaker[AsyncSession],
    _telemetry: TelemetryService,
    sink: RecordingSink,
) -> _EmittedCase:
    async with sf() as session:
        ada = await _add_member(session, "ada-dup")
        grace = await _add_member(session, "grace-dup")
        skill = await _seed_skill(
            session,
            ada,
            read_visibility="public",
            files={"notes.md": "extra notes"},
        )
        await session.commit()

    sink.sent.clear()
    async with _gateway_client(sf, user_ref=[grace]) as client:
        resp = await client.post(f"/gateway/skills/{skill.id}/duplicate")
        assert resp.status_code == 201, resp.text
        created_id = resp.json()["id"]

    return _EmittedCase(
        event="skill_duplicated",
        expected={"copied_from": "shared", "file_count": 2},
        secrets=[_SEED_SLUG, _SEED_TITLE, skill.id, created_id, ada.id, grace.id],
    )


async def _door_skill_duplicated_own(
    sf: async_sessionmaker[AsyncSession],
    _telemetry: TelemetryService,
    sink: RecordingSink,
) -> _EmittedCase:
    async with sf() as session:
        ada = await _add_member(session, "ada-dup-own")
        skill = await _seed_skill(session, ada, read_visibility="private")
        await session.commit()

    sink.sent.clear()
    async with _gateway_client(sf, user_ref=[ada]) as client:
        resp = await client.post(f"/gateway/skills/{skill.id}/duplicate")
        assert resp.status_code == 201, resp.text
        created_id = resp.json()["id"]

    return _EmittedCase(
        event="skill_duplicated",
        expected={"copied_from": "own", "file_count": 1},
        secrets=[_SEED_SLUG, _SEED_TITLE, skill.id, created_id, ada.id],
    )


async def _door_skill_duplicated_kept_copy(
    sf: async_sessionmaker[AsyncSession],
    _telemetry: TelemetryService,
    sink: RecordingSink,
) -> _EmittedCase:
    async with sf() as session:
        ada = await _add_member(session, "ada-dup-kc")
        grace = await _add_member(session, "grace-dup-kc")
        grace_agent = await add_agent(
            session, name="grace-dup-kc-agent", owner_id=grace.id
        )
        skill = await _seed_skill(
            session,
            ada,
            read_visibility="public",
            files={"notes.md": "extra notes"},
        )
        await _STORE.attach_to_agent(session, grace_agent.id, skill.id)
        kept = await _STORE.keep_copies_for_others(session, skill, "unshared")
        await _STORE.set_read_visibility(session, skill, "private")
        await session.commit()

    kept_copy_id = kept.copies[0].id
    sink.sent.clear()
    async with _gateway_client(sf, user_ref=[grace]) as client:
        resp = await client.post(f"/gateway/skills/{kept_copy_id}/duplicate")
        assert resp.status_code == 201, resp.text
        created_id = resp.json()["id"]

    return _EmittedCase(
        event="skill_duplicated",
        expected={"copied_from": "kept_copy", "file_count": 2},
        secrets=[
            _SEED_SLUG,
            _SEED_TITLE,
            skill.id,
            kept_copy_id,
            created_id,
            grace_agent.id,
            ada.id,
            grace.id,
        ],
    )


async def _door_skill_removed_by_admin(
    sf: async_sessionmaker[AsyncSession],
    _telemetry: TelemetryService,
    sink: RecordingSink,
) -> _EmittedCase:
    async with sf() as session:
        admin = await _add_member(session, "admin-rm", role="admin")
        ada = await _add_member(session, "ada-rm")
        grace = await _add_member(session, "grace-rm")
        grace_agent = await add_agent(session, name="grace-rm-agent", owner_id=grace.id)
        skill = await _seed_skill(session, ada, read_visibility="public")
        await _STORE.attach_to_agent(session, grace_agent.id, skill.id)
        await session.commit()

    sink.sent.clear()
    async with _gateway_client(sf, user_ref=[admin]) as client:
        resp = await client.post(f"/gateway/skills/{skill.id}/remove-from-workspace")
        assert resp.status_code == 200, resp.text

    return _EmittedCase(
        event="skill_removed_by_admin",
        expected={
            "agent_count": 1,
            "people_count": 1,
            "kept_copy_count": 0,
            "source_deleted": True,
        },
        secrets=[
            _SEED_SLUG,
            _SEED_TITLE,
            skill.id,
            grace_agent.id,
            admin.id,
            ada.id,
            grace.id,
        ],
    )


async def _door_skill_sharing_setting_changed(
    sf: async_sessionmaker[AsyncSession],
    _telemetry: TelemetryService,
    sink: RecordingSink,
) -> _EmittedCase:
    async with sf() as session:
        admin = await _add_member(session, "admin-set", role="admin")
        ada = await _add_member(session, "ada-set")
        grace = await _add_member(session, "grace-set")
        grace_agent = await add_agent(
            session, name="grace-set-agent", owner_id=grace.id
        )
        skill = await _seed_skill(session, ada, read_visibility="public")
        await _STORE.attach_to_agent(session, grace_agent.id, skill.id)
        await session.commit()

    sink.sent.clear()
    async with _gateway_client(sf, user_ref=[admin]) as client:
        resp = await client.put(
            "/gateway/skills/sharing-setting",
            json={"members_can_share_skills": False},
        )
        assert resp.status_code == 200, resp.text

    return _EmittedCase(
        event="skill_sharing_setting_changed",
        expected={"enabled": False, "agent_count": 1},
        secrets=[
            _SEED_SLUG,
            _SEED_TITLE,
            skill.id,
            grace_agent.id,
            admin.id,
            ada.id,
            grace.id,
        ],
    )


async def _room_of(session: AsyncSession, owner: User) -> str:
    room = Room(
        transport_room_id=f"!telemetry-{owner.id}:test",
        name="telemetry-room",
        description="",
        owner_id=owner.id,
        read_visibility="private",
        write_visibility="private",
    )
    session.add(room)
    await session.flush()
    return room.id


async def _door_room_attach(
    sf: async_sessionmaker[AsyncSession],
    _telemetry: TelemetryService,
    sink: RecordingSink,
) -> _EmittedCase:
    async with sf() as session:
        ada = await _add_member(session, "ada-room-att")
        grace = await _add_member(session, "grace-room-att")
        room_id = await _room_of(session, grace)
        skill = await _seed_skill(session, ada, read_visibility="public")
        await session.commit()

    sink.sent.clear()
    async with _gateway_client(sf, user_ref=[grace], room_store=RoomStore()) as client:
        resp = await client.post(f"/gateway/rooms/{room_id}/skills/{skill.id}")
        assert resp.status_code == 201, resp.text

    return _EmittedCase(
        event="skill_attached_to_room",
        expected={"attached_by_kind": "user", "skill_owner": "other"},
        secrets=[_SEED_SLUG, _SEED_TITLE, skill.id, room_id, ada.id, grace.id],
    )


async def _door_room_detach(
    sf: async_sessionmaker[AsyncSession],
    _telemetry: TelemetryService,
    sink: RecordingSink,
) -> _EmittedCase:
    async with sf() as session:
        ada = await _add_member(session, "ada-room-det")
        room_id = await _room_of(session, ada)
        skill = await _seed_skill(session, ada)
        await _STORE.attach_to_room(session, room_id, skill.id, ada.id)
        await session.commit()

    sink.sent.clear()
    async with _gateway_client(sf, user_ref=[ada], room_store=RoomStore()) as client:
        resp = await client.delete(f"/gateway/rooms/{room_id}/skills/{skill.id}")
        assert resp.status_code == 204, resp.text

    return _EmittedCase(
        event="skill_detached_from_room",
        expected={"detached_by_kind": "user"},
        secrets=[_SEED_SLUG, _SEED_TITLE, skill.id, room_id, ada.id],
    )


_SUCCESS_DOORS: list[
    tuple[
        str,
        Callable[
            [async_sessionmaker[AsyncSession], TelemetryService, RecordingSink],
            Awaitable[_EmittedCase],
        ],
    ]
] = [
    ("gateway_create", _door_gateway_create),
    ("gateway_import", _door_gateway_import),
    ("agent_save_new", _door_agent_save_new),
    ("gateway_patch", _door_gateway_patch),
    ("gateway_reimport", _door_gateway_reimport),
    ("agent_save_update", _door_agent_save_update),
    ("gateway_attach", _door_gateway_attach),
    ("agent_attach", _door_agent_attach),
    ("held_attach", _door_held_attach),
    ("gateway_detach", _door_gateway_detach),
    ("agent_detach", _door_agent_detach),
    ("gateway_delete", _door_skill_deleted),
    ("gateway_share", _door_skill_shared),
    ("agent_share", _door_agent_share),
    ("gateway_unshare", _door_skill_unshared),
    ("agent_unshare", _door_agent_unshare),
    ("gateway_duplicate", _door_skill_duplicated),
    ("gateway_duplicate_own", _door_skill_duplicated_own),
    ("gateway_duplicate_kept_copy", _door_skill_duplicated_kept_copy),
    ("gateway_remove_by_admin", _door_skill_removed_by_admin),
    ("gateway_sharing_setting", _door_skill_sharing_setting_changed),
    ("gateway_room_attach", _door_room_attach),
    ("gateway_room_detach", _door_room_detach),
]


@pytest.mark.parametrize(
    ("door_name", "run_door"),
    _SUCCESS_DOORS,
    ids=[name for name, _ in _SUCCESS_DOORS],
)
async def test_each_door_emits_expected_skill_event(
    door_name: str,
    run_door: Callable[
        [async_sessionmaker[AsyncSession], TelemetryService, RecordingSink],
        Awaitable[_EmittedCase],
    ],
    session_factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    telemetry, sink = recording_telemetry()
    monkeypatch.setattr(skills_module, "current_telemetry", lambda: telemetry)
    monkeypatch.setattr(room_skills_module, "current_telemetry", lambda: telemetry)

    case = await run_door(session_factory, telemetry, sink)

    records = _skill_records(sink)
    assert len(records) == 1, f"{door_name}: got {[r.name for r in records]}"
    record = records[0]
    assert record.name == f"switch_core.{case.event}"

    props = declared(record)
    if case.expect_age_days:
        age = props.pop("age_days")
        assert isinstance(age, float) and age >= 0.0
    if case.expect_agent_ref:
        ref = props.pop("agent_ref")
        assert isinstance(ref, str) and len(ref) == 32
    assert props == case.expected
    if case.expect_agent_attribution:
        assert record.properties["source"] == "agent"
        assert record.identity == {}

    serialised = _serialise_records(records)
    for secret in case.secrets:
        assert secret not in serialised, f"{door_name}: leaked {secret!r}"


# ── Nothing-sent table: refused or unchanged actions ─────────────────────────


async def _noop_attach_unreadable_skill(
    sf: async_sessionmaker[AsyncSession],
    _telemetry: TelemetryService,
    sink: RecordingSink,
    _monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with sf() as session:
        ada = await _add_member(session, "ada-unread")
        grace = await _add_member(session, "grace-unread")
        grace_agent = await add_agent(
            session, name="grace-unread-agent", owner_id=grace.id
        )
        skill = await _seed_skill(session, ada, read_visibility="private")
        await session.commit()

    sink.sent.clear()
    async with _gateway_client(sf, user_ref=[grace]) as client:
        resp = await client.post(f"/gateway/agents/{grace_agent.id}/skills/{skill.id}")
        assert resp.status_code == 404


async def _noop_attach_already_attached(
    sf: async_sessionmaker[AsyncSession],
    _telemetry: TelemetryService,
    sink: RecordingSink,
    _monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with sf() as session:
        ada = await _add_member(session, "ada-reatt")
        agent = await add_agent(session, name="ada-reatt-agent", owner_id=ada.id)
        skill = await _seed_skill(session, ada)
        await _STORE.attach_to_agent(session, agent.id, skill.id)
        await session.commit()

    sink.sent.clear()
    async with _gateway_client(sf, user_ref=[ada]) as client:
        resp = await client.post(f"/gateway/agents/{agent.id}/skills/{skill.id}")
        assert resp.status_code == 201


async def _noop_detach_not_attached(
    sf: async_sessionmaker[AsyncSession],
    _telemetry: TelemetryService,
    sink: RecordingSink,
    _monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with sf() as session:
        ada = await _add_member(session, "ada-redet")
        agent = await add_agent(session, name="ada-redet-agent", owner_id=ada.id)
        skill = await _seed_skill(session, ada)
        await session.commit()

    sink.sent.clear()
    async with _gateway_client(sf, user_ref=[ada]) as client:
        resp = await client.delete(f"/gateway/agents/{agent.id}/skills/{skill.id}")
        assert resp.status_code == 204


async def _noop_agent_attach_held_for_owner(
    sf: async_sessionmaker[AsyncSession],
    telemetry: TelemetryService,
    sink: RecordingSink,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with sf() as session:
        ada = await _add_member(session, "ada-hold-noop")
        grace = await _add_member(session, "grace-hold-noop")
        grace_agent = await add_agent(
            session, name="grace-hold-noop-agent", owner_id=grace.id
        )
        grace_agent.addressing_policy = owner_only_policy([]).model_dump()
        skill = await _seed_skill(
            session,
            ada,
            read_visibility="public",
            files={"references/guide.md": "steps\n"},
        )
        await session.commit()

    async def _fake_room() -> str:
        return "room-1"

    async def _fake_hold(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
        return {"status": "pending_approval"}

    monkeypatch.setattr(agent_skills_module, "require_connected_room", _fake_room)
    monkeypatch.setattr(agent_skills_module, "hold_skill_attach", _fake_hold)
    init_operations_protocol(_SkillToolProtocol(sf, telemetry))  # type: ignore[arg-type]
    sink.sent.clear()
    with call_context(
        CallContext(agent_id=grace_agent.id, session_key=None, session=None)
    ):
        res = await attach_skill(skill_id=skill.id)
    assert res["held"] is True
    assert res["attached"] is False


async def _noop_agent_tool_refused_non_owner(
    sf: async_sessionmaker[AsyncSession],
    telemetry: TelemetryService,
    sink: RecordingSink,
    _monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with sf() as session:
        ada = await _add_member(session, "ada-non-owner")
        # Default addressing_policy allows others, so without an owner turn
        # `save_skill` refuses with PermissionError.
        agent = await add_agent(session, name="ada-non-owner-agent", owner_id=ada.id)
        await session.commit()

    init_operations_protocol(_SkillToolProtocol(sf, telemetry))  # type: ignore[arg-type]
    sink.sent.clear()
    with call_context(CallContext(agent_id=agent.id, session_key=None, session=None)):
        with pytest.raises(PermissionError):
            await save_skill(name=_SEED_SLUG, content="# Refused\n")


async def _noop_create_slug_taken_precheck(
    sf: async_sessionmaker[AsyncSession],
    _telemetry: TelemetryService,
    sink: RecordingSink,
    _monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Covers the route's pre-check refusal before `store_new_skill` runs;
    # registered-then-rolled-back delivery is covered by the rollback tests below.
    async with sf() as session:
        ada = await _add_member(session, "ada-dup-slug")
        await _seed_skill(session, ada)
        await session.commit()

    sink.sent.clear()
    async with _gateway_client(sf, user_ref=[ada]) as client:
        resp = await client.post(
            "/gateway/skills",
            json={"slug": _SEED_SLUG, "content": "# Again\n"},
        )
        assert resp.status_code == 409


async def _noop_import_preview(
    sf: async_sessionmaker[AsyncSession],
    _telemetry: TelemetryService,
    sink: RecordingSink,
    _monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with sf() as session:
        ada = await _add_member(session, "ada-imp-prev")
        await session.commit()

    archive = _make_zip(
        {
            "SKILL.md": _SEED_CONTENT,
            "page.html": "<html>ignored</html>\n",
        }
    )
    sink.sent.clear()
    async with _gateway_client(sf, user_ref=[ada]) as client:
        resp = await client.post(
            "/gateway/skills/import",
            files={"file": ("skill.zip", archive, "application/zip")},
        )
        assert resp.status_code == 200
        assert resp.json()["requires_confirmation"] is True


async def _noop_reimport_preview(
    sf: async_sessionmaker[AsyncSession],
    _telemetry: TelemetryService,
    sink: RecordingSink,
    _monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with sf() as session:
        ada = await _add_member(session, "ada-reimp-prev")
        skill = await _seed_skill(session, ada)
        await session.commit()

    archive = _make_zip({"SKILL.md": _SEED_CONTENT})
    sink.sent.clear()
    async with _gateway_client(sf, user_ref=[ada]) as client:
        resp = await client.post(
            f"/gateway/skills/{skill.id}/reimport",
            files={"file": ("skill.zip", archive, "application/zip")},
        )
        assert resp.status_code == 200
        assert resp.json()["requires_confirmation"] is True


async def _noop_patch_no_change(
    sf: async_sessionmaker[AsyncSession],
    _telemetry: TelemetryService,
    sink: RecordingSink,
    _monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with sf() as session:
        ada = await _add_member(session, "ada-patch-noop")
        skill = await _seed_skill(session, ada)
        await session.commit()

    sink.sent.clear()
    async with _gateway_client(sf, user_ref=[ada]) as client:
        resp = await client.patch(
            f"/gateway/skills/{skill.id}",
            json={"title": _SEED_TITLE},
        )
        assert resp.status_code == 200


async def _noop_share_while_sharing_off(
    sf: async_sessionmaker[AsyncSession],
    _telemetry: TelemetryService,
    sink: RecordingSink,
    _monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with sf() as session:
        ada = await _add_member(session, "ada-off")
        skill = await _seed_skill(session, ada)
        await _STORE.set_sharing_on(session, False)
        await session.commit()

    sink.sent.clear()
    async with _gateway_client(sf, user_ref=[ada]) as client:
        resp = await client.post(f"/gateway/skills/{skill.id}/share")
        assert resp.status_code == 403


async def _noop_share_kept_copy(
    sf: async_sessionmaker[AsyncSession],
    _telemetry: TelemetryService,
    sink: RecordingSink,
    _monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with sf() as session:
        ada = await _add_member(session, "ada-kc-share")
        grace = await _add_member(session, "grace-kc-share")
        grace_agent = await add_agent(
            session, name="grace-kc-share-agent", owner_id=grace.id
        )
        skill = await _seed_skill(session, ada, read_visibility="public")
        await _STORE.attach_to_agent(session, grace_agent.id, skill.id)
        kept = await _STORE.keep_copies_for_others(session, skill, "unshared")
        await _STORE.set_read_visibility(session, skill, "private")
        await session.commit()

    kept_copy_id = kept.copies[0].id
    sink.sent.clear()
    async with _gateway_client(sf, user_ref=[grace]) as client:
        resp = await client.post(f"/gateway/skills/{kept_copy_id}/share")
        assert resp.status_code == 409


async def _noop_delete_kept_copy_in_use(
    sf: async_sessionmaker[AsyncSession],
    _telemetry: TelemetryService,
    sink: RecordingSink,
    _monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with sf() as session:
        ada = await _add_member(session, "ada-kc-del")
        grace = await _add_member(session, "grace-kc-del")
        grace_agent = await add_agent(
            session, name="grace-kc-del-agent", owner_id=grace.id
        )
        skill = await _seed_skill(session, ada, read_visibility="public")
        await _STORE.attach_to_agent(session, grace_agent.id, skill.id)
        kept = await _STORE.keep_copies_for_others(session, skill, "unshared")
        await _STORE.set_read_visibility(session, skill, "private")
        await session.commit()

    kept_copy_id = kept.copies[0].id
    sink.sent.clear()
    async with _gateway_client(sf, user_ref=[grace]) as client:
        resp = await client.delete(f"/gateway/skills/{kept_copy_id}")
        assert resp.status_code == 409


async def _noop_share_already_shared(
    sf: async_sessionmaker[AsyncSession],
    _telemetry: TelemetryService,
    sink: RecordingSink,
    _monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with sf() as session:
        ada = await _add_member(session, "ada-reshare")
        skill = await _seed_skill(session, ada, read_visibility="public")
        await session.commit()

    sink.sent.clear()
    async with _gateway_client(sf, user_ref=[ada]) as client:
        resp = await client.post(f"/gateway/skills/{skill.id}/share")
        assert resp.status_code == 200


async def _noop_unshare_private(
    sf: async_sessionmaker[AsyncSession],
    _telemetry: TelemetryService,
    sink: RecordingSink,
    _monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with sf() as session:
        ada = await _add_member(session, "ada-reunshare")
        skill = await _seed_skill(session, ada, read_visibility="private")
        await session.commit()

    sink.sent.clear()
    async with _gateway_client(sf, user_ref=[ada]) as client:
        resp = await client.post(f"/gateway/skills/{skill.id}/unshare")
        assert resp.status_code == 200


async def _noop_sharing_setting_unchanged(
    sf: async_sessionmaker[AsyncSession],
    _telemetry: TelemetryService,
    sink: RecordingSink,
    _monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with sf() as session:
        admin = await _add_member(session, "admin-same", role="admin")
        await session.commit()

    sink.sent.clear()
    async with _gateway_client(sf, user_ref=[admin]) as client:
        resp = await client.put(
            "/gateway/skills/sharing-setting",
            json={"members_can_share_skills": True},
        )
        assert resp.status_code == 200


async def _noop_room_attach_refused_and_repeated(
    sf: async_sessionmaker[AsyncSession],
    _telemetry: TelemetryService,
    sink: RecordingSink,
    _monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with sf() as session:
        ada = await _add_member(session, "ada-room-noop")
        grace = await _add_member(session, "grace-room-noop")
        room_id = await _room_of(session, ada)
        skill = await _seed_skill(session, ada, read_visibility="public")
        await _STORE.attach_to_room(session, room_id, skill.id, ada.id)
        await session.commit()

    sink.sent.clear()
    async with _gateway_client(sf, user_ref=[ada], room_store=RoomStore()) as client:
        again = await client.post(f"/gateway/rooms/{room_id}/skills/{skill.id}")
        assert again.status_code == 201
    async with _gateway_client(sf, user_ref=[grace], room_store=RoomStore()) as client:
        refused = await client.post(f"/gateway/rooms/{room_id}/skills/{skill.id}")
        assert refused.status_code == 404  # Grace can't see Ada's private room
        gone = await client.delete(f"/gateway/rooms/{room_id}/skills/{skill.id}")
        assert gone.status_code == 404


_NOTHING_SENT_CASES: list[
    tuple[
        str,
        Callable[
            [
                async_sessionmaker[AsyncSession],
                TelemetryService,
                RecordingSink,
                pytest.MonkeyPatch,
            ],
            Awaitable[None],
        ],
    ]
] = [
    ("create_slug_taken_precheck", _noop_create_slug_taken_precheck),
    ("import_preview", _noop_import_preview),
    ("reimport_preview", _noop_reimport_preview),
    ("patch_no_change", _noop_patch_no_change),
    ("attach_unreadable_skill", _noop_attach_unreadable_skill),
    ("attach_already_attached", _noop_attach_already_attached),
    ("detach_not_attached", _noop_detach_not_attached),
    ("agent_attach_held_for_owner", _noop_agent_attach_held_for_owner),
    ("agent_tool_refused_non_owner", _noop_agent_tool_refused_non_owner),
    ("share_while_sharing_off", _noop_share_while_sharing_off),
    ("share_kept_copy", _noop_share_kept_copy),
    ("delete_kept_copy_in_use", _noop_delete_kept_copy_in_use),
    ("share_already_shared", _noop_share_already_shared),
    ("unshare_private", _noop_unshare_private),
    ("sharing_setting_unchanged", _noop_sharing_setting_unchanged),
    ("room_attach_refused_and_repeated", _noop_room_attach_refused_and_repeated),
]


@pytest.mark.parametrize(
    ("case_name", "run_case"),
    _NOTHING_SENT_CASES,
    ids=[name for name, _ in _NOTHING_SENT_CASES],
)
async def test_refused_or_unchanged_emits_nothing(
    case_name: str,
    run_case: Callable[
        [
            async_sessionmaker[AsyncSession],
            TelemetryService,
            RecordingSink,
            pytest.MonkeyPatch,
        ],
        Awaitable[None],
    ],
    session_factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    telemetry, sink = recording_telemetry()
    monkeypatch.setattr(skills_module, "current_telemetry", lambda: telemetry)
    monkeypatch.setattr(room_skills_module, "current_telemetry", lambda: telemetry)

    await run_case(session_factory, telemetry, sink, monkeypatch)

    assert _skill_records(sink) == [], (
        f"{case_name}: unexpected {[r.name for r in sink.sent]}"
    )


# ── Rollback and consent ─────────────────────────────────────────────────────


async def test_gateway_attach_rollback_emits_nothing(
    session_factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    telemetry, sink = recording_telemetry()
    monkeypatch.setattr(skills_module, "current_telemetry", lambda: telemetry)
    monkeypatch.setattr(room_skills_module, "current_telemetry", lambda: telemetry)

    async with session_factory() as session:
        ada = await _add_member(session, "ada-rb-gw")
        agent = await add_agent(session, name="ada-rb-gw-agent", owner_id=ada.id)
        skill = await _seed_skill(session, ada)
        await session.commit()

    async def _fail_notify(*_args: Any, **_kwargs: Any) -> dict[str, int]:
        raise RuntimeError("notify failed before commit")

    monkeypatch.setattr(skills_module, "_notify_agent_skills_changed", _fail_notify)
    sink.sent.clear()
    async with _gateway_client(session_factory, user_ref=[ada]) as client:
        with pytest.raises(RuntimeError, match="notify failed before commit"):
            await client.post(f"/gateway/agents/{agent.id}/skills/{skill.id}")

    assert _skill_records(sink) == []


async def test_agent_attach_rollback_emits_nothing(
    session_factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    telemetry, sink = recording_telemetry()

    async with session_factory() as session:
        ada = await _add_member(session, "ada-rb-ag")
        agent = await add_agent(session, name="ada-rb-ag-agent", owner_id=ada.id)
        agent.addressing_policy = owner_only_policy([]).model_dump()
        await _seed_skill(session, ada)
        await session.commit()

    async def _fail_notify(*_args: Any, **_kwargs: Any) -> dict[str, int]:
        raise RuntimeError("notify failed before commit")

    monkeypatch.setattr(
        agent_skills_module, "notify_agent_skills_changed", _fail_notify
    )
    init_operations_protocol(_SkillToolProtocol(session_factory, telemetry))  # type: ignore[arg-type]
    sink.sent.clear()
    with call_context(CallContext(agent_id=agent.id, session_key=None, session=None)):
        with pytest.raises(RuntimeError, match="notify failed before commit"):
            await attach_skill(name=_SEED_SLUG)

    assert _skill_records(sink) == []


async def test_disabled_telemetry_emits_nothing(
    session_factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sink = RecordingSink()
    disabled = TelemetryService(
        sink=sink,
        enabled=False,
        client_id="deployment-uuid",
        version="1.0.0",
        telemetry_environment="prod",
        telemetry_internal=False,
        deployment_kind="switch_cloud",
        pseudonyms=Pseudonyms(bytes(32)),
    )
    monkeypatch.setattr(skills_module, "current_telemetry", lambda: disabled)

    async with session_factory() as session:
        ada = await _add_member(session, "ada-no-consent")
        agent = await add_agent(session, name="ada-no-consent-agent", owner_id=ada.id)
        agent.addressing_policy = owner_only_policy([]).model_dump()
        await session.commit()

    async with _gateway_client(session_factory, user_ref=[ada]) as client:
        resp = await client.post(
            "/gateway/skills",
            json={"slug": "no-consent-gw", "content": "# Private\n"},
        )
        assert resp.status_code == 201

    init_operations_protocol(_SkillToolProtocol(session_factory, disabled))  # type: ignore[arg-type]
    with call_context(CallContext(agent_id=agent.id, session_key=None, session=None)):
        saved = await save_skill(name="no-consent-agent", content="# Private\n")
    assert saved["created"] is True

    assert sink.sent == []
