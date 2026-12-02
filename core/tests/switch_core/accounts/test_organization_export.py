"""Exporting an organization at its owner's request.

Against a real database, read through a role row-level security applies to
(`rls_harness.restricted`), as the tool insists on: the export is only right
if it holds every row of the organization, none of another organization's,
and none of the credentials Switch keeps, and if it changes nothing but the
audit entry recording it. The data is written as the schema owner.
"""

from __future__ import annotations

import argparse
import io
import json
import stat
import uuid
import zipfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import Table, select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core.accounts import organization_export
from switch_core.accounts.organization_export import (
    EXCLUDED_COLUMNS,
    EXCLUDED_TABLES,
    EXPORTED,
    NOT_SECRET,
    SECRET_NAME,
    ExportRefused,
    OrganizationExport,
    inventory_problems,
)
from switch_core.accounts.workspace_deletion import WORKSPACE_TABLES
from switch_core.authz import ORGANIZATION_ADMIN_ROLE
from switch_core.db.audit import AuditAction, record_audit_event
from switch_core.db.base import Base
from switch_core.db.encrypted_json import EncryptedJSONB
from switch_core.db.models import (
    TENANT_ZERO_ID,
    Agent,
    ApiKey,
    Client,
    MediaBlob,
    Message,
    MessageAttachment,
    MessagingInstall,
    OidcIdentity,
    Organization,
    OrganizationAuditEvent,
    OrganizationMember,
    OrganizationTrustSettings,
    Room,
    Task,
    Tenant,
    TenantMember,
    User,
)
from switch_core.db.rls_ddl import (
    GLOBAL_TABLES,
    organization_scoped_tables,
    scoped_tables,
)
from switch_core.db.session_scope import organization_session, tenant_session
from switch_core.db.stores.message_store import MessageStore
from switch_core.purge_organization import export
from tests.conftest import RLSHarness


@dataclass
class Seeded:
    organization_id: str
    workspaces: list[str]
    people: list[str]
    # Strings only this organization's data holds.
    markers: list[str]
    # Credentials written for it, none of which may leave Switch.
    secrets: list[str]
    attachment: bytes


def _id(prefix: str) -> str:
    return f"{prefix}-{uuid.uuid4().hex[:10]}"


async def _seed(owner: async_sessionmaker[AsyncSession], label: str) -> Seeded:
    """An organization with two workspaces in use: people, rooms with a
    thread and an edit, an attachment, an agent, a task, a messaging install,
    audit entries and a Switch Trust policy, each carrying `label`."""
    organization_id = _id(f"org-{label}")
    workspaces = [_id(f"ws-{label}") for _ in range(2)]
    marker = f"marker-{label}-{uuid.uuid4().hex[:8]}"
    secrets = [f"secret-{label}-{name}-{uuid.uuid4().hex}" for name in range(6)]
    attachment = f"file bytes of {marker}".encode() + bytes(range(256))
    async with owner() as session:
        session.add(
            Organization(
                id=organization_id,
                slug=organization_id,
                name=f"Org {marker}",
                workos_organization_id=f"org_{organization_id}",
            )
        )
        await session.flush()
        for tenant_id in workspaces:
            session.add(
                Tenant(
                    id=tenant_id,
                    slug=tenant_id,
                    name=f"Workspace {marker}",
                    organization_id=organization_id,
                )
            )
        user = User(
            name=f"Person {marker}",
            email=f"{label}-{uuid.uuid4().hex[:6]}@example.test",
            role="user",
            password_hash=secrets[0],
        )
        session.add(user)
        await session.flush()
        session.add(
            OidcIdentity(user_id=user.id, iss="https://auth.test", sub=f"user_{marker}")
        )
        session.add(
            OrganizationMember(
                organization_id=organization_id,
                user_id=user.id,
                role=ORGANIZATION_ADMIN_ROLE,
            )
        )
        for tenant_id in workspaces:
            session.add(
                TenantMember(tenant_id=tenant_id, user_id=user.id, role="admin")
            )
        await session.commit()
        user_id = user.id
    async with organization_session(owner, organization_id) as session:
        session.add(
            OrganizationTrustSettings(
                organization_id=organization_id,
                endpoint="https://trust.example.test",
                policy_id=f"policy-{marker}",
                api_key_encrypted=secrets[1],
            )
        )
        session.add(
            OrganizationAuditEvent(
                organization_id=organization_id,
                actor_user_id=user_id,
                action="organization.member_added",
                target_type="user",
                target_id=user_id,
                details={"note": marker},
            )
        )
        await session.commit()
    async with tenant_session(owner, workspaces[0]) as session:
        await _fill(session, workspaces[0], user_id, marker, secrets, attachment)
        await session.commit()
    return Seeded(
        organization_id=organization_id,
        workspaces=workspaces,
        people=[user_id],
        markers=[marker, organization_id, *workspaces, user_id],
        secrets=secrets,
        attachment=attachment,
    )


