"""Reporting what happens to a person's place in Switch: joining a workspace,
and the role they hold there."""

from __future__ import annotations

from contextlib import AbstractContextManager
from datetime import UTC, datetime
from typing import Literal

from sqlalchemy.ext.asyncio import AsyncSession

from switch_core.connections.loader import CATALOG as SERVICE_CATALOG
from switch_core.providers.registry import agent_providers
from switch_core.telemetry.attribution import attributed, current_attribution
from switch_core.telemetry.service import (
    TelemetryService,
    emit_after_commit,
    emit_safely,
)

JoinedVia = Literal[
    "invitation",
    "invite_link",
    "domain",
    "admin_added",
    "created",
    "default_workspace",
    "organization",
]


def as_person(
    person: str | None, *, on_behalf: bool, chat_account: str | None = None
) -> AbstractContextManager[None]:
    """Report what is emitted inside the block as `person`'s, through
    whatever this task came through: for an event about someone the task is
    not bound to. `on_behalf` when they did not do it themselves just now
    (their cloud machine waking, an admin adding them), so it never counts
    them as active; not when the request is theirs but arrived without them
    signed in (a sign-in coming back from a provider, a link they confirmed
    from a chat app). With the chat account it concerns, when it is about one
    (`attribution.chat_account_key`)."""
    return attributed(
        current_attribution().source,
        person=person,
        chat_account=chat_account,
        on_behalf=on_behalf,
    )


def hours_since(at: object) -> float | None:
    """Hours from `at` to now, to a tenth, for an `hours_since_*` property;
    None when `at` is not a time (a row not read back from the database)."""
    if not isinstance(at, datetime):
        return None
    when = at if at.tzinfo else at.replace(tzinfo=UTC)
    return max(0.0, round((datetime.now(UTC) - when).total_seconds() / 3600, 1))


def report_workspace_leave(
    session: AsyncSession,
    telemetry: TelemetryService | None,
    *,
    removed_by: Literal["self", "admin", "directory"],
    person: str,
) -> None:
    """`workspace_member_removed` once `session` commits, as the person who
    left, whoever's request or which directory change took them out: on
    their behalf unless they left themselves."""
    with as_person(person, on_behalf=removed_by != "self"):
        emit_after_commit(
            session,
            telemetry,
            "workspace_member_removed",
            {"removed_by": removed_by},
        )


def workspace_role(role: str) -> str:
    """A workspace role as telemetry names it: `admin`, or `member` for
    anything else a membership holds."""
    return "admin" if role == "admin" else "member"


def report_workspace_join(
    session: AsyncSession,
    telemetry: TelemetryService | None,
    *,
    via: JoinedVia,
    role: str,
    person: str,
) -> None:
    """`workspace_member_joined` once `session` commits, as the person who
    joined, whoever's request made the join: on their behalf when an admin
    or their organization's directory put them there."""
    with as_person(person, on_behalf=via in ("admin_added", "organization")):
        emit_after_commit(
            session,
            telemetry,
            "workspace_member_joined",
            {"via": via, "role": workspace_role(role)},
        )


def service_of(service: str) -> str:
    """A service connection's slug, or `other` for one the catalog has not
    named."""
    return service if service in SERVICE_CATALOG else "other"


def report_service_connected(
    telemetry: TelemetryService | None,
    service: str,
    method: Literal["oauth", "token"],
) -> None:
    """`service_connected`, as the person whose request connected it."""
    emit_safely(
        telemetry,
        "service_connected",
        {"service": service_of(service), "method": method},
    )


def provider_of(provider: str) -> str:
    """A provider id as telemetry names it, or `other` for one Switch does not
    run agents with."""
    return provider if provider in {each.id for each in agent_providers()} else "other"
