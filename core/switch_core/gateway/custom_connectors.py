"""Custom connectors: a remote MCP server someone adds to a workspace.

Anyone in a workspace adds a personal one, which only they see; only its
admins add one for the whole workspace, which every member connects to with
their own credentials. The person who added one, or an admin, edits its
profile or removes it; only an admin changes who sees it. Its address and how
it signs in are fixed: to change them, remove it and add it again.

Once added it is listed, connected and granted through the same routes as a
catalog entry (`gateway/service_connections.py`, `gateway/service_flows.py`),
by its slug. Every request Core makes to the server's address here goes
through the server's outbound policy (`connections/custom.py`).
"""

from __future__ import annotations

import logging
import secrets
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Response
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import delete
from sqlalchemy.ext.asyncio import AsyncSession

from switch_core.connections.adapters import (
    ReauthorizationRequiredError,
    ServiceAdapterError,
    ServiceUnavailableError,
)
from switch_core.connections.broker import (
    KEY_CONSENT,
    ServiceBroker,
    ServiceError,
    get_service_broker,
)
from switch_core.connections.custom import (
    KEY_FIELD,
    SLUG_PREFIX,
    SLUG_RE,
    Audience,
    CustomAuth,
    CustomConnectorError,
    CustomConnectors,
    CustomEntry,
    checked_address,
    fetch_icon,
    icon_data_url,
    icon_from_data_url,
    keyless_secret,
    suggested_name,
)
from switch_core.connections.flows import ServiceFlows, get_service_flows
from switch_core.connections.loader import (
    HEADER_NAME_PATTERN,
    HTTPS_URL_PATTERN,
    Category,
)
from switch_core.db.models import (
    CustomConnector,
    ServiceOAuthClient,
    User,
    require_tenant_id,
)
from switch_core.db.stores.custom_connector_store import CustomConnectorStore
from switch_core.db.stores.service_connection_store import ServiceConnectionStore
from switch_core.gateway.auth import get_current_user, get_tenant_is_admin
from switch_core.gateway.dependencies import get_session
from switch_core.gateway.service_connections import custom_items, service_refusal

logger = logging.getLogger(__name__)

router = APIRouter()
STORE = CustomConnectorStore()
CONNECTIONS = ServiceConnectionStore()

Url = Annotated[str, Field(min_length=1, max_length=2048)]
Name = Annotated[
    str, Field(min_length=1, max_length=64, pattern=r"^[^\x00-\x1f\x7f]+$")
]
Description = Annotated[str, Field(max_length=200, pattern=r"^[^\x00-\x1f\x7f]*$")]
HeaderName = Annotated[str, Field(pattern=HEADER_NAME_PATTERN)]
# Printable, spaces allowed ("Bearer "), and no braces: a session host reads
# those as a template.
HeaderPrefix = Annotated[str, Field(max_length=64, pattern=r"^[\x20-\x7a\x7c\x7e]*$")]
ApiKey = Annotated[str, Field(min_length=1, max_length=1024, pattern=r"^[\x21-\x7e]+$")]
Link = Annotated[str, Field(max_length=2048, pattern=HTTPS_URL_PATTERN)]
IconDataUrl = Annotated[str, Field(max_length=100_000)]


class Links(BaseModel):
    model_config = ConfigDict(extra="forbid")
    documentation: Link | None = None
    support: Link | None = None
    privacy: Link | None = None


class AddressBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    url: Url


class TestBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    url: Url
    auth_type: CustomAuth
    header_name: HeaderName | None = None
    header_prefix: HeaderPrefix | None = None
    api_key: ApiKey | None = None


class CreateBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    url: Url
    name: Name
    description: Description
    category: Category | None
    auth_type: CustomAuth
    header_name: HeaderName | None = None
    header_prefix: HeaderPrefix | None = None
    audience: Audience
    links: Links | None
    icon_data_url: IconDataUrl | None
    api_key: ApiKey | None = None


class PatchBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: Name | None = None
    description: Description | None = None
    category: Category | None = None
    links: Links | None = None
    icon_data_url: IconDataUrl | None = None
    audience: Audience | None = None


