"""Server-side telemetry events for the Library skill lifecycle."""

from __future__ import annotations

import json
from collections.abc import Awaitable, Callable
from dataclasses import asdict, dataclass
from typing import Any

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core.db.models import Skill, TenantMember, User, require_tenant_id
from switch_core.db.stores.skill_store import SkillStore
from switch_core.gateway import skills as skills_module
from switch_core.telemetry.sink import TelemetryRecord
from tests.switch_core.gateway.agent_route_harness import add_agent, add_user
from tests.switch_core.gateway.test_skills_routes import _gateway_client
from tests.telemetry_records import RecordingSink, declared, recording_telemetry

_STORE = SkillStore()

_SEED_SLUG = "secret-playbook-slug"
_SEED_TITLE = "Confidential Playbook Title"
_SEED_CONTENT = f"---\nname: {_SEED_SLUG}\ndescription: Internal notes\n---\n# Secret\n"


@dataclass
class _EmittedCase:
    event: str
    expected: dict[str, Any]
    secrets: list[str]
    expect_age_days: bool = False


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


async def _door_skill_deleted(
    sf: async_sessionmaker[AsyncSession], sink: RecordingSink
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
    sf: async_sessionmaker[AsyncSession], sink: RecordingSink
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
    sf: async_sessionmaker[AsyncSession], sink: RecordingSink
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


async def _door_skill_duplicated(
    sf: async_sessionmaker[AsyncSession], sink: RecordingSink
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


async def _door_skill_removed_by_admin(
    sf: async_sessionmaker[AsyncSession], sink: RecordingSink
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
    sf: async_sessionmaker[AsyncSession], sink: RecordingSink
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


_SUCCESS_DOORS: list[
    tuple[
        str,
        Callable[
            [async_sessionmaker[AsyncSession], RecordingSink], Awaitable[_EmittedCase]
        ],
    ]
] = [
    ("gateway_delete", _door_skill_deleted),
    ("gateway_share", _door_skill_shared),
    ("gateway_unshare", _door_skill_unshared),
    ("gateway_duplicate", _door_skill_duplicated),
    ("gateway_remove_by_admin", _door_skill_removed_by_admin),
    ("gateway_sharing_setting", _door_skill_sharing_setting_changed),
]


@pytest.mark.parametrize(
    ("door_name", "run_door"),
    _SUCCESS_DOORS,
    ids=lambda x: x if isinstance(x, str) else "",
)
async def test_each_door_emits_expected_skill_event(
    door_name: str,
    run_door: Callable[
        [async_sessionmaker[AsyncSession], RecordingSink], Awaitable[_EmittedCase]
    ],
    session_factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    telemetry, sink = recording_telemetry()
    monkeypatch.setattr(skills_module, "current_telemetry", lambda: telemetry)

    case = await run_door(session_factory, sink)

    records = _skill_records(sink)
    assert len(records) == 1, f"{door_name}: got {[r.name for r in records]}"
    record = records[0]
    assert record.name == f"switch_core.{case.event}"

    props = declared(record)
    if case.expect_age_days:
        age = props.pop("age_days")
        assert isinstance(age, float) and age >= 0.0
    assert props == case.expected

    serialised = _serialise_records(records)
    for secret in case.secrets:
        assert secret not in serialised, f"{door_name}: leaked {secret!r}"


# ── Nothing-sent table: refused or unchanged actions ─────────────────────────


async def _noop_share_while_sharing_off(
    sf: async_sessionmaker[AsyncSession], sink: RecordingSink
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
    sf: async_sessionmaker[AsyncSession], sink: RecordingSink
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
    sf: async_sessionmaker[AsyncSession], sink: RecordingSink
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
    sf: async_sessionmaker[AsyncSession], sink: RecordingSink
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
    sf: async_sessionmaker[AsyncSession], sink: RecordingSink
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
    sf: async_sessionmaker[AsyncSession], sink: RecordingSink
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


_NOTHING_SENT_CASES: list[
    tuple[
        str,
        Callable[[async_sessionmaker[AsyncSession], RecordingSink], Awaitable[None]],
    ]
] = [
    ("share_while_sharing_off", _noop_share_while_sharing_off),
    ("share_kept_copy", _noop_share_kept_copy),
    ("delete_kept_copy_in_use", _noop_delete_kept_copy_in_use),
    ("share_already_shared", _noop_share_already_shared),
    ("unshare_private", _noop_unshare_private),
    ("sharing_setting_unchanged", _noop_sharing_setting_unchanged),
]


@pytest.mark.parametrize(
    ("case_name", "run_case"),
    _NOTHING_SENT_CASES,
    ids=lambda x: x if isinstance(x, str) else "",
)
async def test_refused_or_unchanged_emits_nothing(
    case_name: str,
    run_case: Callable[
        [async_sessionmaker[AsyncSession], RecordingSink], Awaitable[None]
    ],
    session_factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    telemetry, sink = recording_telemetry()
    monkeypatch.setattr(skills_module, "current_telemetry", lambda: telemetry)

    await run_case(session_factory, sink)

    assert _skill_records(sink) == [], (
        f"{case_name}: unexpected {[r.name for r in sink.sent]}"
    )
