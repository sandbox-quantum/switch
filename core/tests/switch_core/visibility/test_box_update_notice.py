"""The owner notice for a critical box image update: who it goes to, what it
says and doesn't, and what happens with no relay or a failing one. Against a
real database."""

from __future__ import annotations

import logging
import uuid
from datetime import UTC, datetime

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core.db.models import Organization, Tenant, TenantMember, User
from switch_core.gateway.invite_mail import SmtpInviteMailer, build_box_update_message
from switch_core.visibility.box_update_notice import (
    BoxUpdateEmail,
    BoxUpdateNoticeFailed,
    notify_box_update,
)

STOP_AT = datetime(2026, 12, 2, 15, 30, tzinfo=UTC)


class _Mailer:
    def __init__(self, fail: bool = False) -> None:
        self.sent: list[BoxUpdateEmail] = []
        self.fail = fail

    async def send_box_update(self, email: BoxUpdateEmail) -> None:
        if self.fail:
            raise OSError("relay down")
        self.sent.append(email)


async def _owner_in_workspace(
    session_factory: async_sessionmaker[AsyncSession], *, member: bool = True
) -> tuple[str, str, str]:
    """A workspace and a person, a member of it unless `member` is False.
    Returns the person's id and email and the workspace's id."""
    tag = uuid.uuid4().hex[:6]
    async with session_factory() as session:
        session.add(Organization(id=f"org-{tag}", slug=f"org-{tag}", name="Org"))
        await session.flush()
        session.add(
            Tenant(
                id=f"ws-{tag}",
                slug=f"ws-{tag}",
                name="Research <Lab>",
                organization_id=f"org-{tag}",
            )
        )
        user = User(name=f"u-{tag}", email=f"u-{tag}@example.test", role="user")
        session.add(user)
        await session.flush()
        if member:
            session.add(
                TenantMember(tenant_id=f"ws-{tag}", user_id=user.id, role="member")
            )
        await session.commit()
        return user.id, user.email, f"ws-{tag}"


async def test_the_owner_is_emailed_the_workspace_severity_and_stop_time(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    owner_id, email, tenant_id = await _owner_in_workspace(session_factory)
    mailer = _Mailer()
    await notify_box_update(
        session_factory,
        mailer,
        owner_id=owner_id,
        tenant_id=tenant_id,
        severity="critical",
        stop_at=STOP_AT,
    )
    assert mailer.sent == [
        BoxUpdateEmail(
            to=email,
            workspace_name="Research <Lab>",
            severity="critical",
            stop_at=STOP_AT,
        )
    ]


async def test_someone_not_in_the_workspace_is_never_told(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    owner_id, _, tenant_id = await _owner_in_workspace(session_factory, member=False)
    mailer = _Mailer()
    with pytest.raises(BoxUpdateNoticeFailed):
        await notify_box_update(
            session_factory,
            mailer,
            owner_id=owner_id,
            tenant_id=tenant_id,
            severity="critical",
            stop_at=STOP_AT,
        )
    assert mailer.sent == []


async def test_an_unknown_owner_or_workspace_raises(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    owner_id, _, tenant_id = await _owner_in_workspace(session_factory)
    for owner, tenant in ((str(uuid.uuid4()), tenant_id), (owner_id, "ws-gone")):
        with pytest.raises(BoxUpdateNoticeFailed):
            await notify_box_update(
                session_factory,
                _Mailer(),
                owner_id=owner,
                tenant_id=tenant,
                severity="critical",
                stop_at=STOP_AT,
            )


async def test_no_relay_logs_a_warning_and_returns(
    session_factory: async_sessionmaker[AsyncSession], caplog: pytest.LogCaptureFixture
) -> None:
    owner_id, email, tenant_id = await _owner_in_workspace(session_factory)
    with caplog.at_level(
        logging.WARNING, logger="switch_core.visibility.box_update_notice"
    ):
        await notify_box_update(
            session_factory,
            None,
            owner_id=owner_id,
            tenant_id=tenant_id,
            severity="critical",
            stop_at=STOP_AT,
        )
    assert "no SMTP relay" in caplog.text and email not in caplog.text


async def test_a_failing_relay_raises(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    owner_id, _, tenant_id = await _owner_in_workspace(session_factory)
    with pytest.raises(BoxUpdateNoticeFailed, match="relay down"):
        await notify_box_update(
            session_factory,
            _Mailer(fail=True),
            owner_id=owner_id,
            tenant_id=tenant_id,
            severity="critical",
            stop_at=STOP_AT,
        )


def test_the_email_says_when_and_why_and_names_no_box() -> None:
    message = build_box_update_message(
        BoxUpdateEmail(
            to="owner@example.test",
            workspace_name="Research\n<Lab>",
            severity="critical",
            stop_at=STOP_AT,
        ),
        "switch@example.test",
    )
    assert (
        message["Subject"]
        == "Your Switch cloud machine in Research <Lab> restarts at 2026-12-02 15:30 UTC"
    )
    assert message["To"] == "owner@example.test"
    text = message.get_body(("plain",)).get_content()
    html_part = message.get_body(("html",)).get_content()
    assert (
        "needs an update" in text
        and "2026-12-02 15:30 UTC" in text
        and "files are kept" in text
    )
    assert "&lt;Lab&gt;" in html_part and "<Lab>" not in html_part
    for leak in ("sha256", "box-", "namespace"):
        assert leak not in text and leak not in html_part


async def test_the_smtp_mailer_sends_it(monkeypatch: pytest.MonkeyPatch) -> None:
    mailer = SmtpInviteMailer(
        host="smtp.example.test",
        port=587,
        tls="starttls",
        username=None,
        password=None,
        sender="switch@example.test",
    )
    sent: list[object] = []
    monkeypatch.setattr(mailer, "_send", sent.append)
    await mailer.send_box_update(
        BoxUpdateEmail(
            to="owner@example.test",
            workspace_name="Lab",
            severity="critical",
            stop_at=STOP_AT,
        )
    )
    assert [m["To"] for m in sent] == ["owner@example.test"]  # type: ignore[index]


def test_a_critical_email_says_running_replies_will_be_stopped_and_others_don_t() -> (
    None
):
    def parts(severity: str) -> tuple[str, str]:
        message = build_box_update_message(
            BoxUpdateEmail(
                to="owner@example.test",
                workspace_name="Lab",
                severity=severity,  # type: ignore[arg-type]
                stop_at=STOP_AT,
            ),
            "switch@example.test",
        )
        return (
            message.get_body(("plain",)).get_content(),
            message.get_body(("html",)).get_content(),
        )

    text, html_part = parts("critical")
    assert (
        "urgent update" in text
        and "replies still running at 2026-12-02 15:30 UTC will be stopped" in text
    )
    assert "urgent update" in html_part
    text, html_part = parts("high")
    assert "urgent" not in text and "urgent" not in html_part
