"""The official Signal app: the server's own signal-cli daemon, holding each
workspace's linked account.

Signal has no OAuth, no webhooks and no bot to add. A workspace installs the
app by linking the daemon as a device of the phone that holds its team
account (`linking.py`), and the install row that link writes, keyed by the
account's ACI and never its number, is what says which workspace owns the
account: the unique index on `messaging_installs` lets one workspace hold an
account, and a second one lets a workspace hold one Signal install.

Every shared Signal bridge runs on the one daemon, handed to it as it starts
(`attach_if_shared`), and may start only for its tenant's live install of its
account (`workspace_of_bridge`). It asks again before each time it opens the
account's stream, and before it deletes the account (`holder_of`), since a
bridge can outlive its install. Disconnecting deletes the daemon's copy of
the account (`release`); so does the bridge's own `withdraw`, unless another
connection's install holds the account by then.
"""

from __future__ import annotations

import logging
from collections.abc import Iterable, Mapping
from datetime import datetime
from typing import ClassVar

import httpx
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core.bridges.collaboration.adapter import PlatformAdapter
from switch_core.bridges.collaboration.install import (
    InboundWebhook,
    InstallGrant,
    MessagingAppInstaller,
    MessagingInstallError,
    WebhookAuthenticityError,
    WebhookEndpoint,
    WebhookPayloadError,
)
from switch_core.bridges.collaboration.signal.adapter import (
    AccountHolder,
    SignalAdapter,
)
from switch_core.bridges.collaboration.signal.daemon import (
    SignalAccount,
    SignalDaemon,
    SignalDaemonError,
    normalize_aci,
)
from switch_core.db.models import CollaborationBridge, MessagingInstall
from switch_core.db.session_scope import tenant_session
from switch_core.db.stores.collaboration_bridge_store import CollaborationBridgeStore
from switch_core.db.stores.messaging_daemon_store import MessagingDaemonStore
from switch_core.db.stores.messaging_install_store import MessagingInstallStore
from switch_core.db.stores.messaging_link_lease_store import SERVER_DAEMON
from switch_core.db.tenant_lookup import tenant_of_messaging_install

logger = logging.getLogger(__name__)

PLATFORM = "signal"

#: What the health check keeps on an install whose account the daemon no
#: longer lists (`upkeep.py`): when it was first missed, and when the
#: workspace was told to link it again. Both are cleared when it is back.
ACCOUNT_MISSING_SINCE = "account_missing_since"
RELINK_NEEDED_SINCE = "relink_needed_since"
#: When the upkeep deleted the install's account because its phone never
#: confirmed it in time. The connection stays, telling its admin to start
#: over, and the health check no longer counts the account as missing.
UNCONFIRMED_DELETED_AT = "unconfirmed_deleted_at"
HEALTH_CLEARED: Mapping[str, object] = {
    ACCOUNT_MISSING_SINCE: None,
    RELINK_NEEDED_SINCE: None,
}


def bridge_name(account: SignalAccount) -> str:
    """What the connection is called: the team's own number, or for an
    account with none, the start of its ACI."""
    return account.number or f"Signal account {account.aci[:8]}"


def overdue_unconfirmed_account(
    bridge: CollaborationBridge, overdue_before: datetime
) -> str | None:
    """The ACI of a connection on the official app whose phone never
    confirmed it, once its code was issued before `overdue_before`; None
    for any other connection. Read from the row the adapter saves
    (`adapter_state["confirmation"]`)."""
    config = bridge.connection_config or {}
    if config.get("event_delivery") != "shared":
        return None
    aci = normalize_aci(str(config.get("account") or ""))
    stored = (bridge.adapter_state or {}).get("confirmation")
    if aci is None or not isinstance(stored, dict) or stored.get("confirmed_at"):
        return None
    if normalize_aci(str(stored.get("account") or "")) != aci:
        return None
    try:
        issued_at = datetime.fromisoformat(str(stored.get("issued_at")))
    except ValueError:
        return None
    return aci if issued_at < overdue_before else None


def bridge_for_unpointed_install(
    bridges: Iterable[CollaborationBridge], install: MessagingInstall
) -> str | None:
    """The connection an install that points at no bridge yet is to point
    at: the newest on the official app reading the install's account that
    was made since the install was, as the install flow makes it. One made
    before is an earlier install's, left behind. None while there is none."""
    made_since = [
        bridge
        for bridge in bridges
        if bridge.type == PLATFORM
        and (bridge.connection_config or {}).get("event_delivery") == "shared"
        and normalize_aci(str((bridge.connection_config or {}).get("account")))
        == install.external_workspace_id
        and bridge.created_at >= install.installed_at
    ]
    if not made_since:
        return None
    return max(made_since, key=lambda bridge: bridge.created_at).id