def _custom(broker: ServiceBroker) -> CustomConnectors:
    custom = broker.custom_connectors
    if custom is None:
        raise RuntimeError("No custom connectors are installed on this broker.")
    return custom


def _unprocessable(error: CustomConnectorError) -> HTTPException:
    return HTTPException(status_code=422, detail=str(error))


def _key_header(
    auth_type: CustomAuth, header_name: str | None, header_prefix: str | None
) -> tuple[str | None, str | None]:
    """Where a key goes: for `api_key` a header name is needed, and for any
    other sign-in neither is taken."""
    prefix = header_prefix or None
    if auth_type == "api_key":
        if header_name is None:
            raise HTTPException(
                status_code=422,
                detail="Name the header the key goes in, such as Authorization.",
            )
        return header_name, prefix
    if header_name is not None or prefix is not None:
        raise HTTPException(
            status_code=422, detail="Only a connector that takes a key names a header."
        )
    return None, None


def _tools_refusal(name: str, error: ServiceAdapterError) -> HTTPException:
    if isinstance(error, ReauthorizationRequiredError):
        return HTTPException(
            status_code=422,
            detail=f"{error} Check the key and where it goes, and try again.",
        )
    if isinstance(error, ServiceUnavailableError):
        return HTTPException(status_code=422, detail=str(error))
    return HTTPException(
        status_code=422,
        detail=f"{error} Check that the address is the connector's URL.",
    )


def _found(custom: CustomConnectors, slug: str, user: User) -> CustomEntry:
    entry = None if SLUG_RE.fullmatch(slug) is None else custom.get(slug)
    if entry is None or not entry.visible_to(user.id):
        raise HTTPException(status_code=404, detail="Custom connector not found.")
    return entry


def _may_edit(entry: CustomEntry, user: User, is_admin: bool) -> None:
    if not (is_admin or entry.owner_id == user.id):
        raise HTTPException(
            status_code=403,
            detail="Only the person who added this connector, or a workspace "
            "admin, can change or remove it.",
        )


async def _item(
    session: AsyncSession,
    broker: ServiceBroker,
    flows: ServiceFlows,
    entry: CustomEntry,
    user: User,
    is_admin: bool,
) -> dict[str, Any]:
    connection = await CONNECTIONS.get_connection(session, user.id, entry.slug)
    (item,) = await custom_items(
        session,
        broker,
        flows,
        [entry],
        user=user,
        is_admin=is_admin,
        connections={} if connection is None else {entry.slug: connection},
    )
    return item


async def _connect(
    session: AsyncSession,
    broker: ServiceBroker,
    entry: CustomEntry,
    user: User,
    api_key: str | None,
) -> str | None:
    """Connect `user` to the connector: with `api_key`, or with nothing for
    one that takes no credential. The warning `connect` returns."""
    if entry.auth_type == "none":
        secret, label = keyless_secret(), entry.name
    else:
        assert api_key is not None
        await session.commit()
        checked = await broker.check_key(entry.slug, {KEY_FIELD: api_key})
        secret, label = checked.secret, checked.label
    return await broker.connect(
        session,
        user_id=user.id,
        service=entry.slug,
        consent=KEY_CONSENT,
        granted_scopes=[],
        account_id=user.id,
        external_identity=label,
        secret=secret,
        oauth_client_id=None,
        method="keys",
        choices={},
    )


async def _end_connections(
    session: AsyncSession,
    broker: ServiceBroker,
    entry: CustomEntry,
    removed: dict[str, Any],
    user: User,
) -> list[str]:
    """After a removal has committed: revoke what can be at the server. What
    could not be, in words for `user`: their own connection's warning as it
    is, and one line for everyone else's, which only each of them can end."""
    warnings: list[str] = []
    others = 0
    for user_id, signed_in in removed.items():
        warning = await broker.finish_disconnect(
            session, user_id, [(entry.slug, signed_in)]
        )
        if warning is None:
            continue
        logger.warning(
            "Custom connector %s: a removed connection left something to "
            "revoke by hand: %s",
            entry.slug,
            warning,
        )
        if user_id == user.id:
            warnings.append(warning)
        else:
            others += 1
    if others:
        whose = "1 other person" if others == 1 else f"{others} other people"
        warnings.append(
            f"Switch has forgotten the credentials {whose} connected to "
            f"{entry.name} with, but could not revoke them at {entry.url}. "
            "Ask them to remove Switch's access there if it should stop working."
        )
    return warnings


