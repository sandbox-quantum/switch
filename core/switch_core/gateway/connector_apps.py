"""The apps connectors sign in through, set up for the whole deployment.

`require_deployment_manager` gates every route here, never
`require_tenant_admin`, since one app serves every workspace on the server:
the platform operator, or, on a deployment with exactly one organization,
that organization's `org_admin`s, re-checked on every request so they lose
it once a second organization exists. A workspace admin keeps the switch per
service (`gateway/workspace_services.py`) and nothing more. The operator of a
deployment with several organizations may use `switch-connector-apps` where
switch-core runs (`connector_apps_admin.py`) instead.

Where an app comes from, and why configuration wins over a saved one, is
`connections/app_credentials.py`. A save is checked with the vendor first
(`connections/app_checks.py`) and stored only if the vendor accepts it; it
takes effect at once, in every process (`connections/app_signals.py`). A
check of a saved app stores again what the vendor says of it that Switch
keeps (a GitHub App's slug and permissions) where that changed, so an App
whose write permissions were taken away or added is read-only, or no longer
is, from then on. No response carries a secret: a client secret shows its
last four characters, a private key its fingerprint.
"""

from __future__ import annotations

import json
import logging
import secrets
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass
from datetime import datetime
from typing import Annotated, Any, cast

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import and_, func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core.connections.adapters.github import permission_name
from switch_core.connections.adapters.github_placement import chosen_repositories
from switch_core.connections.app_checks import (
    CheckResult,
    VendorUnreachableError,
    check_app,
)
from switch_core.connections.app_credentials import (
    GITHUB_NEEDS_HTTPS,
    AppSpec,
    AppValues,
    ConnectorApps,
    EffectiveCredentials,
    github_needs_https,
)
from switch_core.connections.broker import ServiceBroker, get_service_broker
from switch_core.connections.github_manifest import (
    CreatedApp,
    ManifestCodeRefusedError,
    ManifestOrganization,
    convert_manifest_code,
    github_app_manifest,
    manifest_form_action,
    redirect_allowed,
)
from switch_core.connections.loader import CATALOG, app_owner
from switch_core.connections.oauth_clients import redirect_uris
from switch_core.connections.registry import every_scope
from switch_core.db.audit import ServerAuditAction, record_server_audit_event
from switch_core.db.models import (
    OrganizationAppCredential,
    ServiceAppCredential,
    ServiceConnection,
    ServiceGrant,
    Tenant,
    User,
)
from switch_core.db.session_scope import tenant_session
from switch_core.db.stores.app_secrets import MissingSecretsError
from switch_core.db.tenant_lookup import all_tenant_ids
from switch_core.gateway.auth import DeploymentManager, require_deployment_manager
from switch_core.gateway.dependencies import get_session, get_session_factory
from switch_core.keys import UndecryptableError
from switch_core.providers.github_installation import GitHubInstallationCredentials

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/connector-apps")

GITHUB_CALLBACK_PATH = "/gateway/provider-connections/github/callback"


def get_connector_apps(request: Request) -> ConnectorApps:
    apps = getattr(request.app.state, "connector_apps", None)
    if not isinstance(apps, ConnectorApps):
        raise RuntimeError("No connector apps are installed on this app.")
    return cast(ConnectorApps, apps)


class SaveApp(BaseModel):
    """A save. A secret left out keeps the stored one; the first save, or
    one replacing a row no key opens, names them all. `replace` says the
    operator means to switch to another app: a different `client_id` is
    refused without it."""

    model_config = ConfigDict(extra="forbid")
    client_id: str = Field(min_length=1, max_length=512, pattern=r"^\S+$")
    client_secret: str | None = Field(default=None, min_length=1, max_length=4096)
    private_key: str | None = Field(default=None, min_length=1, max_length=16384)
    replace: bool
    # The choices the app pins (the account it was made in), for an entry
    # with any; left out, the saved ones stay.
    choices: (
        dict[
            Annotated[str, Field(min_length=1, max_length=64)],
            Annotated[str, Field(max_length=255)],
        ]
        | None
    ) = Field(default=None, max_length=16)


@dataclass(frozen=True)
class Connected:
    """One connection to a service: its workspace, its owner and status, the
    client it was made through (None for one recorded before clients were),
    and how many of its owner's agents are granted it."""

    tenant_id: str
    user_id: str
    status: str
    client_id: str | None
    grants: int
    # For GitHub: each account whose repositories its grants chose, with
    # those repositories' ids and how many grants chose one.
    accounts: tuple[tuple[str, frozenset[int], int], ...]


@dataclass(frozen=True)
class Reach:
    """Live connections a change touches: the people they belong to (a
    person connected in two workspaces is one person), the workspaces those
    are in, the agents' grants that rely on them, and for GitHub the
    accounts those grants' repositories belong to, which an app taking over
    must be installed on for them to move to it."""

    people: int
    workspaces: int
    agent_grants: int
    accounts: tuple[tuple[str, int, int], ...]

    @classmethod
    def of(cls, connections: list[Connected]) -> Reach:
        repositories: dict[str, set[int]] = {}
        grants: dict[str, int] = {}
        for connection in connections:
            for account, ids, count in connection.accounts:
                repositories.setdefault(account, set()).update(ids)
                grants[account] = grants.get(account, 0) + count
        return cls(
            people=len({connection.user_id for connection in connections}),
            workspaces=len({connection.tenant_id for connection in connections}),
            agent_grants=sum(connection.grants for connection in connections),
            accounts=tuple(
                (account, len(repositories[account]), grants[account])
                for account in sorted(repositories, key=str.lower)
            ),
        )

    def body(self) -> dict[str, Any]:
        return {
            "connected_members": self.people,
            "workspaces": self.workspaces,
            "agent_grants": self.agent_grants,
            # Counts only: which repositories stays in each workspace.
            "grant_accounts": [
                {"account": account, "repositories": count, "grants": grants}
                for account, count, grants in self.accounts
            ],
        }


