"""What the platform operator's server commands share: `switch-orgs`,
`switch-accounts`, `switch-connector-apps`, `switch-promote-org-admin`,
`switch-suspend` and `switch-auto-route`.

The operator has no pages in the dashboard. What they do across the whole
deployment they do with these commands, run where switch-core runs, with its
configuration. Each change is recorded in the audit log as the equivalent
dashboard action is, with no actor, since no account is behind it, and
`PLATFORM_OPERATOR_COMMAND` set. Each command that changes something takes
`--execute` where the change is hard to undo, and shows what it would do
without it.
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import sys
import uuid
from collections.abc import AsyncIterator, Callable, Coroutine
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core.announcer import Announcer
from switch_core.config import SwitchConfig
from switch_core.db.engine import (
    connection_name,
    create_engine_from_config,
    create_session_factory,
    create_unpooled_engine,
)
from switch_core.db.models import User
from switch_core.db.runtime_role import verify_restricted_role
from switch_core.db.stores.user_store import UserStore
from switch_core.gateway.invite_mail import SmtpInviteMailer
from switch_core.organization_admin_notices import OrganizationAdminNotices
from switch_core.signals import SignalBus
from switch_core.skill_storage import (
    configure_skill_storage,
    drain_skill_storage,
    reset_skill_blob_store,
)
from switch_core.tenant_context import no_tenant


class CommandRefused(Exception):
    """The command can't do what it was asked; the message says why, for the
    operator."""


def print_refusal(refused: CommandRefused) -> None:
    """Say on standard error why the command refused, after everything it
    has printed so far: standard output is buffered when it isn't a
    terminal, and would otherwise come out after this line."""
    sys.stdout.flush()
    print(f"Refused: {refused}", file=sys.stderr)


@asynccontextmanager
async def database(
    config: SwitchConfig,
    *,
    restricted: bool,
    application_name: str | None = None,
) -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    """Sessions on the server's database. With `restricted`, refuses a
    connection the tenant policies don't bind (`RuntimeRoleError`), as a
    command must whose work relies on them to keep to one workspace.

    For command processes only: replaces and resets the process-global skill
    blob store.
    """
    engine = create_engine_from_config(
        config,
        application_name
        or connection_name(f"operator-command-{uuid.uuid4().hex[:8]}", "pool"),
    )
    try:
        if restricted:
            await verify_restricted_role(engine)
        session_factory = create_session_factory(engine)
        configure_skill_storage(config, session_factory)
        yield session_factory
    finally:
        await drain_skill_storage(timeout=None)
        reset_skill_blob_store()
        await engine.dispose()


@asynccontextmanager
async def signals(
    config: SwitchConfig,
    session_factory: async_sessionmaker[AsyncSession],
    command: str,
) -> AsyncIterator[SignalBus]:
    """A signal bus that only sends, to tell the running servers what the
    command changed. What was published is sent before this returns."""
    announcer = Announcer(session_factory)
    process_id = f"{command}-{uuid.uuid4().hex[:8]}"
    bus = SignalBus(
        session_factory,
        lambda: create_unpooled_engine(config, connection_name(process_id, "signals")),
        process_id=process_id,
        announcer=announcer,
    )
    await announcer.start()
    try:
        yield bus
    finally:
        await announcer.stop()


def admin_notices(
    config: SwitchConfig, session_factory: async_sessionmaker[AsyncSession]
) -> OrganizationAdminNotices:
    """E-mails to an organization's admins, through the relay invitations go
    through, as the server sends them."""
    return OrganizationAdminNotices(
        session_factory=session_factory,
        mailer=(
            SmtpInviteMailer.from_config(config)
            if config.invite_email_enabled
            else None
        ),
        dashboard_base_url=config.dashboard_base_url,
    )


def read_text_file(path: Path, what: str) -> str:
    """The text of the file at `path`, which `what` names in a refusal: one
    that is missing, can't be read or isn't text is refused in plain words
    rather than a traceback."""
    try:
        return path.read_text(encoding="utf-8")
    except OSError as error:
        raise CommandRefused(
            f"Can't read {what} {path}: {error.strerror or error}."
        ) from None
    except UnicodeDecodeError:
        raise CommandRefused(f"{what.capitalize()} {path} isn't UTF-8 text.") from None


async def account_by_email(
    session_factory: async_sessionmaker[AsyncSession], email: str
) -> User:
    """The account with `email`, matched without regard to case."""
    with no_tenant():
        async with session_factory() as session:
            user = await UserStore().get_by_email(session, email)
    if user is None:
        raise CommandRefused(f"No account has the email {email}.")
    return user


async def account_by_email_or_id(
    session_factory: async_sessionmaker[AsyncSession], identifier: str
) -> User:
    """The account matching `identifier` by exact user ID or case-insensitive email."""
    with no_tenant():
        async with session_factory() as session:
            store = UserStore()
            user = await store.get(session, identifier)
            if user is None:
                user = await store.get_by_email(session, identifier)
    if user is None:
        raise CommandRefused(f"No account matches id or email {identifier}.")
    return user


def run(
    parser: argparse.ArgumentParser,
    command: Callable[[SwitchConfig, argparse.Namespace], Coroutine[Any, Any, int]],
) -> None:
    """Parse the arguments, then run `command` with the server's
    configuration and exit with what it returns."""
    arguments = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    raise SystemExit(asyncio.run(command(SwitchConfig(), arguments)))
