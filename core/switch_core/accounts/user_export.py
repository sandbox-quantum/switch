"""Export all data belonging to a single Switch user (by email or ID).

Supports both read-only dry runs (`UserExport.plan`) and full zip archive
export (`UserExport.export`) for DSAR / InfoSec requests.
"""

from __future__ import annotations

import json
import os
import zipfile
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core.db.audit import (
    PLATFORM_OPERATOR_COMMAND,
    ServerAuditAction,
    record_server_audit_event,
)
from switch_core.db.models import (
    Client,
    Document,
    ExternalUser,
    ExternalUserClaim,
    MediaBlob,
    Message,
    MessageAttachment,
    OidcIdentity,
    Package,
    Reference,
    Tenant,
    TenantMember,
    User,
)
from switch_core.db.session_scope import tenant_session
from switch_core.db.stores.erasure_store import ErasureStore
from switch_core.db.tenant_lookup import all_tenant_ids
from switch_core.tenant_context import no_tenant


class UserExportRefused(RuntimeError):
    """Export cannot proceed (e.g. destination path already exists)."""


@dataclass(frozen=True)
class WorkspaceUserExportSummary:
    tenant_id: str
    tenant_name: str
    role: str | None
    messages: int
    attachments: int
    documents: int
    references: int
    packages: int
    external_identities: int


@dataclass(frozen=True)
class UserExportPlan:
    user_id: str
    email: str
    name: str
    workspaces: tuple[WorkspaceUserExportSummary, ...]

    @property
    def total_messages(self) -> int:
        return sum(w.messages for w in self.workspaces)

    @property
    def total_attachments(self) -> int:
        return sum(w.attachments for w in self.workspaces)

    @property
    def total_documents(self) -> int:
        return sum(w.documents for w in self.workspaces)

    @property
    def total_references(self) -> int:
        return sum(w.references for w in self.workspaces)

    @property
    def total_packages(self) -> int:
        return sum(w.packages for w in self.workspaces)


@dataclass(frozen=True)
class UserExportReceipt:
    path: Path
    plan: UserExportPlan
    exported_at: datetime


def _iso(value: Any) -> Any:
    if isinstance(value, datetime):
        return value.isoformat()
    return value


def _jsonl(rows: list[dict[str, Any]]) -> bytes:
    if not rows:
        return b""
    return (
        "\n".join(json.dumps(row, default=_iso, sort_keys=True) for row in rows) + "\n"
    ).encode("utf-8")