@dataclass(frozen=True)
class Usage:
    """The connections a service has across every workspace, and how many
    organizations use an app of their own for it in place of the server's."""

    rows: list[Connected]
    organizations_with_own_app: int

    def through(self, client_id: str | None) -> Reach:
        """Live connections that go through `client_id`; one recorded before
        clients were is taken to."""
        return Reach.of(
            [
                row
                for row in self.rows
                if row.status == "active"
                and (row.client_id is None or row.client_id == client_id)
            ]
        )

    def not_through(self, proposed: str, current: str | None) -> Reach:
        """Live connections whose people must reconnect if `proposed`
        replaces `current`."""
        return Reach.of(
            [
                row
                for row in self.rows
                if row.status == "active" and (row.client_id or current) != proposed
            ]
        )

    def live(self) -> Reach:
        """Every live connection, whatever app it went through."""
        return Reach.of([row for row in self.rows if row.status == "active"])

    def stale(self, current: str | None) -> int:
        """Connections made through an app this server no longer uses."""
        if current is None:
            return 0
        return sum(
            1
            for row in self.rows
            if row.client_id is not None and row.client_id != current
        )


@dataclass(frozen=True)
class Usages:
    """Every service's connections across some workspaces."""

    rows: dict[str, list[Connected]]
    own_apps: dict[str, set[str]]

    def of(self, service: str) -> Usage:
        return Usage(self.rows.get(service, []), len(self.own_apps.get(service, set())))


async def usages_in(
    session_factory: async_sessionmaker[AsyncSession],
    tenant_ids: list[str],
    *,
    leave_out_organization_apps: bool,
) -> Usages:
    """Every app's connections in `tenant_ids`, by the entry that owns the
    app, so those of the entries that share it count too: read one workspace
    at a time, each bound before it is touched. With
    `leave_out_organization_apps`, a workspace's connections through an app
    its organization saved its own of are left out: they never went through
    the server's."""
    rows: dict[str, list[Connected]] = {}
    own_apps: dict[str, set[str]] = {}
    for tenant_id in tenant_ids:
        async with tenant_session(session_factory, tenant_id) as session:
            own: set[str] = set()
            if leave_out_organization_apps:
                for service, organization_id in await session.execute(
                    select(
                        OrganizationAppCredential.service,
                        OrganizationAppCredential.organization_id,
                    )
                    .join(
                        Tenant,
                        Tenant.organization_id
                        == OrganizationAppCredential.organization_id,
                    )
                    .where(Tenant.id == tenant_id)
                ):
                    own.add(service)
                    own_apps.setdefault(service, set()).add(organization_id)
            result = await session.execute(
                select(
                    ServiceConnection.service,
                    ServiceConnection.user_id,
                    ServiceConnection.status,
                    ServiceConnection.oauth_client_id,
                    func.count(ServiceGrant.id),
                )
                .outerjoin(
                    ServiceGrant,
                    and_(
                        ServiceGrant.tenant_id == ServiceConnection.tenant_id,
                        ServiceGrant.owner_id == ServiceConnection.user_id,
                        ServiceGrant.service == ServiceConnection.service,
                    ),
                )
                .where(ServiceConnection.tenant_id == tenant_id)
                .group_by(
                    ServiceConnection.tenant_id,
                    ServiceConnection.user_id,
                    ServiceConnection.service,
                )
            )
            accounts = _grant_accounts(
                (
                    await session.execute(
                        select(
                            ServiceGrant.service,
                            ServiceGrant.owner_id,
                            ServiceGrant.resources,
                            ServiceGrant.chosen_resources,
                        ).where(ServiceGrant.tenant_id == tenant_id)
                    )
                ).tuples()
            )
            for service, person, status, client, grants in result:
                app = _app_of(service)
                if app not in own:
                    rows.setdefault(app, []).append(
                        Connected(
                            tenant_id,
                            person,
                            status,
                            client,
                            grants,
                            accounts.get((service, person), ()),
                        )
                    )
    return Usages(rows, own_apps)


def _app_of(service: str) -> str:
    """The entry whose app `service`'s connections were made through, as
    the shipped catalog says, whether or not the server offers it now."""
    entry = CATALOG.get(service)
    return service if entry is None else app_owner(entry.definition)


def _grant_accounts(
    grants: Iterable[tuple[str, str, dict[str, Any], dict[str, Any]]],
) -> dict[tuple[str, str], tuple[tuple[str, frozenset[int], int], ...]]:
    """For each (service, owner), the accounts its grants' repositories
    belong to (the `owner` of each "owner/name"), with those repositories'
    ids and how many grants chose one there."""
    found: dict[tuple[str, str], dict[str, tuple[set[int], int]]] = {}
    for service, owner, resources, chosen in grants:
        repositories = chosen_repositories(dict(resources), dict(chosen))
        names = resources.get("repository_names")
        fallback = (
            names[0].split("/", 1)[0]
            if isinstance(names, list) and names and isinstance(names[0], str)
            else None
        )
        by_account: dict[str, set[int]] = {}
        for repo in repositories:
            name = repo.get("name")
            account = name.split("/", 1)[0] if isinstance(name, str) else fallback
            if account:
                by_account.setdefault(account, set()).add(repo["id"])
        accounts = found.setdefault((service, owner), {})
        for account, ids in by_account.items():
            seen, count = accounts.get(account, (set(), 0))
            accounts[account] = (seen | ids, count + 1)
    return {
        key: tuple(
            (account, frozenset(ids), count)
            for account, (ids, count) in sorted(accounts.items())
        )
        for key, accounts in found.items()
    }