async def _fill(
    session: AsyncSession,
    tenant_id: str,
    user_id: str,
    marker: str,
    secrets: list[str],
    attachment: bytes,
) -> None:
    sender = Client(
        transport_user_id=f"@member-{uuid.uuid4().hex[:8]}:test",
        display_name=f"Sender {marker}",
        type="member",
        user_id=user_id,
    )
    agent_client = Client(
        transport_user_id=f"@agent-{uuid.uuid4().hex[:8]}:test",
        display_name=f"Agent {marker}",
        type="agent",
    )
    key = ApiKey(
        user_id=user_id,
        key_hash=secrets[2],
        encrypted_key=secrets[3],
        label=f"key {marker}",
        type="agent",
    )
    room = Room(
        transport_room_id=f"!{uuid.uuid4().hex}:test",
        name=f"Room {marker}",
        description="",
        instructions=f"Room instructions {marker}",
    )
    session.add_all([sender, agent_client, key, room])
    await session.flush()
    agent = Agent(
        name=f"agent-{uuid.uuid4().hex[:6]}",
        description=f"Agent {marker}",
        agent_type="always_on",
        connector_type="claude_code",
        integration_profile={"connection_model": "always_on", "note": marker},
        client_id=agent_client.id,
        api_key_id=key.id,
        owner_id=user_id,
    )
    session.add(agent)
    uri = f"switch-media://{uuid.uuid4().hex}"
    session.add(
        MediaBlob(
            uri=uri,
            content_type="application/octet-stream",
            filename="../report final.bin",
            size=len(attachment),
            data=attachment,
        )
    )
    await session.flush()
    store = MessageStore()
    root = await store.create(
        session,
        _message(room, sender, f"Root {marker}", None, {}),
        [MessageAttachment(position=0, uri=uri, filename="report final.bin")],
    )
    await store.create(
        session,
        _message(room, sender, f"Reply {marker}", root.transport_event_id, {}),
        [],
    )
    await store.create(
        session,
        _message(
            room,
            sender,
            f"* Edited {marker}",
            None,
            {
                "m.relates_to": {
                    "rel_type": "m.replace",
                    "event_id": root.transport_event_id,
                }
            },
        ),
        [],
    )
    session.add(
        Task(
            room_id=room.id,
            requester_agent_id=agent.id,
            performer_agent_id=agent.id,
            summary=f"Task {marker}",
            description="",
            status="pending",
        )
    )
    session.add(
        MessagingInstall(
            platform="slack",
            external_workspace_id=f"T-{tenant_id}",
            scopes="chat:write",
            status="active",
            installed_by_user_id=user_id,
            encrypted_bot_token=secrets[4],
        )
    )
    await record_audit_event(
        session,
        tenant_id=tenant_id,
        actor_user_id=user_id,
        action=AuditAction.API_KEY_CREATED,
        target_type="api_key",
        target_id=key.id,
        details={"note": marker},
    )


def _message(
    room: Room, sender: Client, body: str, thread_root: str | None, extra: dict
) -> Message:
    return Message(
        room_id=room.id,
        transport_event_id=f"${uuid.uuid4().hex}",
        sender_id=sender.transport_user_id,
        sender_client_id=sender.id,
        sender_name=sender.display_name,
        event_type="m.room.message",
        msgtype="m.text",
        body=body,
        thread_root_event_id=thread_root,
        content={"body": body, **extra},
    )


async def _database(owner: async_sessionmaker[AsyncSession]) -> dict[str, str]:
    """A digest of every table's whole content, read as the owner."""
    digests = {}
    async with owner() as session:
        for name in sorted(Base.metadata.tables):
            digests[name] = (
                await session.execute(
                    text(
                        f"SELECT count(*) || ':' || coalesce(md5(string_agg(t::text, ',' "
                        f"ORDER BY t::text)), '') FROM \"{name}\" t"
                    )
                )
            ).scalar_one()
    return digests