class UserExport:
    def __init__(self, session_factory: async_sessionmaker[AsyncSession]) -> None:
        self._sessions = session_factory

    async def _sender_ids(
        self, session: AsyncSession, tenant_id: str, user_id: str
    ) -> tuple[list[str], list[ExternalUser]]:
        sender_ids: list[str] = []
        member = await ErasureStore().member_client_of(session, user_id)
        if member is not None:
            sender_ids.append(member.transport_user_id)
        claimed_ext_ids = list(
            (
                await session.scalars(
                    select(ExternalUserClaim.external_user_id).where(
                        ExternalUserClaim.tenant_id == tenant_id,
                        ExternalUserClaim.user_id == user_id,
                        ExternalUserClaim.verified_at.is_not(None),
                    )
                )
            ).all()
        )
        ext_rows: list[ExternalUser] = []
        if claimed_ext_ids:
            other_claimed = set(
                (
                    await session.scalars(
                        select(ExternalUserClaim.external_user_id).where(
                            ExternalUserClaim.tenant_id == tenant_id,
                            ExternalUserClaim.external_user_id.in_(claimed_ext_ids),
                            ExternalUserClaim.user_id != user_id,
                        )
                    )
                ).all()
            )
            sole_ext_ids = [eid for eid in claimed_ext_ids if eid not in other_claimed]
            if sole_ext_ids:
                ext_rows = list(
                    (
                        await session.scalars(
                            select(ExternalUser).where(
                                ExternalUser.tenant_id == tenant_id,
                                ExternalUser.id.in_(sole_ext_ids),
                            )
                        )
                    ).all()
                )
        if ext_rows:
            client_ids = [e.client_id for e in ext_rows]
            ext_senders = list(
                (
                    await session.scalars(
                        select(Client.transport_user_id).where(
                            Client.tenant_id == tenant_id,
                            Client.id.in_(client_ids),
                        )
                    )
                ).all()
            )
            for sid in ext_senders:
                if sid not in sender_ids:
                    sender_ids.append(sid)
        return sender_ids, ext_rows

    async def plan(self, user: User) -> UserExportPlan:
        """Read-only dry run: count all data that would be exported for `user`."""
        summaries: list[WorkspaceUserExportSummary] = []
        for tenant_id in sorted(await all_tenant_ids(self._sessions)):
            async with tenant_session(self._sessions, tenant_id) as db:
                tenant = await db.get(Tenant, tenant_id)
                if tenant is None:
                    continue
                membership = await db.scalar(
                    select(TenantMember).where(
                        TenantMember.tenant_id == tenant_id,
                        TenantMember.user_id == user.id,
                    )
                )
                sender_ids, ext_rows = await self._sender_ids(db, tenant_id, user.id)
                msg_count = 0
                att_count = 0
                if sender_ids:
                    msg_count = int(
                        (
                            await db.scalar(
                                select(func.count())
                                .select_from(Message)
                                .where(
                                    Message.tenant_id == tenant_id,
                                    Message.sender_id.in_(sender_ids),
                                )
                            )
                        )
                        or 0
                    )
                    att_count = int(
                        (
                            await db.scalar(
                                select(func.count())
                                .select_from(MessageAttachment)
                                .join(
                                    Message,
                                    (Message.tenant_id == MessageAttachment.tenant_id)
                                    & (Message.id == MessageAttachment.message_id),
                                )
                                .where(
                                    Message.tenant_id == tenant_id,
                                    Message.sender_id.in_(sender_ids),
                                )
                            )
                        )
                        or 0
                    )
                doc_count = int(
                    (
                        await db.scalar(
                            select(func.count())
                            .select_from(Document)
                            .where(
                                Document.tenant_id == tenant_id,
                                Document.owner_id == user.id,
                            )
                        )
                    )
                    or 0
                )
                ref_count = int(
                    (
                        await db.scalar(
                            select(func.count())
                            .select_from(Reference)
                            .where(
                                Reference.tenant_id == tenant_id,
                                Reference.owner_id == user.id,
                            )
                        )
                    )
                    or 0
                )
                pkg_count = int(
                    (
                        await db.scalar(
                            select(func.count())
                            .select_from(Package)
                            .where(
                                Package.tenant_id == tenant_id,
                                Package.owner_id == user.id,
                            )
                        )
                    )
                    or 0
                )
                if (
                    membership is not None
                    or msg_count
                    or doc_count
                    or ref_count
                    or pkg_count
                    or ext_rows
                ):
                    summaries.append(
                        WorkspaceUserExportSummary(
                            tenant_id=tenant_id,
                            tenant_name=tenant.name,
                            role=membership.role if membership else None,
                            messages=msg_count,
                            attachments=att_count,
                            documents=doc_count,
                            references=ref_count,
                            packages=pkg_count,
                            external_identities=len(ext_rows),
                        )
                    )
        return UserExportPlan(
            user_id=user.id,
            email=user.email,
            name=user.name,
            workspaces=tuple(summaries),
        )

    async def export(
        self, user: User, destination: Path, *, request: str
    ) -> UserExportReceipt:
        """Write a zip archive of everything Switch holds for `user`."""
        if destination.exists():
            raise UserExportRefused(
                f"Export path {destination} already exists; refusing to overwrite."
            )
        exported_at = datetime.now(UTC)
        plan = await self.plan(user)

        with no_tenant():
            async with self._sessions() as session:
                oidc_rows = list(
                    (
                        await session.scalars(
                            select(OidcIdentity).where(OidcIdentity.user_id == user.id)
                        )
                    ).all()
                )

        account_payload = {
            "id": user.id,
            "email": user.email,
            "name": user.name,
            "role": user.role,
            "created_at": _iso(user.created_at),
            "email_verified_at": _iso(getattr(user, "email_verified_at", None)),
            "oidc_identities": [
                {
                    "issuer": o.issuer,
                    "subject": o.subject,
                    "created_at": _iso(o.created_at),
                }
                for o in oidc_rows
            ],
        }

        destination.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(str(destination), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            with (
                os.fdopen(fd, "wb") as raw,
                zipfile.ZipFile(raw, "w", compression=zipfile.ZIP_DEFLATED) as zf,
            ):
                zf.writestr(
                    "account.json",
                    json.dumps(account_payload, indent=2, default=_iso),
                )
                for ws in plan.workspaces:
                    prefix = f"workspaces/{ws.tenant_id}"
                    async with tenant_session(self._sessions, ws.tenant_id) as db:
                        sender_ids, ext_rows = await self._sender_ids(
                            db, ws.tenant_id, user.id
                        )
                        zf.writestr(
                            f"{prefix}/external_identities.jsonl",
                            _jsonl(
                                [
                                    {
                                        "id": e.id,
                                        "bridge_id": e.bridge_id,
                                        "external_user_id": e.external_user_id,
                                        "external_username": e.external_username,
                                        "created_at": _iso(e.created_at),
                                    }
                                    for e in ext_rows
                                ]
                            ),
                        )
                        msg_rows: list[dict[str, Any]] = []
                        att_uris: set[str] = set()
                        if sender_ids:
                            msgs = list(
                                (
                                    await db.scalars(
                                        select(Message)
                                        .where(
                                            Message.tenant_id == ws.tenant_id,
                                            Message.sender_id.in_(sender_ids),
                                        )
                                        .order_by(Message.sent_at, Message.id)
                                    )
                                ).all()
                            )
                            msg_ids = [m.id for m in msgs]
                            atts_by_msg: dict[str, list[dict[str, Any]]] = {}
                            if msg_ids:
                                atts = list(
                                    (
                                        await db.scalars(
                                            select(MessageAttachment).where(
                                                MessageAttachment.tenant_id
                                                == ws.tenant_id,
                                                MessageAttachment.message_id.in_(
                                                    msg_ids
                                                ),
                                            )
                                        )
                                    ).all()
                                )
                                for a in atts:
                                    att_uris.add(a.uri)
                                    atts_by_msg.setdefault(a.message_id, []).append(
                                        {
                                            "id": a.id,
                                            "uri": a.uri,
                                            "filename": a.filename,
                                            "mimetype": a.mimetype,
                                            "size": a.size,
                                        }
                                    )
                            for m in msgs:
                                msg_rows.append(
                                    {
                                        "id": m.id,
                                        "room_id": m.room_id,
                                        "sender_id": m.sender_id,
                                        "sender_name": m.sender_name,
                                        "sent_at": _iso(m.sent_at),
                                        "content": m.content,
                                        "attachments": atts_by_msg.get(m.id, []),
                                    }
                                )
                        zf.writestr(f"{prefix}/messages.jsonl", _jsonl(msg_rows))

                        if att_uris:
                            blobs = list(
                                (
                                    await db.scalars(
                                        select(MediaBlob).where(
                                            MediaBlob.tenant_id == ws.tenant_id,
                                            MediaBlob.uri.in_(list(att_uris)),
                                        )
                                    )
                                ).all()
                            )
                            for blob in blobs:
                                safe_name = Path(blob.filename or blob.id).name
                                zf.writestr(
                                    f"{prefix}/attachments/{blob.id}_{safe_name}",
                                    blob.data,
                                )

                        docs = list(
                            (
                                await db.scalars(
                                    select(Document).where(
                                        Document.tenant_id == ws.tenant_id,
                                        Document.owner_id == user.id,
                                    )
                                )
                            ).all()
                        )
                        zf.writestr(
                            f"{prefix}/documents.jsonl",
                            _jsonl(
                                [
                                    {
                                        "id": d.id,
                                        "room_id": d.room_id,
                                        "name": d.name,
                                        "description": d.description,
                                        "content": d.content,
                                        "created_at": _iso(d.created_at),
                                    }
                                    for d in docs
                                ]
                            ),
                        )

                        refs = list(
                            (
                                await db.scalars(
                                    select(Reference).where(
                                        Reference.tenant_id == ws.tenant_id,
                                        Reference.owner_id == user.id,
                                    )
                                )
                            ).all()
                        )
                        zf.writestr(
                            f"{prefix}/references.jsonl",
                            _jsonl(
                                [
                                    {
                                        "id": r.id,
                                        "type": r.type,
                                        "name": r.name,
                                        "description": r.description,
                                        "value": r.value,
                                        "created_at": _iso(r.created_at),
                                    }
                                    for r in refs
                                ]
                            ),
                        )

                        pkgs = list(
                            (
                                await db.scalars(
                                    select(Package).where(
                                        Package.tenant_id == ws.tenant_id,
                                        Package.owner_id == user.id,
                                    )
                                )
                            ).all()
                        )
                        zf.writestr(
                            f"{prefix}/packages.jsonl",
                            _jsonl(
                                [
                                    {
                                        "id": p.id,
                                        "name": p.name,
                                        "description": p.description,
                                        "created_at": _iso(p.created_at),
                                    }
                                    for p in pkgs
                                ]
                            ),
                        )

                manifest = {
                    "format_version": 1,
                    "exported_at": exported_at.isoformat(),
                    "request": request,
                    "user_id": plan.user_id,
                    "email": plan.email,
                    "totals": {
                        "workspaces": len(plan.workspaces),
                        "messages": plan.total_messages,
                        "attachments": plan.total_attachments,
                        "documents": plan.total_documents,
                        "references": plan.total_references,
                        "packages": plan.total_packages,
                    },
                    "workspaces": [
                        {
                            "tenant_id": w.tenant_id,
                            "tenant_name": w.tenant_name,
                            "role": w.role,
                            "messages": w.messages,
                            "attachments": w.attachments,
                            "documents": w.documents,
                            "references": w.references,
                            "packages": w.packages,
                            "external_identities": w.external_identities,
                        }
                        for w in plan.workspaces
                    ],
                }
                zf.writestr("manifest.json", json.dumps(manifest, indent=2))
        except Exception:
            destination.unlink(missing_ok=True)
            raise

        with no_tenant():
            async with self._sessions() as session:
                await record_server_audit_event(
                    session,
                    actor_user_id=None,
                    action=ServerAuditAction.ORGANIZATION_EXPORTED,
                    target_type="user",
                    target_id=user.id,
                    details={
                        "scope": "user",
                        "request": request,
                        "workspaces": len(plan.workspaces),
                        "messages": plan.total_messages,
                        "attachments": plan.total_attachments,
                        PLATFORM_OPERATOR_COMMAND: True,
                    },
                )
                await session.commit()

        return UserExportReceipt(path=destination, plan=plan, exported_at=exported_at)