def organization_apps_on(request: Request) -> bool:
    """Whether workspaces may go through their organization's own apps, so
    the server's apps serve only the rest."""
    return getattr(request.app.state, "organization_apps", None) is not None


async def _usages(
    session_factory: async_sessionmaker[AsyncSession], organization_apps: bool
) -> Usages:
    """Every connection made through the server's apps, in every workspace."""
    return await usages_in(
        session_factory,
        await all_tenant_ids(session_factory),
        leave_out_organization_apps=organization_apps,
    )


def app_spec(apps: ConnectorApps, service: str) -> AppSpec:
    spec = apps.specs.get(service)
    if spec is None:
        raise HTTPException(404, f"{service} has no app to set up here.")
    return spec


def _enabled_app_spec(
    apps: ConnectorApps, broker: ServiceBroker, service: str
) -> AppSpec:
    if not broker.is_enabled(service):
        raise HTTPException(404, f"No service named {service!r}.")
    return app_spec(apps, service)


def setup_blocked(spec: AppSpec, public_url: str | None) -> str | None:
    """Why the operator can't set this app up here, known before any vendor
    is asked. An unset GATEWAY_PUBLIC_URL is the page's own banner; GitHub
    sends people back only to https, or to plain http on this computer."""
    if github_needs_https(spec.kind, public_url):
        return GITHUB_NEEDS_HTTPS
    return None


def refuse_while_blocked(spec: AppSpec, public_url: str | None) -> None:
    blocked = setup_blocked(spec, public_url)
    if blocked is not None:
        raise HTTPException(409, blocked)


def server_app_redirects(
    apps: ConnectorApps, spec: AppSpec, effective: EffectiveCredentials
) -> list[str]:
    """Every address the vendor sends people back to Switch at, for the
    operator to register: Core's own callback, which needs the public URL,
    or Switch Console's listener on loopback, which does not."""
    if spec.kind == "github_app" and effective.github_app is not None:
        return [effective.github_app.connections.callback]
    return saved_app_redirects(apps, spec)


def saved_app_redirects(apps: ConnectorApps, spec: AppSpec) -> list[str]:
    """Where the vendor sends people back to an app saved here, the server's
    or an organization's: a saved GitHub App is called back at
    GATEWAY_PUBLIC_URL."""
    public_url = apps.public_url
    if spec.kind == "github_app":
        return (
            []
            if public_url is None or setup_blocked(spec, public_url) is not None
            else [public_url.rstrip("/") + GITHUB_CALLBACK_PATH]
        )
    oauth = apps.definition(spec.service).auth.oauth
    assert oauth is not None
    return redirect_uris(
        spec.service,
        oauth.redirect,
        public_url,
        oauth.loopback_ports,
    )


def needs_public_url(apps: ConnectorApps, spec: AppSpec) -> bool:
    """Whether people are sent back to the server rather than to Switch
    Console, which takes its public URL."""
    if spec.kind == "github_app":
        return True
    oauth = apps.definition(spec.service).auth.oauth
    assert oauth is not None
    # Sign-ins started on the web come back to the server wherever the entry
    # lists `core`, whichever way Console's come back.
    return "core" in oauth.redirect


def app_scopes(apps: ConnectorApps, spec: AppSpec) -> list[str]:
    """What a sign-in through the app asks for, for a vendor whose app lists
    its scopes: those of every entry that signs in through it."""
    if spec.kind == "github_app":
        return []
    return list(
        dict.fromkeys(
            scope
            for service in apps.users(spec.service)
            for scope in every_scope(apps.definition(service))
        )
    )


def app_serves(apps: ConnectorApps, spec: AppSpec) -> list[str]:
    """The other connectors, by name, that sign in through the app."""
    return [
        apps.definition(service).name
        for service in apps.users(spec.service)
        if service != spec.service
    ]


def secret_views(
    spec: AppSpec, secrets: dict[str, str] | None, stored: bool
) -> dict[str, dict[str, Any]]:
    """Whether each secret is set, and how the operator recognises it: never
    the secret, never more than its last four characters."""
    views: dict[str, dict[str, Any]] = {}
    for name in sorted(spec.secret_names):
        value = None if secrets is None else secrets.get(name)
        if name == "private_key":
            fingerprint = None
            if value is not None:
                try:
                    fingerprint = GitHubInstallationCredentials(
                        "unused", value.encode()
                    ).fingerprint
                except ValueError:
                    # A key that does not load: the entry's `load_error` says so.
                    pass
            views[name] = {
                "set": value is not None or stored,
                "fingerprint": fingerprint,
            }
        else:
            views[name] = {
                "set": value is not None or stored,
                "last4": None if value is None or len(value) < 8 else value[-4:],
            }
    return views


@dataclass(frozen=True)
class SavedApp:
    """A saved app's row, the server's or an organization's, as its entry
    shows it."""

    client_id: str
    settings: dict[str, Any]
    created_at: datetime
    updated_at: datetime
    updated_by_name: str | None


async def saved_app(
    session: AsyncSession,
    row: ServiceAppCredential | OrganizationAppCredential | None,
) -> SavedApp | None:
    if row is None:
        return None
    author = None if row.updated_by is None else await session.get(User, row.updated_by)
    return SavedApp(
        client_id=row.client_id,
        settings=dict(row.settings),
        created_at=row.created_at,
        updated_at=row.updated_at,
        updated_by_name=None if author is None else author.name,
    )