@router.post("/custom-connectors/inspect")
async def inspect(
    body: AddressBody,
    user: Annotated[User, Depends(get_current_user)],
    broker: Annotated[ServiceBroker, Depends(get_service_broker)],
) -> dict[str, Any]:
    """What Switch can tell about the server at `url` before it is added:
    a name, how it signs in (null where it cannot tell, often a key), how it
    describes itself (null where it does not) and its icon."""
    custom = _custom(broker)
    try:
        url = checked_address(body.url)
        auth_type, description = await custom.detect(url)
    except CustomConnectorError as error:
        raise _unprocessable(error) from None
    icon = await fetch_icon(custom.http, url)
    return {
        "url": url,
        "suggested_name": suggested_name(url),
        "auth_type": auth_type,
        "suggested_description": description,
        "icon_data_url": None if icon is None else icon_data_url(*icon),
    }


@router.post("/custom-connectors/icon")
async def icon(
    body: AddressBody,
    user: Annotated[User, Depends(get_current_user)],
    broker: Annotated[ServiceBroker, Depends(get_service_broker)],
) -> dict[str, Any]:
    """The icon of the server at `url`, fetched by Core, or null."""
    custom = _custom(broker)
    try:
        url = checked_address(body.url)
    except CustomConnectorError as error:
        raise _unprocessable(error) from None
    found = await fetch_icon(custom.http, url)
    return {"icon_data_url": None if found is None else icon_data_url(*found)}


@router.post("/custom-connectors/test")
async def test(
    body: TestBody,
    user: Annotated[User, Depends(get_current_user)],
    broker: Annotated[ServiceBroker, Depends(get_service_broker)],
) -> dict[str, Any]:
    """Try the server as it would be added: list its tools with the key
    (used for this call only, never stored) or with nothing, or, for a
    sign-in, find where Switch would register and sign in."""
    custom = _custom(broker)
    header_name, header_prefix = _key_header(
        body.auth_type, body.header_name, body.header_prefix
    )
    try:
        url = checked_address(body.url)
    except CustomConnectorError as error:
        raise _unprocessable(error) from None
    name = suggested_name(url)
    if body.auth_type == "oauth":
        try:
            endpoints = await custom.sign_in_endpoints(name, url)
        except ServiceAdapterError as error:
            raise HTTPException(status_code=422, detail=str(error)) from None
        if endpoints.registration is None:
            raise HTTPException(
                status_code=422,
                detail=f"{name}'s sign-in does not let Switch register itself "
                "(dynamic client registration), so it cannot be added with sign-in.",
            )
        return {"tools": None, "sign_in_ready": True}
    if body.auth_type == "api_key":
        if body.api_key is None:
            raise HTTPException(status_code=422, detail="Enter the key to try.")
        assert header_name is not None
        headers = {header_name: f"{header_prefix or ''}{body.api_key}"}
    else:
        if body.api_key is not None:
            raise HTTPException(
                status_code=422,
                detail="A connector that takes no key is tried without one.",
            )
        headers = {}
    try:
        tools = await custom.tools(name, url, headers)
    except ServiceAdapterError as error:
        raise _tools_refusal(name, error) from None
    return {"tools": tools, "sign_in_ready": None}


