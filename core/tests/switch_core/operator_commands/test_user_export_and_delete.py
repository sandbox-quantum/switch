"""Operator CLI user export and delete by email or user ID, with dry runs."""

from __future__ import annotations

import json
import zipfile
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core.accounts.deletion import AccountDeletion
from switch_core.accounts_admin import run_delete, run_export
from switch_core.bridges.resource.service import ResourceService
from switch_core.db.models import (
    TENANT_ZERO_ID,
    Client,
    Document,
    MediaBlob,
    Message,
    MessageAttachment,
    Room,
    TenantMember,
    User,
)
from switch_core.db.session_scope import tenant_session
from switch_core.db.stores.agent_store import AgentStore
from switch_core.db.stores.api_key_store import ApiKeyStore
from switch_core.db.stores.document_store import DocumentStore
from switch_core.db.stores.organization_store import OrganizationStore
from switch_core.db.stores.package_store import PackageStore
from switch_core.db.stores.reference_store import ReferenceStore
from switch_core.db.stores.reference_type_store import ReferenceTypeStore
from switch_core.db.stores.room_link_store import RoomLinkStore
from switch_core.db.stores.template_store import TemplateStore
from switch_core.db.stores.user_store import UserStore
from switch_core.organization_admin_notices import OrganizationAdminNotices
from switch_core.tenant_context import no_tenant


def _deletion(session_factory: async_sessionmaker[AsyncSession]) -> AccountDeletion:
    protocol = MagicMock()
    protocol.api_key_cache = MagicMock()
    broker = MagicMock()
    broker.connections = AsyncMock(return_value=[])
    broker.remove_connections = AsyncMock(return_value=[])
    broker.finish_disconnect = AsyncMock(return_value=None)
    sign_in_flows = MagicMock()
    sign_in_flows.discard_for_user = AsyncMock()
    machines = MagicMock()
    machines.machine_refusals = AsyncMock(return_value=[])
    machines.tear_down_machines_of = AsyncMock(return_value=MagicMock(waiting=[]))
    resources = ResourceService(
        session_factory=session_factory,
        reference_store=ReferenceStore(),
        reference_type_store=ReferenceTypeStore(),
        document_store=DocumentStore(),
        package_store=PackageStore(),
        room_link_store=RoomLinkStore(),
    )
    return AccountDeletion(
        session_factory=session_factory,
        users=UserStore(),
        organizations=OrganizationStore(),
        agents=AgentStore(),
        api_keys=ApiKeyStore(),
        templates=TemplateStore(),
        resources=resources,
        rooms=MagicMock(),
        protocol=protocol,
        broker=broker,
        sign_in_flows=sign_in_flows,
        management=MagicMock(),
        clients=MagicMock(),
        machines=machines,
        admin_notices=OrganizationAdminNotices(
            session_factory,
            mailer=None,
            dashboard_base_url="https://app.example.invalid",
        ),
        admin_email="admin@example.invalid",
    )


async def _seed_user_data(
    session_factory: async_sessionmaker[AsyncSession],
) -> tuple[str, str]:
    now = datetime(2026, 12, 10, 12, 0, tzinfo=UTC)
    async with tenant_session(session_factory, TENANT_ZERO_ID) as db, db.begin():
        alice = User(name="Alice", email="alice@example.invalid", role="user")
        bob = User(name="Bob", email="bob@example.invalid", role="user")
        db.add_all([alice, bob])
        await db.flush()
        db.add_all(
            [
                TenantMember(tenant_id=TENANT_ZERO_ID, user_id=alice.id, role="member"),
                TenantMember(tenant_id=TENANT_ZERO_ID, user_id=bob.id, role="admin"),
            ]
        )
        room = Room(
            transport_room_id="!general:test",
            name="general",
            description="General",
        )
        member = Client(
            transport_user_id=f"@member-{alice.id}:test",
            display_name="Alice",
            type="member",
            user_id=alice.id,
        )
        blob = MediaBlob(
            uri="switch://media/export-test",
            content_type="text/plain",
            filename="note.txt",
            size=4,
            data=b"data",
        )
        db.add_all([room, member, blob])
        await db.flush()
        msg = Message(
            room_id=room.id,
            transport_event_id="$export-msg-1",
            sender_id=member.transport_user_id,
            sender_name="Alice",
            event_type="m.room.message",
            content={"body": "export me"},
            sent_at=now,
            seq=1,
        )
        doc = Document(
            owner_id=alice.id,
            room_id=None,
            read_visibility="workspace",
            write_visibility="workspace",
            name="alice-doc",
            description="d",
            instructions="i",
            content="doc body",
        )
        db.add_all([msg, doc])
        await db.flush()
        db.add(
            MessageAttachment(
                message_id=msg.id,
                position=0,
                uri=blob.uri,
                filename="note.txt",
                mimetype="text/plain",
                size=4,
            )
        )
        return alice.id, alice.email


@pytest.mark.asyncio
async def test_export_dry_run_and_execute_by_email_and_id(
    session_factory: async_sessionmaker[AsyncSession],
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    alice_id, alice_email = await _seed_user_data(session_factory)
    out = tmp_path / "alice-export.zip"

    # Dry run by email
    code = await run_export(
        session_factory, alice_email, execute=False, output=out, request="CHOO-4829"
    )
    assert code == 0
    assert not out.exists()
    captured = capsys.readouterr().out
    assert "Dry run: no archive written" in captured
    assert "1 message(s), 1 attachment(s), 1 document(s)" in captured

    # Execute by user ID
    code = await run_export(
        session_factory, alice_id, execute=True, output=out, request="CHOO-4829"
    )
    assert code == 0
    assert out.exists()

    with zipfile.ZipFile(out, "r") as zf:
        names = set(zf.namelist())
        assert "manifest.json" in names
        assert "account.json" in names
        assert f"workspaces/{TENANT_ZERO_ID}/messages.jsonl" in names
        assert f"workspaces/{TENANT_ZERO_ID}/documents.jsonl" in names
        manifest = json.loads(zf.read("manifest.json"))
        assert manifest["user_id"] == alice_id
        assert manifest["request"] == "CHOO-4829"
        assert manifest["totals"]["messages"] == 1
        assert manifest["totals"]["attachments"] == 1
        assert manifest["totals"]["documents"] == 1
        assert any(n.endswith("_note.txt") for n in names)


@pytest.mark.asyncio
async def test_delete_dry_run_and_execute_by_id_with_delete_messages(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    alice_id, _ = await _seed_user_data(session_factory)
    deletion = _deletion(session_factory)
    identity_sessions = MagicMock()
    identity_sessions.end_all = AsyncMock(return_value=0)

    # Dry run by user ID leaves everything untouched
    code = await run_delete(
        deletion,
        session_factory,
        identity_sessions,
        alice_id,
        execute=False,
        yes=False,
        delete_messages=True,
    )
    assert code == 0
    with no_tenant():
        async with session_factory() as db:
            assert await db.get(User, alice_id) is not None

    # Execute by user ID with delete_messages=True removes account + messages + blob
    code = await run_delete(
        deletion,
        session_factory,
        identity_sessions,
        alice_id,
        execute=True,
        yes=True,
        delete_messages=True,
    )
    assert code == 0
    with no_tenant():
        async with session_factory() as db:
            assert await db.get(User, alice_id) is None
    async with tenant_session(session_factory, TENANT_ZERO_ID) as db:
        assert (await db.scalar(select(func.count()).select_from(Message))) == 0
        assert (await db.scalar(select(func.count()).select_from(MediaBlob))) == 0