def pinned_fields(apps: ConnectorApps, spec: AppSpec) -> list[dict[str, Any]]:
    """The choices `spec`'s app pins, as its form asks for them."""
    oauth = apps.definition(spec.service).auth.oauth
    if spec.kind != "oauth_client" or oauth is None:
        return []
    return [
        {
            "name": field.name,
            "label": field.label,
            "help": field.help,
            "pattern": field.pattern,
        }
        for field in oauth.choices
        if field.pattern is not None
    ]


def entry_body(
    apps: ConnectorApps,
    spec: AppSpec,
    *,
    source: str,
    configuration_variables: list[str],
    deprecated: bool,
    current: str | None,
    saved: SavedApp | None,
    shown: AppValues | None,
    saved_ignored: bool,
    unreadable: bool,
    load_error: str | None,
    redirects: list[str],
    usage: Usage,
    lacks_write: tuple[str, ...],
) -> dict[str, Any]:
    """One service's app as a connector-apps page shows it, the server's or
    an organization's: one shape, read by one set of cards. `current` is the
    client in use, if any; `shown` the values whose secrets are described;
    `lacks_write` the write level's permissions a GitHub App in use is short
    of."""
    reach = usage.through(current) if current is not None else Reach(0, 0, 0, ())
    settings = (
        shown.settings
        if shown is not None
        else ({} if saved is None else saved.settings)
    )
    slug = settings.get("slug")
    return {
        "slug": spec.service,
        "name": spec.name,
        "kind": spec.kind,
        "source": source,
        "configuration_variables": configuration_variables,
        "deprecated": deprecated,
        "client_id": (
            current
            if current is not None
            else (None if saved is None else saved.client_id)
        ),
        "saved_client_id": None if saved is None else saved.client_id,
        "fields": {"slug": slug} if spec.kind == "github_app" else {},
        # What the app pins, for an entry that has the account it was made
        # in typed when it is saved: each field, and the values saved.
        "choice_fields": pinned_fields(apps, spec),
        "choices": dict(settings.get("choices", {})),
        "secrets": secret_views(
            spec, None if shown is None else shown.secrets, saved is not None
        ),
        "saved_ignored": saved_ignored,
        "unreadable": unreadable,
        "load_error": load_error,
        # The first of `redirect_uris`, for Consoles that read only one.
        "redirect_uri": next(iter(redirects), None),
        "redirect_uris": redirects,
        "needs_public_url": needs_public_url(apps, spec),
        "scopes": app_scopes(apps, spec),
        "serves": app_serves(apps, spec),
        "setup_blocked": setup_blocked(spec, apps.public_url),
        # A GitHub App short of the write level's permissions: agents can
        # read only through it, and a write grant is refused.
        "read_only": bool(lacks_write),
        # Those it lacks, as the App's settings page names them.
        "lacks_write": [permission_name(name) for name in lacks_write],
        "install_url": (
            f"https://github.com/apps/{slug}/installations/new"
            if spec.kind == "github_app" and slug
            else None
        ),
        "created_at": None if saved is None else saved.created_at.isoformat(),
        "updated_by_name": None if saved is None else saved.updated_by_name,
        "updated_at": None if saved is None else saved.updated_at.isoformat(),
        **reach.body(),
        "stale_connections": usage.stale(current),
        # Organizations whose workspaces go through an app of their own, so
        # the server's doesn't apply there. Always 0 on an organization's page.
        "organizations_with_own_app": usage.organizations_with_own_app,
    }


@dataclass(frozen=True)
class _ServerApp:
    """What the server's entry for a service reads through the request's
    session, before its connection is let go for the usage scan."""

    effective: EffectiveCredentials
    saved: SavedApp | None
    shown: AppValues | None


async def _read(
    session: AsyncSession, apps: ConnectorApps, spec: AppSpec
) -> _ServerApp:
    effective = apps.effective(spec.service)
    row = await apps.store.get(session, spec.service)
    saved_values: AppValues | None = None
    if row is not None:
        try:
            saved_values = AppValues(
                row.client_id, dict(row.settings), apps.store.secrets(row)
            )
        except (UndecryptableError, ValueError):
            saved_values = None
    return _ServerApp(
        effective=effective,
        saved=await saved_app(session, row),
        shown=effective.values or saved_values,
    )


def _entry(
    apps: ConnectorApps, spec: AppSpec, read: _ServerApp, usage: Usage
) -> dict[str, Any]:
    effective = read.effective
    return entry_body(
        apps,
        spec,
        source=effective.source,
        configuration_variables=list(
            effective.configuration_variables
            if effective.source == "configuration"
            else spec.variables
        ),
        deprecated=effective.deprecated,
        current=None if effective.values is None else effective.values.client_id,
        saved=read.saved,
        shown=read.shown,
        saved_ignored=effective.saved_ignored,
        unreadable=effective.unreadable,
        load_error=effective.load_error,
        redirects=server_app_redirects(apps, spec, effective),
        usage=usage,
        lacks_write=(
            () if effective.github_app is None else effective.github_app.lacks_write
        ),
    )


async def _one_entry(
    session: AsyncSession,
    session_factory: async_sessionmaker[AsyncSession],
    apps: ConnectorApps,
    spec: AppSpec,
    organization_apps: bool,
) -> dict[str, Any]:
    """`spec`'s entry, the request's connection let go before the usage
    scan opens one per workspace."""
    read = await _read(session, apps, spec)
    await session.commit()
    usages = await _usages(session_factory, organization_apps)
    return _entry(apps, spec, read, usages.of(spec.service))