@router.post("/custom-connectors", status_code=201, response_model=None)
async def create(
    body: CreateBody,
    user: Annotated[User, Depends(get_current_user)],
    is_admin: Annotated[bool, Depends(get_tenant_is_admin)],
    session: Annotated[AsyncSession, Depends(get_session)],
    broker: Annotated[ServiceBroker, Depends(get_service_broker)],
    flows: Annotated[ServiceFlows, Depends(get_service_flows)],
) -> dict[str, Any] | JSONResponse:
    """Add a connector. With a key, or for a server that takes none, the
    person who added it is connected to it at once."""
    custom = _custom(broker)
    if body.audience == "workspace" and not is_admin:
        raise HTTPException(
            status_code=403,
            detail="Only a workspace admin can add a connector for the whole "
            "workspace. Add it for yourself instead.",
        )
    header_name, header_prefix = _key_header(
        body.auth_type, body.header_name, body.header_prefix
    )
    if body.api_key is not None and body.auth_type != "api_key":
        raise HTTPException(
            status_code=422, detail="Only a connector that takes a key is given one."
        )
    try:
        url = checked_address(body.url)
        icon = (
            None
            if body.icon_data_url is None
            else icon_from_data_url(body.icon_data_url)
        )
    except CustomConnectorError as error:
        raise _unprocessable(error) from None
    slug = f"{SLUG_PREFIX}{secrets.token_hex(4)}"
    row = CustomConnector(
        tenant_id=require_tenant_id(),
        slug=slug,
        owner_id=user.id,
        audience=body.audience,
        url=url,
        name=body.name.strip(),
        description=body.description.strip(),
        category=body.category,
        auth_type=body.auth_type,
        header_name=header_name,
        header_prefix=header_prefix,
        links=None if body.links is None else body.links.model_dump(exclude_none=True),
        icon=None if icon is None else icon[0],
        icon_mime=None if icon is None else icon[1],
    )
    try:
        custom.check(row)
    except CustomConnectorError as error:
        raise _unprocessable(error) from None
    if body.auth_type == "oauth":
        # Before the row exists, so a server that refuses leaves nothing behind.
        await session.commit()
        try:
            await custom.register(row)
        except ServiceAdapterError as error:
            raise HTTPException(status_code=422, detail=str(error)) from None
    session.add(row)
    await session.commit()
    tenant_id = require_tenant_id()
    await custom.changed(tenant_id)
    entry = custom.get(slug)
    assert entry is not None
    if body.auth_type == "none" or body.api_key is not None:
        try:
            await _connect(session, broker, entry, user, body.api_key)
        except ServiceError as error:
            # Nothing was connected: the connector goes too, so the person
            # can fix what was refused and add it again.
            await STORE.delete(session, slug)
            await session.commit()
            await custom.changed(tenant_id)
            return service_refusal(error)
    return await _item(session, broker, flows, entry, user, is_admin)


@router.patch("/custom-connectors/{slug}", response_model=None)
async def change(
    slug: str,
    body: PatchBody,
    user: Annotated[User, Depends(get_current_user)],
    is_admin: Annotated[bool, Depends(get_tenant_is_admin)],
    session: Annotated[AsyncSession, Depends(get_session)],
    broker: Annotated[ServiceBroker, Depends(get_service_broker)],
    flows: Annotated[ServiceFlows, Depends(get_service_flows)],
) -> dict[str, Any]:
    """Change a connector's profile, or, for an admin, who sees it. Made
    personal, everyone else's connection to it goes, with their grants."""
    custom = _custom(broker)
    entry = _found(custom, slug, user)
    _may_edit(entry, user, is_admin)
    given = body.model_fields_set
    if "audience" in given and not is_admin:
        current = await STORE.locked(session, slug)
        if current is None:
            raise HTTPException(status_code=404, detail="Custom connector not found.")
        if body.audience != current.audience:
            raise HTTPException(
                status_code=403,
                detail="Only a workspace admin can change who sees this connector.",
            )
    fields: dict[str, Any] = {}
    for name in ("name", "description", "audience"):
        if name in given:
            value = getattr(body, name)
            if value is None:
                raise HTTPException(status_code=422, detail=f"{name} cannot be empty.")
            fields[name] = value.strip() if isinstance(value, str) else value
    if "category" in given:
        fields["category"] = body.category
    if "links" in given:
        fields["links"] = (
            None if body.links is None else body.links.model_dump(exclude_none=True)
        )
    if "icon_data_url" in given:
        try:
            icon = (
                None
                if body.icon_data_url is None
                else icon_from_data_url(body.icon_data_url)
            )
        except CustomConnectorError as error:
            raise _unprocessable(error) from None
        fields["icon"] = None if icon is None else icon[0]
        fields["icon_mime"] = None if icon is None else icon[1]
    removed: dict[str, Any] = {}
    if fields:
        row = await STORE.change(session, slug, **fields)
        try:
            custom.check(row)
        except CustomConnectorError as error:
            await session.rollback()
            raise _unprocessable(error) from None
        # The row, updated, is held until the commit, so a connect waits for
        # this and then finds the connector personal.
        if "audience" in fields and row.audience == "personal":
            removed = await broker.remove_everyone(session, slug, keep=row.owner_id)
        await session.commit()
        await _end_connections(session, broker, entry, removed, user)
        await custom.changed(require_tenant_id())
    changed = custom.get(slug)
    assert changed is not None
    return await _item(session, broker, flows, changed, user, is_admin)


