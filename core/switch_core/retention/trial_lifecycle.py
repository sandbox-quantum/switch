"""Trial-end data lifecycle: warn unpaid trial orgs, offer export, purge within 30 days.

Unpaid trial organizations have `organizations.trial_ends_at` set and
`trial_converted_at` NULL:
1. Starting `TRIAL_WARNING_LEAD` (7 days) before `trial_ends_at`, all
   `org_admin`s receive an email warning them of the trial end date, offering
   a data export, and stating the scheduled deletion date
   (`max(trial_ends_at, now) + 30 days`).
2. `trial_warning_sent_at` and `trial_purge_scheduled_at` are recorded only
   after at least one warning email is actually delivered, so an organization
   is never scheduled for purge without an admin having been notified and never
   warned and purged in the same pass.
3. Once `trial_purge_scheduled_at` elapses on a subsequent pass without
   conversion, the organization is reported in `due_for_purge` and — when
   `execute_purge=True` — handed to `on_purge_due` (e.g. `OrganizationPurge`).
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime, timedelta

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core.authz import ORGANIZATION_ADMIN_ROLE
from switch_core.db.models import Organization, OrganizationMember, User
from switch_core.db.session_scope import organization_session
from switch_core.db.tenant_lookup import all_organization_ids
from switch_core.gateway.invite_mail import PlainNoticeMailer

logger = logging.getLogger(__name__)

#: Grace period after trial expiry (and after warning delivery) before an unpaid
#: trial org's data is purged.
TRIAL_PURGE_GRACE = timedelta(days=30)
#: How early before `trial_ends_at` to warn org admins and offer an export.
TRIAL_WARNING_LEAD = timedelta(days=7)


@dataclass(frozen=True)
class TrialSweepResult:
    warned_org_ids: tuple[str, ...]
    due_for_purge_org_ids: tuple[str, ...]
    purged_org_ids: tuple[str, ...]


class TrialLifecycleService:
    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        *,
        mailer: PlainNoticeMailer | None = None,
        dashboard_base_url: str = "",
        on_purge_due: Callable[[str], Awaitable[None]] | None = None,
    ) -> None:
        self._sessions = session_factory
        self._mailer = mailer
        self._dashboard_base_url = dashboard_base_url.rstrip("/")
        self._on_purge_due = on_purge_due

    async def mark_converted(self, organization_id: str, now: datetime) -> None:
        """Record that an organization converted to paid, cancelling any purge."""
        async with (
            organization_session(self._sessions, organization_id) as session,
            session.begin(),
        ):
            org = await session.get(Organization, organization_id)
            if org is None:
                return
            org.trial_converted_at = now
            org.trial_purge_scheduled_at = None

    async def sweep(
        self, now: datetime, *, execute_purge: bool = False
    ) -> TrialSweepResult:
        """Inspect every organization for trial-end warnings and due purges."""
        warned: list[str] = []
        due: list[str] = []
        purged: list[str] = []

        for org_id in sorted(await all_organization_ids(self._sessions)):
            admin_emails: list[str] = []
            org_name = ""
            trial_ends_at: datetime | None = None
            purge_at: datetime | None = None
            should_warn = False
            is_due = False

            async with organization_session(self._sessions, org_id) as session:
                org = await session.get(Organization, org_id)
                if org is None or org.trial_ends_at is None:
                    continue
                if org.trial_converted_at is not None:
                    continue
                org_name = org.name
                trial_ends_at = org.trial_ends_at

                if (
                    org.trial_warning_sent_at is None
                    and now >= org.trial_ends_at - TRIAL_WARNING_LEAD
                ):
                    should_warn = True
                    purge_at = max(org.trial_ends_at, now) + TRIAL_PURGE_GRACE
                    admin_emails = list(
                        (
                            await session.scalars(
                                select(User.email)
                                .join(
                                    OrganizationMember,
                                    OrganizationMember.user_id == User.id,
                                )
                                .where(
                                    OrganizationMember.organization_id == org_id,
                                    OrganizationMember.role == ORGANIZATION_ADMIN_ROLE,
                                )
                            )
                        ).all()
                    )
                elif (
                    org.trial_warning_sent_at is not None
                    and org.trial_purge_scheduled_at is not None
                    and now >= org.trial_purge_scheduled_at
                ):
                    is_due = True

            if should_warn and trial_ends_at is not None and purge_at is not None:
                if self._mailer is None:
                    logger.warning(
                        "Cannot send trial-end warning for org %s: no mailer configured",
                        org_id,
                    )
                elif not admin_emails:
                    logger.warning(
                        "Cannot send trial-end warning for org %s: no org_admin recipients",
                        org_id,
                    )
                else:
                    export_note = (
                        f"You can request or download a full data export before "
                        f"{purge_at.date().isoformat()}."
                    )
                    if self._dashboard_base_url:
                        export_note += f" ({self._dashboard_base_url})"
                    subject = (
                        f"Action required: {org_name} Switch trial ends "
                        f"{trial_ends_at.date().isoformat()} — export your data"
                    )
                    body = (
                        f"Your Switch free trial for {org_name} ends on "
                        f"{trial_ends_at.date().isoformat()}.\n\n"
                        f"If your organization does not upgrade to a paid plan, "
                        f"all organization data will be permanently deleted on "
                        f"{purge_at.date().isoformat()} (30 days after notice / trial end).\n\n"
                        f"{export_note}\n"
                    )
                    delivered = 0
                    for email in admin_emails:
                        try:
                            await self._mailer.send_plain_notice(
                                to=email, subject=subject, body=body
                            )
                            delivered += 1
                        except Exception:
                            logger.warning(
                                "Could not send trial-end warning for org %s to %s",
                                org_id,
                                email,
                                exc_info=True,
                            )
                    if delivered > 0:
                        async with (
                            organization_session(self._sessions, org_id) as session,
                            session.begin(),
                        ):
                            org = await session.get(Organization, org_id)
                            if (
                                org is not None
                                and org.trial_converted_at is None
                                and org.trial_warning_sent_at is None
                            ):
                                org.trial_warning_sent_at = now
                                org.trial_purge_scheduled_at = purge_at
                        warned.append(org_id)

            if is_due:
                due.append(org_id)
                if execute_purge and self._on_purge_due is not None:
                    await self._on_purge_due(org_id)
                    purged.append(org_id)

        return TrialSweepResult(
            warned_org_ids=tuple(warned),
            due_for_purge_org_ids=tuple(due),
            purged_org_ids=tuple(purged),
        )