def refuse_while_configured(effective: EffectiveCredentials) -> None:
    if effective.source == "configuration":
        variables = " and ".join(effective.configuration_variables)
        verb = "are" if len(effective.configuration_variables) > 1 else "is"
        raise HTTPException(
            409,
            f"{variables} {verb} set, so Switch uses that. Copy it into Switch, "
            "then unset it and restart.",
        )


def checks_body(result: CheckResult) -> list[dict[str, Any]]:
    return [
        {
            "name": check.name,
            "ok": check.ok,
            "message": check.message,
            "field": check.field,
            "note": check.note,
        }
        for check in result.checks
    ]


async def check_values(
    apps: ConnectorApps, spec: AppSpec, values: AppValues, redirects: list[str]
) -> CheckResult:
    """Ask the vendor whether `values` work as an app sending people back to
    `redirects`; nothing is stored."""
    if not redirects:
        raise HTTPException(
            409,
            "Set GATEWAY_PUBLIC_URL first: the vendor needs to know where to send "
            "people back to Switch.",
        )
    try:
        return await check_app(
            apps.http,
            spec,
            apps.definition(spec.service),
            values,
            redirects[0],
        )
    except VendorUnreachableError as error:
        raise HTTPException(503, str(error)) from None


def fields_changed(
    previous: AppValues | None,
    client_id: str,
    settings: dict[str, Any],
    given: dict[str, str],
) -> list[str]:
    if previous is None:
        return sorted({"client_id", *settings, *given})
    changed = {
        name for name, value in given.items() if previous.secrets.get(name) != value
    }
    if previous.client_id != client_id:
        changed.add("client_id")
    changed.update(
        name for name, value in settings.items() if previous.settings.get(name) != value
    )
    return sorted(changed)


@dataclass(frozen=True)
class StoredApp:
    """The app saved for a service before a save, the server's or an
    organization's. `secrets` raises `UndecryptableError` when no key opens
    them."""

    client_id: str
    settings: dict[str, Any]
    secrets: Callable[[], dict[str, str]]


@dataclass(frozen=True)
class CheckedSave:
    """A save the vendor accepted: what to store, and what it changed."""

    result: CheckResult
    previous: AppValues | None
    given: dict[str, str]
    previous_client_id: str | None

    def details(self, service: str, client_id: str) -> dict[str, Any]:
        """The save as its audit event records it: never a secret."""
        details: dict[str, Any] = {
            "service": service,
            "fields_changed": fields_changed(
                self.previous, client_id, self.result.settings, self.given
            ),
            "client_id": client_id,
        }
        if self.previous_client_id not in (None, client_id):
            details["previous_client_id"] = self.previous_client_id
        return details


def pins_changed(stored: StoredApp | None, body: SaveApp) -> bool:
    """Whether `body` pins other choices than the saved app does, which ends
    every connection made for the saved ones."""
    if stored is None or body.choices is None:
        return False
    saved = stored.settings.get("choices")
    return isinstance(saved, dict) and bool(saved) and saved != body.choices


async def checked_save(
    apps: ConnectorApps,
    spec: AppSpec,
    body: SaveApp,
    stored: StoredApp | None,
    redirects: list[str],
) -> CheckedSave | JSONResponse:
    """Everything a save asks before anything is stored, the server's or an
    organization's: the secrets it names, that a different app is meant, and
    what the vendor says. A refusal from the vendor comes back as the
    response to send."""
    given = {
        name: value
        for name, value in (
            ("client_secret", body.client_secret),
            ("private_key", body.private_key),
        )
        if value is not None
    }
    unknown = set(given) - spec.secret_names
    if unknown:
        raise HTTPException(422, f"{spec.name} has no {', '.join(sorted(unknown))}.")
    if stored is not None and stored.client_id != body.client_id and not body.replace:
        raise HTTPException(
            409,
            "This is a different app: everyone connected through the current one "
            "would have to reconnect. Use a different app to switch on purpose.",
        )
    if pins_changed(stored, body) and not body.replace:
        raise HTTPException(
            409,
            "Everyone connected through this app connected for the account and "
            "server it pins now, and would have to reconnect. Confirm the change "
            "to save it.",
        )
    previous: AppValues | None = None
    if stored is not None:
        try:
            previous = AppValues(
                stored.client_id, dict(stored.settings), stored.secrets()
            )
        except UndecryptableError:
            if not spec.secret_names <= set(given):
                raise HTTPException(
                    422,
                    "Switch can't read the saved secret any more. Enter every "
                    "secret again.",
                ) from None
    # Another app's secrets are no use to this one: switching names them all.
    kept = (
        {}
        if previous is None or previous.client_id != body.client_id
        else previous.secrets
    )
    candidate_secrets = {**kept, **given}
    missing = spec.secret_names - set(candidate_secrets)
    if missing:
        names = " and ".join(name.replace("_", " ") for name in sorted(missing))
        raise HTTPException(422, f"Enter the {names}.")
    settings = {} if previous is None else dict(previous.settings)
    if body.choices is not None:
        settings["choices"] = body.choices
    result = await check_values(
        apps,
        spec,
        AppValues(body.client_id, settings, candidate_secrets),
        redirects,
    )
    if not result.ok:
        failure = result.first_failure()
        assert failure is not None
        return JSONResponse(
            status_code=422,
            content={
                "detail": failure.message,
                "field": failure.field,
                "checks": checks_body(result),
            },
        )
    return CheckedSave(
        result=result,
        previous=previous,
        given=given,
        previous_client_id=None if stored is None else stored.client_id,
    )


