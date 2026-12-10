"""Trial-end warning, export offer, conversion cancellation, and 30-day purge."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core.authz import ORGANIZATION_ADMIN_ROLE
from switch_core.db.models import Organization, OrganizationMember, User
from switch_core.db.session_scope import organization_session
from switch_core.retention.trial_lifecycle import (
    TRIAL_PURGE_GRACE,
    TrialLifecycleService,
)
from switch_core.tenant_context import no_tenant

TRIAL_END = datetime(2027, 3, 9, 0, 0, tzinfo=UTC)


@pytest.mark.asyncio
async def test_trial_lifecycle_warns_schedules_and_purges_unpaid_orgs_only(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    with no_tenant():
        async with session_factory() as db, db.begin():
            unpaid_admin = User(
                name="Unpaid Admin", email="unpaid@example.invalid", role="user"
            )
            paid_admin = User(
                name="Paid Admin", email="paid@example.invalid", role="user"
            )
            unpaid_org = Organization(
                slug="trial-unpaid",
                name="Trial Unpaid",
                trial_ends_at=TRIAL_END,
            )
            paid_org = Organization(
                slug="trial-paid",
                name="Trial Paid",
                trial_ends_at=TRIAL_END,
            )
            db.add_all([unpaid_admin, paid_admin, unpaid_org, paid_org])
            await db.flush()
            unpaid_id = unpaid_org.id
            paid_id = paid_org.id
            db.add_all(
                [
                    OrganizationMember(
                        organization_id=unpaid_id,
                        user_id=unpaid_admin.id,
                        role=ORGANIZATION_ADMIN_ROLE,
                    ),
                    OrganizationMember(
                        organization_id=paid_id,
                        user_id=paid_admin.id,
                        role=ORGANIZATION_ADMIN_ROLE,
                    ),
                ]
            )

    mailer = AsyncMock()
    purged_calls: list[str] = []

    async def fake_purge(org_id: str) -> None:
        purged_calls.append(org_id)

    service = TrialLifecycleService(
        session_factory,
        mailer=mailer,
        dashboard_base_url="https://app.switch-hosted.com",
        on_purge_due=fake_purge,
    )

    # Mark paid org as converted before warning window
    await service.mark_converted(paid_id, TRIAL_END - timedelta(days=10))

    # 10 days before trial end: outside warning window, nothing sent
    early = await service.sweep(TRIAL_END - timedelta(days=10))
    assert early.warned_org_ids == ()
    assert early.due_for_purge_org_ids == ()
    assert mailer.send_plain_notice.await_count == 0

    # 5 days before trial end: unpaid org warned + scheduled for +30d purge
    warn = await service.sweep(TRIAL_END - timedelta(days=5))
    assert warn.warned_org_ids == (unpaid_id,)
    assert warn.due_for_purge_org_ids == ()
    assert mailer.send_plain_notice.await_count == 1
    call_kwargs = mailer.send_plain_notice.await_args.kwargs
    assert call_kwargs["to"] == "unpaid@example.invalid"
    assert "export" in call_kwargs["body"].lower()
    assert "30 days" in call_kwargs["body"].lower()

    # Subsequent sweep does not double-warn
    repeat = await service.sweep(TRIAL_END + timedelta(days=1))
    assert repeat.warned_org_ids == ()
    assert repeat.due_for_purge_org_ids == ()
    assert mailer.send_plain_notice.await_count == 1

    # At trial_ends_at + 30 days: dry-run reports due without purging
    due_dry = await service.sweep(TRIAL_END + TRIAL_PURGE_GRACE, execute_purge=False)
    assert due_dry.due_for_purge_org_ids == (unpaid_id,)
    assert due_dry.purged_org_ids == ()
    assert purged_calls == []

    # With execute_purge=True: triggers purge for unpaid org only
    due_exec = await service.sweep(TRIAL_END + TRIAL_PURGE_GRACE, execute_purge=True)
    assert due_exec.purged_org_ids == (unpaid_id,)
    assert purged_calls == [unpaid_id]

    async with organization_session(session_factory, paid_id) as db:
        paid = await db.get(Organization, paid_id)
        assert paid is not None
        assert paid.trial_converted_at is not None
        assert paid.trial_purge_scheduled_at is None


@pytest.mark.asyncio
async def test_trial_lifecycle_never_schedules_without_delivery_or_purges_in_same_pass(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    with no_tenant():
        async with session_factory() as db, db.begin():
            admin = User(
                name="Backfilled Admin", email="backfill@example.invalid", role="user"
            )
            org = Organization(
                slug="trial-backfill",
                name="Trial Backfill",
                trial_ends_at=TRIAL_END,
            )
            db.add_all([admin, org])
            await db.flush()
            org_id = org.id
            db.add(
                OrganizationMember(
                    organization_id=org_id,
                    user_id=admin.id,
                    role=ORGANIZATION_ADMIN_ROLE,
                )
            )

    # 60 days past trial_ends_at with no mailer: must NOT record warning or schedule purge
    late_now = TRIAL_END + timedelta(days=60)
    no_mail = await TrialLifecycleService(session_factory, mailer=None).sweep(
        late_now, execute_purge=True
    )
    assert no_mail.warned_org_ids == ()
    assert no_mail.due_for_purge_org_ids == ()
    assert no_mail.purged_org_ids == ()

    # Failing mailer: must NOT record warning or schedule purge
    failing_mailer = AsyncMock()
    failing_mailer.send_plain_notice.side_effect = RuntimeError("smtp down")
    failed = await TrialLifecycleService(session_factory, mailer=failing_mailer).sweep(
        late_now, execute_purge=True
    )
    assert failed.warned_org_ids == ()
    assert failed.due_for_purge_org_ids == ()

    # Working mailer on already-expired trial: warns and schedules 30d from delivery,
    # NOT due in the same pass
    ok_mailer = AsyncMock()
    warned = await TrialLifecycleService(session_factory, mailer=ok_mailer).sweep(
        late_now, execute_purge=True
    )
    assert warned.warned_org_ids == (org_id,)
    assert warned.due_for_purge_org_ids == ()
    assert warned.purged_org_ids == ()
    async with organization_session(session_factory, org_id) as db:
        row = await db.get(Organization, org_id)
        assert row is not None
        assert row.trial_warning_sent_at == late_now
        assert row.trial_purge_scheduled_at == late_now + TRIAL_PURGE_GRACE