@router.delete("/custom-connectors/{slug}")
async def remove(
    slug: str,
    user: Annotated[User, Depends(get_current_user)],
    is_admin: Annotated[bool, Depends(get_tenant_is_admin)],
    session: Annotated[AsyncSession, Depends(get_session)],
    broker: Annotated[ServiceBroker, Depends(get_service_broker)],
) -> dict[str, list[str]]:
    """Remove a connector, every person's connection to it and every grant
    on it; agents lose it at their next grant check. `warnings` says what
    Switch could not revoke at the server, for the person to end there."""
    custom = _custom(broker)
    entry = _found(custom, slug, user)
    _may_edit(entry, user, is_admin)
    # The row first, so a connect waits for this and then finds it gone.
    await STORE.delete(session, slug)
    removed = await broker.remove_everyone(session, slug, keep=None)
    await session.commit()
    # Revoked while the connector is still known here, through the client
    # registered at the server, which goes after.
    warnings = await _end_connections(session, broker, entry, removed, user)
    await session.execute(
        delete(ServiceOAuthClient).where(ServiceOAuthClient.service == slug)
    )
    await session.commit()
    await custom.changed(require_tenant_id())
    return {"warnings": warnings}


@router.get("/custom-connectors/{slug}/tools")
async def tools(
    slug: str,
    user: Annotated[User, Depends(get_current_user)],
    session: Annotated[AsyncSession, Depends(get_session)],
    broker: Annotated[ServiceBroker, Depends(get_service_broker)],
) -> Any:
    """The server's tools, listed now with the caller's own connection."""
    custom = _custom(broker)
    entry = _found(custom, slug, user)
    try:
        token = await broker.connection_access_token(session, user.id, slug)
    except ServiceError as error:
        return service_refusal(error)
    if token is None:
        raise HTTPException(
            status_code=409,
            detail=f"Connect {entry.name} first: its tools are listed with your "
            "own connection.",
        )
    try:
        listed = await custom.tools(entry.name, entry.url, entry.headers(token))
    except ServiceAdapterError as error:
        raise _tools_refusal(entry.name, error) from None
    return {"tools": listed}


@router.post("/custom-connectors/{slug}/connect", status_code=204, response_model=None)
async def connect(
    slug: str,
    user: Annotated[User, Depends(get_current_user)],
    session: Annotated[AsyncSession, Depends(get_session)],
    broker: Annotated[ServiceBroker, Depends(get_service_broker)],
) -> Response:
    """Connect the caller to a connector that takes no credential."""
    entry = _found(_custom(broker), slug, user)
    if entry.auth_type != "none":
        raise HTTPException(
            status_code=409,
            detail=f"{entry.name} is connected by signing in or with a key.",
        )
    try:
        await _connect(session, broker, entry, user, None)
    except ServiceError as error:
        return service_refusal(error)
    return Response(status_code=204)