@router.get("")
async def list_connector_apps(
    session: Annotated[AsyncSession, Depends(get_session)],
    session_factory: Annotated[Any, Depends(get_session_factory)],
    apps: Annotated[ConnectorApps, Depends(get_connector_apps)],
    broker: Annotated[ServiceBroker, Depends(get_service_broker)],
    organization_apps: Annotated[bool, Depends(organization_apps_on)],
    _manager: Annotated[DeploymentManager, Depends(require_deployment_manager)],
) -> dict[str, Any]:
    reads = [
        (spec, await _read(session, apps, spec))
        for spec in apps.specs.values()
        if broker.is_enabled(spec.service)
    ]
    # The request's connection goes back before the scan opens one per workspace.
    await session.commit()
    usages = await _usages(session_factory, organization_apps)
    return {
        "public_url": apps.public_url,
        "apps": [
            _entry(apps, spec, read, usages.of(spec.service)) for spec, read in reads
        ],
    }


@router.put("/{service}", response_model=None)
async def save_connector_app(
    service: str,
    body: SaveApp,
    request: Request,
    session: Annotated[AsyncSession, Depends(get_session)],
    session_factory: Annotated[Any, Depends(get_session_factory)],
    apps: Annotated[ConnectorApps, Depends(get_connector_apps)],
    broker: Annotated[ServiceBroker, Depends(get_service_broker)],
    organization_apps: Annotated[bool, Depends(organization_apps_on)],
    manager: Annotated[DeploymentManager, Depends(require_deployment_manager)],
) -> dict[str, Any] | JSONResponse:
    spec = _enabled_app_spec(apps, broker, service)
    refuse_while_configured(apps.effective(service))
    refuse_while_blocked(spec, apps.public_url)
    return await _save(
        spec,
        body,
        request,
        session,
        session_factory,
        apps,
        broker,
        organization_apps,
        manager,
        {},
    )


async def _save(
    spec: AppSpec,
    body: SaveApp,
    request: Request,
    session: AsyncSession,
    session_factory: Any,
    apps: ConnectorApps,
    broker: ServiceBroker,
    organization_apps: bool,
    manager: DeploymentManager,
    audit: dict[str, str],
) -> dict[str, Any] | JSONResponse:
    service = spec.service
    row = await apps.store.get(session, service)
    checked = await checked_save(
        apps,
        spec,
        body,
        None
        if row is None
        else StoredApp(row.client_id, row.settings, lambda: apps.store.secrets(row)),
        server_app_redirects(apps, spec, apps.effective(service)),
    )
    if isinstance(checked, JSONResponse):
        return checked
    try:
        await apps.store.save(
            session,
            service=service,
            client_id=body.client_id,
            settings=checked.result.settings,
            secrets=checked.given,
            secret_names=spec.secret_names,
            updated_by=manager.user.id,
        )
    except MissingSecretsError as error:
        raise HTTPException(422, str(error)) from None
    details = {
        **checked.details(service, body.client_id),
        **manager.audit_details(),
        **audit,
    }
    await record_server_audit_event(
        session,
        actor_user_id=manager.user.id,
        action=ServerAuditAction.CONNECTOR_APP_SAVED,
        target_type="service",
        target_id=service,
        details=details,
    )
    await session.commit()
    await apps.apply(service, broker=broker, state=request.app.state)
    apps.announce(service)
    logger.warning(
        "Saved %s's app: user=%s fields=%s",
        spec.name,
        manager.user.id,
        details["fields_changed"],
    )
    # What the vendor said, notes included, for the page to show as a check's.
    return {
        **await _one_entry(session, session_factory, apps, spec, organization_apps),
        "checks": checks_body(checked.result),
    }


class StartManifest(BaseModel):
    """Where GitHub sends the person once the App is made (the page, or
    Switch Console's listener on this computer), the organization to make it
    on, or None for their own account, and whether only that account may
    install it."""

    model_config = ConfigDict(extra="forbid")
    redirect_url: str = Field(min_length=1, max_length=2048, pattern=r"^https?://\S+$")
    organization: str | None = Field(
        default=None, min_length=1, max_length=39, pattern=r"^[A-Za-z0-9-]+$"
    )
    only_owner: bool
    # What tells an organization App's name apart from any made before. The
    # page picks it, so the name it shows is the one GitHub is sent; a caller
    # that names none (Switch Console, which makes only the server's App)
    # gets a random one.
    name_tag: str | None = Field(default=None, pattern=r"^[0-9a-f]{6}$")


class ConvertManifest(BaseModel):
    """The code GitHub sent back with the person, and whether it may take the
    place of an app saved before (see `SaveApp.replace`)."""

    model_config = ConfigDict(extra="forbid")
    code: str = Field(min_length=1, max_length=256, pattern=r"^[A-Za-z0-9_-]+$")
    replace: bool


def github_spec(apps: ConnectorApps, service: str) -> AppSpec:
    spec = app_spec(apps, service)
    if spec.kind != "github_app":
        raise HTTPException(404, f"{spec.name} can't be created from a manifest.")
    return spec


def manifest_body(
    apps: ConnectorApps,
    redirects: list[str],
    body: StartManifest,
    organization: ManifestOrganization | None,
) -> dict[str, Any]:
    """The form to post to GitHub: where, and the manifest to post."""
    if apps.public_url is None or not redirects:
        raise HTTPException(
            409,
            "Set GATEWAY_PUBLIC_URL first: GitHub needs to know where to send "
            "people back to Switch.",
        )
    if not redirect_allowed(apps.public_url, body.redirect_url):
        raise HTTPException(
            422,
            "GitHub can only send people back to this Switch server or to "
            "Switch Console on their own computer.",
        )
    return {
        "action": manifest_form_action(body.organization),
        "manifest": github_app_manifest(
            apps.public_url,
            redirects[0],
            body.redirect_url,
            body.only_owner,
            organization,
            body.name_tag or secrets.token_hex(3),
        ),
    }