async def _audit(owner: async_sessionmaker[AsyncSession]) -> list[dict[str, Any]]:
    async with owner() as session:
        rows = await session.execute(
            text(
                "SELECT action, target_id, details FROM server_audit_events "
                "ORDER BY occurred_at"
            )
        )
        return [
            {"action": action, "target_id": target_id, "details": details}
            for action, target_id, details in rows
        ]


def _entries(path: Path) -> dict[str, bytes]:
    with zipfile.ZipFile(path) as archive:
        assert archive.testzip() is None
        return {name: archive.read(name) for name in archive.namelist()}


def _rows(entries: dict[str, bytes], table: str) -> list[dict[str, Any]]:
    return [
        json.loads(line)
        for line in entries[f"tables/{table}.jsonl"].decode().splitlines()
    ]


def _exporter(harness: RLSHarness) -> OrganizationExport:
    return OrganizationExport(
        session_factory=harness.restricted, engine=harness.restricted_engine
    )


# ── The inventory ────────────────────────────────────────────────────────────


def test_every_table_is_exported_or_excluded_with_a_reason() -> None:
    assert inventory_problems() == []
    for name, reason in EXCLUDED_TABLES.items():
        assert reason.strip(), name
    for name, columns in EXCLUDED_COLUMNS.items():
        for column, reason in columns.items():
            assert reason.strip(), f"{name}.{column}"
    every = set(EXPORTED) | set(EXCLUDED_TABLES)
    assert set(WORKSPACE_TABLES) <= every
    assert set(scoped_tables(Base.metadata)) <= every
    assert set(organization_scoped_tables(Base.metadata)) <= every
    assert GLOBAL_TABLES <= every