def account_grant(account: SignalAccount) -> InstallGrant:
    """A linked account in the shape the rest of an install takes. The
    number rides in `platform_data` only as far as the connection config;
    the install row is keyed by the ACI and keeps none of it."""
    return InstallGrant(
        external_workspace_id=account.aci,
        workspace_name=bridge_name(account),
        bot_token=None,
        scopes="",
        platform_data={"number": account.number},
    )


class SignalInstaller(MessagingAppInstaller):
    platform: ClassVar[str] = PLATFORM
    # Events come over each account's stream from the daemon, not webhooks.
    webhook_endpoints: ClassVar[frozenset[WebhookEndpoint]] = frozenset()
    installs_by_link = True

    def __init__(
        self,
        *,
        daemon: SignalDaemon,
        session_factory: async_sessionmaker[AsyncSession],
        installs: MessagingInstallStore,
    ) -> None:
        self._daemon = daemon
        self._session_factory = session_factory
        self._installs = installs
        self._bridges = CollaborationBridgeStore()
        self._daemon_accounts = MessagingDaemonStore()

    @property
    def daemon(self) -> SignalDaemon:
        return self._daemon

    def authorize_url(self, *, state: str, redirect_uri: str) -> str:
        raise MessagingInstallError(
            "Signal is installed by linking a phone, not through a consent screen"
        )

    async def redeem(self, *, code: str, redirect_uri: str) -> InstallGrant:
        raise MessagingInstallError(
            "Signal is installed by linking a phone; there is no code to redeem"
        )

    async def revoke(self, *, bot_token: str) -> None:
        raise MessagingInstallError("A Signal install holds no token to revoke")

    async def verify_webhook(
        self,
        *,
        endpoint: WebhookEndpoint,
        headers: Mapping[str, str],
        query: Mapping[str, str],
        body: bytes,
    ) -> None:
        raise WebhookAuthenticityError("The official Signal app takes no webhooks")

    def parse_webhook(
        self,
        *,
        endpoint: WebhookEndpoint,
        headers: Mapping[str, str],
        query: Mapping[str, str],
        body: bytes,
    ) -> list[InboundWebhook]:
        raise WebhookPayloadError("The official Signal app takes no webhooks")

    def workspace_of_event(self, payload: Mapping[str, object]) -> str:
        raise WebhookPayloadError("The official Signal app takes no webhooks")

    def revocation_of_event(self, payload: Mapping[str, object]) -> str | None:
        return None

    def workspace_of_bridge(
        self, connection_config: Mapping[str, object]
    ) -> str | None:
        """A shared connection names the account it reads by ACI, and only
        its tenant's live install of that account lets it start. An own
        connection reaches only its own daemon."""
        if connection_config.get("event_delivery") != "shared":
            return None
        account = connection_config.get("account")
        if not isinstance(account, str) or normalize_aci(account) is None:
            raise MessagingInstallError(
                "A connection on the official Signal app names no account ACI"
            )
        return normalize_aci(account)

    async def release(self, *, external_workspace_id: str) -> str | None:
        """Delete the daemon's copy of the account: its keys, sessions and
        messages, and note that Switch deleted it, so the upkeep does not
        take the daemon leaving it out for a fault. Already gone counts as
        done. A daemon that could not open the account's files, and does
        not hold it, deletes nothing: the disconnect goes ahead, the account
        is marked for the upkeep to delete (`mark_delete_on_sight`), and the
        operator is warned and the admin told. Any other failure leaves the
        keys on the daemon and refuses the disconnect, to be tried again."""
        try:
            deletion = await self._daemon.delete_local_account_data(
                external_workspace_id
            )
        except SignalDaemonError as exc:
            raise MessagingInstallError(
                f"The server's Signal daemon would not delete account "
                f"{external_workspace_id}: {exc}. Its keys are still on the "
                "daemon; disconnect again to retry."
            ) from exc
        except httpx.HTTPError as exc:
            raise MessagingInstallError(
                f"The server's Signal daemon could not be reached to delete "
                f"account {external_workspace_id} ({exc!r}). Its keys are still "
                "on the daemon; disconnect again to retry."
            ) from exc
        if deletion == "not_held":
            async with self._session_factory() as session:
                await self._daemon_accounts.mark_delete_on_sight(
                    session, daemon=SERVER_DAEMON, aci=external_workspace_id
                )
                await session.commit()
            logger.warning(
                "The server's Signal daemon deleted nothing of Signal account %s "
                "as its install ended: it could not open the account's files, "
                "so its keys may still be on the daemon's volume, and its next "
                "restart may fail on them for every workspace. Remove them by "
                "hand as in the Signal docs' operator runbook, 'A corrupt "
                "account stops the daemon', and see 'An account missing from "
                "the daemon' there; a restart is enough only if the failure was "
                "transient. Switch keeps asking the daemon to delete the "
                "account until it does.",
                external_workspace_id,
            )
            return (
                "The server's Signal daemon couldn't open this account's files "
                "to delete them, so Switch's copy of the account may still be "
                "on the daemon. Switch or the server's operator deletes it, and "
                "the operator is warned in Switch's log. Remove Switch under "
                "Linked devices on the phone too."
            )
        async with self._session_factory() as session:
            await self._daemon_accounts.note_deleted(
                session, daemon=SERVER_DAEMON, aci=external_workspace_id
            )
            await session.commit()
        logger.info(
            "Deleted Signal account %s from the server's daemon",
            external_workspace_id,
        )
        return None

    def shared_connection(self) -> SignalDaemon:
        return self._daemon

    def connection_config(self, grant: InstallGrant) -> dict[str, object]:
        number = grant.platform_data.get("number")
        return {
            "event_delivery": "shared",
            "account": grant.external_workspace_id,
            "number": number if isinstance(number, str) else None,
        }

    def attach_if_shared(self, adapter: PlatformAdapter) -> None:
        """Bridge-starting listener: hand a connection on the official app
        the server's daemon, the way to ask whether its account must be
        linked again, and the way to ask who holds it."""
        if isinstance(adapter, SignalAdapter) and adapter.on_server_daemon:
            adapter.attach_shared_connection(self._daemon)
            adapter.set_relink_check(self.relink_needed)
            adapter.set_install_check(self.holder_of)

    async def holder_of(
        self, tenant_id: str, account: str, bridge_id: str
    ) -> AccountHolder:
        """Who holds `account` now, as `tenant_id`'s connection `bridge_id`
        sees it: that connection, while its tenant's live install of the
        account points at it, or points at no bridge yet and is to point at
        this one (`bridge_for_unpointed_install`), as while the install flow
        registers it; nobody, or nobody while the account waits to be deleted
        (`_nobody_holds`); or another connection. Read across workspaces,
        since the account can be linked into another."""
        aci = normalize_aci(account)
        if aci is None:
            raise ValueError(f"Not a Signal account ACI: {account!r}")
        holder = await tenant_of_messaging_install(self._session_factory, PLATFORM, aci)
        if holder is None:
            return await self._nobody_holds(aci)
        if holder != tenant_id:
            return "another_connection"
        async with tenant_session(self._session_factory, tenant_id) as session:
            install = await self._installs.get_for_workspace(
                session, platform=PLATFORM, external_workspace_id=aci
            )
            if install is None:
                return await self._nobody_holds(aci)
            if install.bridge_id is None:
                bridges = await self._bridges.get_all(session)
                if bridge_for_unpointed_install(bridges, install) == bridge_id:
                    return "this_connection"
                return "another_connection"
        if install.bridge_id == bridge_id:
            return "this_connection"
        return "another_connection"

    async def _nobody_holds(self, aci: str) -> AccountHolder:
        """No install holds the account: gone from the daemon, or still on
        it because the daemon could not delete it as its install ended."""
        async with self._session_factory() as session:
            waiting = await self._daemon_accounts.awaiting_deletion(
                session, daemon=SERVER_DAEMON, aci=aci
            )
        return "deleting" if waiting else "nobody"

    async def relink_needed(self, tenant_id: str, account: str) -> bool:
        """Whether the health check found `tenant_id`'s account gone from the
        daemon twice running, and wants it linked again."""
        async with tenant_session(self._session_factory, tenant_id) as session:
            install = await self._installs.get_for_workspace(
                session, platform=PLATFORM, external_workspace_id=account
            )
        return install is not None and bool(
            install.platform_data.get(RELINK_NEEDED_SINCE)
        )