async def created_app(apps: ConnectorApps, code: str) -> CreatedApp:
    """The App GitHub made for `code`, or the refusal to send back."""
    try:
        return await convert_manifest_code(apps.http, code)
    except ManifestCodeRefusedError as error:
        raise HTTPException(422, str(error)) from None
    except VendorUnreachableError as error:
        raise HTTPException(503, str(error)) from None


def created_body(app: CreatedApp) -> dict[str, str]:
    return {"name": app.name, "owner": app.owner, "html_url": app.html_url}


def refuse_replacing(saved: bool, replace: bool) -> None:
    """Checked before GitHub's one-time code is traded: once it is, a refused
    save loses the new App's secret and key for good."""
    if saved and not replace:
        raise HTTPException(
            409,
            "A GitHub App is already saved here. Reload to see it, or remove it "
            "before creating another.",
        )


def manifest_audit(app: CreatedApp) -> dict[str, str]:
    return {"via": "manifest", "app_owner": app.owner, "html_url": app.html_url}


async def save_created(
    app: CreatedApp, save: Awaitable[dict[str, Any] | JSONResponse]
) -> dict[str, Any] | JSONResponse:
    """Save an App GitHub has already made. A refusal now leaves it on GitHub
    with keys nobody holds, so it says where to delete it."""
    unsaved = (
        f"GitHub made {app.name}, but Switch didn't save it: delete it on GitHub "
        f"({app.html_url}) and create it again."
    )
    try:
        saved = await save
    except HTTPException as error:
        raise HTTPException(error.status_code, f"{error.detail} {unsaved}") from None
    if isinstance(saved, JSONResponse):
        content = json.loads(bytes(saved.body))
        content["detail"] = f"{content['detail']} {unsaved}"
        return JSONResponse(
            status_code=saved.status_code,
            content={**content, "created": created_body(app)},
        )
    return {**saved, "created": created_body(app)}


@router.post("/{service}/manifest")
async def start_connector_app_manifest(
    service: str,
    body: StartManifest,
    session: Annotated[AsyncSession, Depends(get_session)],
    apps: Annotated[ConnectorApps, Depends(get_connector_apps)],
    broker: Annotated[ServiceBroker, Depends(get_service_broker)],
    _manager: Annotated[DeploymentManager, Depends(require_deployment_manager)],
) -> dict[str, Any]:
    if not broker.is_enabled(service):
        raise HTTPException(404, f"No service named {service!r}.")
    spec = github_spec(apps, service)
    effective = apps.effective(service)
    refuse_while_configured(effective)
    refuse_while_blocked(spec, apps.public_url)
    refuse_replacing(await apps.store.get(session, service) is not None, False)
    return manifest_body(apps, server_app_redirects(apps, spec, effective), body, None)


@router.post("/{service}/manifest/conversion", response_model=None)
async def convert_connector_app_manifest(
    service: str,
    body: ConvertManifest,
    request: Request,
    session: Annotated[AsyncSession, Depends(get_session)],
    session_factory: Annotated[Any, Depends(get_session_factory)],
    apps: Annotated[ConnectorApps, Depends(get_connector_apps)],
    broker: Annotated[ServiceBroker, Depends(get_service_broker)],
    organization_apps: Annotated[bool, Depends(organization_apps_on)],
    manager: Annotated[DeploymentManager, Depends(require_deployment_manager)],
) -> dict[str, Any] | JSONResponse:
    if not broker.is_enabled(service):
        raise HTTPException(404, f"No service named {service!r}.")
    spec = github_spec(apps, service)
    refuse_while_configured(apps.effective(service))
    refuse_while_blocked(spec, apps.public_url)
    refuse_replacing(await apps.store.get(session, service) is not None, body.replace)
    app = await created_app(apps, body.code)
    return await save_created(
        app,
        _save(
            spec,
            SaveApp(
                client_id=app.client_id,
                client_secret=app.client_secret,
                private_key=app.pem,
                replace=body.replace,
            ),
            request,
            session,
            session_factory,
            apps,
            broker,
            organization_apps,
            manager,
            manifest_audit(app),
        ),
    )


@router.post("/{service}/import")
async def import_connector_app(
    service: str,
    session: Annotated[AsyncSession, Depends(get_session)],
    session_factory: Annotated[Any, Depends(get_session_factory)],
    apps: Annotated[ConnectorApps, Depends(get_connector_apps)],
    broker: Annotated[ServiceBroker, Depends(get_service_broker)],
    organization_apps: Annotated[bool, Depends(organization_apps_on)],
    manager: Annotated[DeploymentManager, Depends(require_deployment_manager)],
) -> dict[str, Any]:
    """Copy the app configuration names into a saved one, so the
    configuration can be removed with nothing retyped."""
    spec = _enabled_app_spec(apps, broker, service)
    effective = apps.effective(service)
    if effective.source != "configuration" or effective.values is None:
        raise HTTPException(409, f"{spec.name} is not set from configuration.")
    refuse_while_blocked(spec, apps.public_url)
    if effective.deprecated:
        raise HTTPException(
            409,
            "HOSTED_GITHUB_CONFIG_PATH names no private key, so it can't be "
            "copied. Set up the GitHub App here instead, after unsetting it.",
        )
    app = effective.github_app
    if app is not None:
        expected = (
            None
            if apps.public_url is None
            else apps.public_url.rstrip("/") + GITHUB_CALLBACK_PATH
        )
        if app.connections.callback != expected:
            raise HTTPException(
                409,
                f"The configured GitHub App is called back at "
                f"{app.connections.callback}, but a GitHub App saved here is called "
                f"back at GATEWAY_PUBLIC_URL ({apps.public_url or 'unset'}). Make "
                "them the same first.",
            )
    await apps.store.save(
        session,
        service=service,
        client_id=effective.values.client_id,
        settings=effective.values.settings,
        secrets=effective.values.secrets,
        secret_names=spec.secret_names,
        updated_by=manager.user.id,
    )
    await record_server_audit_event(
        session,
        actor_user_id=manager.user.id,
        action=ServerAuditAction.CONNECTOR_APP_IMPORTED,
        target_type="service",
        target_id=service,
        details={
            "service": service,
            "client_id": effective.values.client_id,
            "source_variables": list(effective.configuration_variables),
            **manager.audit_details(),
        },
    )
    await session.commit()
    await apps.reload(service)
    apps.announce(service)
    return await _one_entry(session, session_factory, apps, spec, organization_apps)