def test_a_table_left_out_of_the_inventory_is_named(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    exported = dict(EXPORTED)
    del exported["messages"]
    monkeypatch.setattr(organization_export, "EXPORTED", exported)
    (problem,) = inventory_problems()
    assert "Neither exported nor excluded: ['messages']" in problem


def test_every_column_that_looks_like_a_credential_is_left_out() -> None:
    """Encrypted columns, and any named like a secret, token or hash, are
    left out of what is exported, or are named as no secret. A column named
    `..._id` refers to a row and is no credential itself."""
    unreviewed = []
    for name in EXPORTED:
        table = Base.metadata.tables[name]
        assert isinstance(table, Table)
        excluded = EXCLUDED_COLUMNS.get(name, {})
        reviewed = NOT_SECRET.get(name, {})
        for column in table.columns:
            if column.name in excluded or column.name in reviewed:
                continue
            if isinstance(column.type, EncryptedJSONB) or (
                SECRET_NAME.search(column.name) and not column.name.endswith("_id")
            ):
                unreviewed.append(f"{name}.{column.name}")
    assert unreviewed == []
    for name, columns in NOT_SECRET.items():
        assert set(columns) <= set(Base.metadata.tables[name].columns.keys())


# ── The archive ──────────────────────────────────────────────────────────────


async def test_the_export_holds_the_organization_and_nothing_of_another(
    rls_harness: RLSHarness, tmp_path: Path
) -> None:
    ours = await _seed(rls_harness.owner, "ours")
    theirs = await _seed(rls_harness.owner, "theirs")
    path = tmp_path / "export.zip"

    receipt = await _exporter(rls_harness).run(
        ours.organization_id, path, "REQ-1", include_default_workspace=False
    )

    entries = _entries(path)
    manifest = json.loads(entries["manifest.json"])
    assert manifest["organization"]["id"] == ours.organization_id
    assert manifest["request"] == "REQ-1"
    assert sorted(w["id"] for w in manifest["workspaces"]) == sorted(ours.workspaces)
    assert [w.id for w in receipt.workspaces] == sorted(ours.workspaces)
    assert {row["id"] for row in _rows(entries, "tenants")} == set(ours.workspaces)
    assert [row["id"] for row in _rows(entries, "users")] == ours.people
    assert len(_rows(entries, "oidc_identities")) == 1
    assert len(_rows(entries, "organization_members")) == 1
    assert len(_rows(entries, "organization_audit_events")) == 1
    messages = _rows(entries, "messages")
    assert len(messages) == 3
    (root,) = [m for m in messages if m["body"].startswith("Root")]
    (reply,) = [m for m in messages if m["body"].startswith("Reply")]
    (edit,) = [m for m in messages if m["body"].startswith("* Edited")]
    assert reply["thread_root_event_id"] == root["transport_event_id"]
    assert edit["content"]["m.relates_to"]["rel_type"] == "m.replace"
    assert len(_rows(entries, "agents")) == 1
    assert len(_rows(entries, "tasks")) == 1
    assert len(_rows(entries, "rooms")) == 1
    assert len(_rows(entries, "messaging_installs")) == 1
    assert len(_rows(entries, "audit_events")) == 1
    assert len(_rows(entries, "tenant_members")) == 2

    everything = b"".join(entries.values())
    for marker in ours.markers:
        assert marker.encode() in everything, marker
    for marker in theirs.markers:
        assert marker.encode() not in everything, marker
    assert theirs.attachment not in everything


async def test_no_credential_leaves_switch(
    rls_harness: RLSHarness, tmp_path: Path
) -> None:
    ours = await _seed(rls_harness.owner, "ours")
    path = tmp_path / "export.zip"

    await _exporter(rls_harness).run(
        ours.organization_id, path, "REQ-2", include_default_workspace=False
    )

    entries = _entries(path)
    everything = b"".join(entries.values())
    for secret in ours.secrets[:5]:
        assert secret.encode() not in everything, secret
    for table, columns in EXCLUDED_COLUMNS.items():
        for row in _rows(entries, table):
            assert not set(columns) & set(row), table
    for table in EXCLUDED_TABLES:
        assert f"tables/{table}.jsonl" not in entries
    manifest = json.loads(entries["manifest.json"])
    assert manifest["excluded"]["tables"] == EXCLUDED_TABLES
    assert manifest["excluded"]["columns"] == EXCLUDED_COLUMNS
    assert {entry["what"] for entry in manifest["not_included"]} >= {
        "Switch Trust",
        "WorkOS",
    }


async def test_the_archive_round_trips(rls_harness: RLSHarness, tmp_path: Path) -> None:
    ours = await _seed(rls_harness.owner, "ours")
    path = tmp_path / "export.zip"

    receipt = await _exporter(rls_harness).run(
        ours.organization_id, path, "REQ-3", include_default_workspace=False
    )

    entries = _entries(path)
    manifest = json.loads(entries["manifest.json"])
    assert manifest["format_version"] == 1
    assert manifest["generated_at"]
    assert isinstance(manifest["schema_revision"], list)
    assert set(manifest["tables"]) == set(EXPORTED)
    for table, described in manifest["tables"].items():
        lines = entries[described["file"]].decode().splitlines()
        assert len(lines) == described["rows"] == receipt.rows[table], table
    (blob,) = _rows(entries, "media_blobs")
    assert "data" not in blob
    assert blob["file"].startswith(f"attachments/{ours.workspaces[0]}/{blob['id']}/")
    assert ".." not in blob["file"]
    assert entries[blob["file"]] == ours.attachment
    (attached,) = _rows(entries, "message_attachments")
    assert attached["uri"] == blob["uri"]
    assert manifest["attachments"]["files"] == receipt.attachments == 1
    assert manifest["attachments"]["bytes"] == len(ours.attachment)
    with zipfile.ZipFile(io.BytesIO(path.read_bytes())) as reopened:
        assert "manifest.json" in reopened.namelist()


async def test_nothing_changes_but_the_audit_entry(
    rls_harness: RLSHarness, tmp_path: Path
) -> None:
    ours = await _seed(rls_harness.owner, "ours")
    await _seed(rls_harness.owner, "theirs")
    before = await _database(rls_harness.owner)
    audit_before = await _audit(rls_harness.owner)
    path = tmp_path / "export.zip"

    receipt = await _exporter(rls_harness).run(
        ours.organization_id, path, "REQ-4", include_default_workspace=False
    )

    after = await _database(rls_harness.owner)
    changed = {name for name in before if before[name] != after[name]}
    assert changed == {"server_audit_events"}
    audit_after = await _audit(rls_harness.owner)
    assert audit_after[: len(audit_before)] == audit_before
    (entry,) = audit_after[len(audit_before) :]
    assert entry["action"] == "organization.exported"
    assert entry["target_id"] == ours.organization_id
    assert entry["details"]["request"] == "REQ-4"
    assert entry["details"]["sha256"] == receipt.sha256
    assert sorted(entry["details"]["workspaces"]) == sorted(ours.workspaces)


async def test_an_existing_path_is_refused_and_left_alone(
    rls_harness: RLSHarness, tmp_path: Path
) -> None:
    ours = await _seed(rls_harness.owner, "ours")
    path = tmp_path / "export.zip"
    path.write_bytes(b"already here")
    audit_before = await _audit(rls_harness.owner)

    with pytest.raises(ExportRefused, match="already exists"):
        await _exporter(rls_harness).run(
            ours.organization_id, path, "REQ-5", include_default_workspace=False
        )

    assert path.read_bytes() == b"already here"
    assert await _audit(rls_harness.owner) == audit_before


async def test_an_unknown_organization_is_refused_with_nothing_written(
    rls_harness: RLSHarness, tmp_path: Path
) -> None:
    path = tmp_path / "export.zip"

    with pytest.raises(ExportRefused, match="nobody"):
        await _exporter(rls_harness).run(
            "nobody", path, "REQ-6", include_default_workspace=False
        )

    assert not path.exists()


async def test_the_command_exits_0_once_written_and_1_when_refused(
    rls_harness: RLSHarness, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    ours = await _seed(rls_harness.owner, "ours")
    path = tmp_path / "export.zip"
    arguments = argparse.Namespace(
        organization=ours.organization_id,
        export=str(path),
        request="REQ-7",
        include_default_workspace=False,
    )

    assert (
        await export(rls_harness.restricted, rls_harness.restricted_engine, arguments)
        == 0
    )
    out = capsys.readouterr().out
    assert "SHA-256" in out and "messages: 3" in out
    assert (
        await export(rls_harness.restricted, rls_harness.restricted_engine, arguments)
        == 1
    )
    assert "already exists" in capsys.readouterr().err


async def test_the_default_workspace_is_refused_without_the_override(
    rls_harness: RLSHarness, tmp_path: Path
) -> None:
    path = tmp_path / "export.zip"
    audit_before = await _audit(rls_harness.owner)

    with pytest.raises(ExportRefused, match="default workspace"):
        await _exporter(rls_harness).run(
            TENANT_ZERO_ID, path, "REQ-8", include_default_workspace=False
        )

    assert not path.exists()
    assert await _audit(rls_harness.owner) == audit_before


async def test_the_default_workspace_is_exported_with_the_override(
    rls_harness: RLSHarness, tmp_path: Path
) -> None:
    path = tmp_path / "export.zip"

    receipt = await _exporter(rls_harness).run(
        TENANT_ZERO_ID, path, "REQ-9", include_default_workspace=True
    )

    assert [workspace.id for workspace in receipt.workspaces] == [TENANT_ZERO_ID]
    entries = _entries(path)
    assert [row["id"] for row in _rows(entries, "tenants")] == [TENANT_ZERO_ID]


async def test_the_override_is_refused_on_a_server_with_other_organizations(
    rls_harness: RLSHarness, tmp_path: Path
) -> None:
    await _seed(rls_harness.owner, "theirs")
    path = tmp_path / "export.zip"
    audit_before = await _audit(rls_harness.owner)

    with pytest.raises(ExportRefused, match="other organizations"):
        await _exporter(rls_harness).run(
            TENANT_ZERO_ID, path, "REQ-10", include_default_workspace=True
        )

    assert not path.exists()
    assert await _audit(rls_harness.owner) == audit_before


async def test_the_archive_is_readable_by_its_owner_alone(
    rls_harness: RLSHarness, tmp_path: Path
) -> None:
    ours = await _seed(rls_harness.owner, "ours")
    path = tmp_path / "export.zip"

    await _exporter(rls_harness).run(
        ours.organization_id, path, "REQ-11", include_default_workspace=False
    )

    assert stat.S_IMODE(path.stat().st_mode) == 0o600


@pytest.mark.parametrize("table", [User.__table__, OidcIdentity.__table__])
async def test_people_are_read_in_one_statement_however_many_there_are(
    rls_harness: RLSHarness, table: Table
) -> None:
    ours = await _seed(rls_harness.owner, "ours")
    # More than the 32767 bind parameters a statement can carry.
    people = {*ours.people, *(str(uuid.uuid4()) for _ in range(40_000))}
    snapshot = organization_export._Snapshot(
        organization_id=ours.organization_id, tenant_ids=[], people=people
    )
    ((_, where),) = organization_export._scopes(table, "people", snapshot)

    async with rls_harness.owner() as session:
        found = (await session.execute(select(table).where(where))).all()

    assert len(found) == 1


def test_internal_plumbing_is_listed_as_left_out() -> None:
    for table in (
        "delivery_cursors",
        "agent_events",
        "agent_connections",
        "role_leases",
        "pending_decisions",
        "messaging_event_receipts",
    ):
        assert table in EXCLUDED_TABLES and table not in EXPORTED