@router.post("/{service}/check")
async def check_connector_app(
    service: str,
    request: Request,
    session: Annotated[AsyncSession, Depends(get_session)],
    apps: Annotated[ConnectorApps, Depends(get_connector_apps)],
    broker: Annotated[ServiceBroker, Depends(get_service_broker)],
    manager: Annotated[DeploymentManager, Depends(require_deployment_manager)],
) -> dict[str, Any]:
    """Ask the vendor about the app in use. What it says of a saved app that
    passes the check is stored again where it changed, audited as a save, and
    in use at once. Nothing of an app from configuration is stored."""
    spec = _enabled_app_spec(apps, broker, service)
    effective = apps.effective(service)
    # A configured GitHub App is called back at its own origin, not this URL.
    if effective.source != "configuration":
        refuse_while_blocked(spec, apps.public_url)
    if effective.values is None:
        raise HTTPException(409, f"{spec.name} has no app to check.")
    if effective.deprecated:
        raise HTTPException(
            409, "HOSTED_GITHUB_CONFIG_PATH names no private key to check."
        )
    values = effective.values
    result = await check_values(
        apps, spec, values, server_app_redirects(apps, spec, effective)
    )
    if (
        effective.source == "saved"
        and result.ok
        and result.settings
        and result.settings != values.settings
    ):
        recorded = await apps.store.record_settings(
            session,
            service=service,
            client_id=values.client_id,
            settings=result.settings,
            updated_by=manager.user.id,
        )
        changed = fields_changed(values, values.client_id, result.settings, {})
        if recorded is not None:
            await record_server_audit_event(
                session,
                actor_user_id=manager.user.id,
                action=ServerAuditAction.CONNECTOR_APP_SAVED,
                target_type="service",
                target_id=service,
                details={
                    "service": service,
                    "fields_changed": changed,
                    "client_id": values.client_id,
                    **manager.audit_details(),
                },
            )
        await session.commit()
        if recorded is not None:
            await apps.apply(service, broker=broker, state=request.app.state)
            apps.announce(service)
            logger.warning(
                "Checking %s's app stored what the vendor now says of it: user=%s "
                "fields=%s",
                spec.name,
                manager.user.id,
                changed,
            )
    return {"ok": result.ok, "checks": checks_body(result)}


@router.get("/{service}/impact")
async def connector_app_impact(
    service: str,
    client_id: Annotated[str, Query(min_length=1, max_length=512)],
    session_factory: Annotated[Any, Depends(get_session_factory)],
    apps: Annotated[ConnectorApps, Depends(get_connector_apps)],
    broker: Annotated[ServiceBroker, Depends(get_service_broker)],
    organization_apps: Annotated[bool, Depends(organization_apps_on)],
    _manager: Annotated[DeploymentManager, Depends(require_deployment_manager)],
    new_pins: Annotated[bool, Query()] = False,
) -> dict[str, Any]:
    """Who would have to reconnect if `client_id` replaced the app in use,
    or, with `new_pins`, pinned other choices (another account): everyone."""
    _enabled_app_spec(apps, broker, service)
    values = apps.effective(service).values
    usage = (await _usages(session_factory, organization_apps)).of(service)
    if new_pins:
        return usage.live().body()
    return usage.not_through(
        client_id, None if values is None else values.client_id
    ).body()


@router.delete("/{service}")
async def remove_connector_app(
    service: str,
    request: Request,
    session: Annotated[AsyncSession, Depends(get_session)],
    session_factory: Annotated[Any, Depends(get_session_factory)],
    apps: Annotated[ConnectorApps, Depends(get_connector_apps)],
    broker: Annotated[ServiceBroker, Depends(get_service_broker)],
    organization_apps: Annotated[bool, Depends(organization_apps_on)],
    manager: Annotated[DeploymentManager, Depends(require_deployment_manager)],
) -> dict[str, Any]:
    """Remove the saved app. The connections made through it are kept, and
    unusable until an app is set up again; they can still be disconnected."""
    spec = _enabled_app_spec(apps, broker, service)
    refuse_while_configured(apps.effective(service))
    removed: ServiceAppCredential | None = await apps.store.remove(session, service)
    if removed is None:
        raise HTTPException(404, f"{spec.name} has no saved app.")
    await record_server_audit_event(
        session,
        actor_user_id=manager.user.id,
        action=ServerAuditAction.CONNECTOR_APP_REMOVED,
        target_type="service",
        target_id=service,
        details={
            "service": service,
            "client_id": removed.client_id,
            **manager.audit_details(),
        },
    )
    await session.commit()
    await apps.apply(service, broker=broker, state=request.app.state)
    apps.announce(service)
    logger.warning("Removed %s's app: user=%s", spec.name, manager.user.id)
    return (
        (await _usages(session_factory, organization_apps))
        .of(service)
        .through(removed.client_id)
        .body()
    )
