"""Connecting a service through Switch's generic OAuth sign-in.

The routes of `connections/flows.py`, for any catalog entry with the
`oauth` adapter; GitHub keeps its own (`gateway/github_connections.py`).
Switch Console starts, completes, fails, follows and drops a flow as the
signed-in person; `authorize` and `callback` are the browser's, in core mode,
and are tied to the flow by its state and a cookie rather than by a session.

The gateway starts a flow too (`POST …/flows/web`), which the callback
finishes itself and returns to the connector's page. Only there do the
browser's steps read its Switch session: the connection is written for the
person who started the flow, so the browser must be theirs. Without that
check, someone could start a sign-in and send the link to another person,
whose account at the vendor would then be connected as theirs.
"""

from __future__ import annotations

import base64
import hashlib
import json
import logging
from html import escape
from typing import Annotated
from urllib.parse import urlencode, urlsplit

from fastapi import APIRouter, Body, Depends, HTTPException, Request, Response
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core.config import SwitchConfig
from switch_core.connections.adapters import (
    ServiceAdapterError,
    ServiceUnavailableError,
)
from switch_core.connections.broker import (
    ServiceBroker,
    ServiceError,
    get_service_broker,
)
from switch_core.connections.flows import (
    INTERRUPTED,
    MAX_CODE_LENGTH,
    PASTE_ENDED,
    Exchange,
    FlowError,
    PasteEndedError,
    ServiceFlow,
    ServiceFlows,
    SignInRefusedError,
    connect_level,
    get_service_flows,
)
from switch_core.connections.loader import AccessLevel, ChoicesError, app_owner
from switch_core.db.models import ServiceConnection, Tenant, User, require_tenant_id
from switch_core.db.session_scope import tenant_session
from switch_core.db.stores.user_store import UserStore
from switch_core.gateway.admission import writes_on_get
from switch_core.gateway.auth import get_current_user, session_belongs_to
from switch_core.gateway.dependencies import (
    current_telemetry,
    get_config,
    get_session,
    get_session_factory,
    get_user_store,
)
from switch_core.gateway.service_connections import STORE, service_refusal
from switch_core.loopback import secure_cookie
from switch_core.telemetry.people import as_person, report_service_connected

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/service-connections/{service}/flows")
TOKEN_PATTERN = r"^[A-Za-z0-9_-]{43}$"
# A browser back with a flow that is gone: whichever way it started, the
# person starts again where they began.
LOST = "Sign-in was interrupted or took too long. Connect again."
NOT_YOURS = (
    "This sign-in was started by someone else, or you are no longer signed in "
    "to Switch. Sign in, and connect again from Connectors."
)


def _cookie(state: str) -> str:
    return "switch_service_" + state


def _cookie_path(service: str) -> str:
    return f"/gateway/service-connections/{service}/flows/callback"


_PAGE_CSS = (
    ":root{color-scheme:light dark;--bg:linear-gradient(180deg,#b9d6e5 0%,#cfdfe8 32%,#e6e9ea 64%,#f3ddd3 100%);"
    "--card:rgba(255,255,255,.68);--border:rgba(255,255,255,.78);--fg:#1b1817;--muted:#57534e;--shadow:0 12px 48px rgba(40,20,10,.12)}"
    "@media(prefers-color-scheme:dark){:root{--bg:linear-gradient(180deg,#0e3946 0%,#16313b 35%,#22292f 65%,#3a2826 100%);"
    "--card:rgba(24,24,27,.68);--border:rgba(255,255,255,.14);--fg:#fafafa;--muted:#9f9fa9;--shadow:0 12px 48px rgba(0,0,0,.45)}}"
    "*{box-sizing:border-box}body{margin:0;min-height:100vh;display:flex;align-items:center;justify-content:center;padding:24px;"
    "background:var(--bg);color:var(--fg);font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,sans-serif;-webkit-font-smoothing:antialiased}"
    "main{width:100%;max-width:420px;padding:32px 28px;border-radius:24px;background:var(--card);border:1px solid var(--border);"
    "backdrop-filter:blur(20px);-webkit-backdrop-filter:blur(20px);box-shadow:var(--shadow);text-align:center}"
    ".brand{font-size:13px;font-weight:600;letter-spacing:-.01em;opacity:.75;margin:0 0 18px}"
    ".badge{width:44px;height:44px;margin:0 auto 14px;border-radius:14px;display:flex;align-items:center;justify-content:center;"
    "font-size:20px;font-weight:700}"
    ".badge-ok{background:rgba(0,153,102,.14);color:#007d55}"
    ".badge-err{background:rgba(213,62,79,.14);color:#ac3943}"
    "h1{margin:0 0 10px;font-size:20px;font-weight:600;letter-spacing:-.015em}"
    "p{margin:0;font-size:14px;line-height:1.55;color:var(--muted)}"
)
_PAGE_STYLE_HASH = base64.b64encode(
    hashlib.sha256(_PAGE_CSS.encode("utf-8")).digest()
).decode("ascii")
_PAGE_CSP = (
    f"default-src 'none'; style-src 'sha256-{_PAGE_STYLE_HASH}'; "
    "form-action 'none'; frame-ancestors 'none'; base-uri 'none'"
)


def _page(name: str, message: str, status: int) -> HTMLResponse:
    title = escape(f"Switch · {name}")
    is_ok = 200 <= status < 300
    badge_cls = "badge badge-ok" if is_ok else "badge badge-err"
    badge_symbol = "&#10003;" if is_ok else "!"
    heading = escape(
        f"{name} connected"
        if is_ok
        else (
            "Could not complete sign-in"
            if name == "Connections"
            else f"Could not connect {name}"
        )
    )
    body = (
        "<!doctype html><html lang=en><head><meta charset=utf-8>"
        "<meta name=viewport content='width=device-width,initial-scale=1'>"
        f"<title>{title}</title>"
        f"<style>{_PAGE_CSS}</style></head><body><main>"
        "<div class=brand>Switch</div>"
        f"<div class='{badge_cls}' aria-hidden=true>{badge_symbol}</div>"
        f"<h1>{heading}</h1>"
        f"<p>{escape(message)}</p>"
        "</main></body></html>"
    )
    return HTMLResponse(
        body,
        status_code=status,
        headers={
            "Cache-Control": "no-store",
            "Referrer-Policy": "no-referrer",
            "Content-Security-Policy": _PAGE_CSP,
        },
    )


async def _owned(
    flows: ServiceFlows, service: str, flow_id: str, user: User
) -> ServiceFlow:
    try:
        flow = await flows.owned(flow_id, require_tenant_id(), user.id)
    except FlowError as error:
        raise HTTPException(410, str(error)) from None
    if flow.service != service:
        raise HTTPException(404, "Sign-in not found.")
    return flow


class StartFlow(BaseModel):
    model_config = ConfigDict(extra="forbid")
    port: int = Field(strict=True, ge=1024, le=65535)
    state: str = Field(pattern=TOKEN_PATTERN)
    completion_secret: str = Field(pattern=TOKEN_PATTERN)
    # What the person picked before signing in, for an entry that asks
    # (`auth.oauth.choices`); a Console from before them sends none.
    choices: dict[str, str] | None = None
    # The level to connect at (`connect_levels`); a Console from before
    # levels sends none, and connects at the highest the entry offers.
    level: AccessLevel | None = None


class StartWebFlow(BaseModel):
    model_config = ConfigDict(extra="forbid")
    # What the person picked before signing in, for an entry that asks
    # (`auth.oauth.choices`); a dashboard page from before them sends none.
    # An entry asks four at most (`OAuthClient.choices`); a value is one of
    # its fixed list.
    choices: dict[
        Annotated[str, Field(max_length=64)], Annotated[str, Field(max_length=256)]
    ] = Field(default_factory=dict, max_length=4)
    # The level to connect at (`connect_levels`); a page from before levels
    # sends none, and connects at the highest the entry offers.
    level: AccessLevel | None = None


class PastedAddress(BaseModel):
    """The address the browser landed on after a manual-step sign-in."""

    model_config = ConfigDict(extra="forbid")
    address: str = Field(min_length=1, max_length=MAX_CODE_LENGTH + 2048)


class FlowSecret(BaseModel):
    model_config = ConfigDict(extra="forbid")
    completion_secret: str = Field(pattern=TOKEN_PATTERN)


class CompleteFlow(FlowSecret):
    code: str = Field(min_length=1, max_length=MAX_CODE_LENGTH)


class FailFlow(FlowSecret):
    """What the vendor sent Console's listener in place of a code. Core
    shortens it further, and takes out any markup, before it is shown."""

    error: str = Field(max_length=256)
    error_description: str | None = Field(max_length=2048)


async def _owners_browser(
    request: Request,
    flow: ServiceFlow,
    session_factory: async_sessionmaker[AsyncSession],
    user_store: UserStore,
    config: SwitchConfig,
) -> bool:
    """Whether the browser is signed in to Switch as the person who started
    `flow`, in a workspace they may still use."""
    if await session_belongs_to(
        request,
        session_factory,
        user_store,
        config,
        user_id=flow.user_id,
        tenant_id=flow.tenant_id,
    ):
        return True
    refused_browser(request, flow.service, flow.tenant_id, flow.user_id)
    return False


def refused_browser(
    request: Request, service: str, tenant_id: str, user_id: str
) -> None:
    """A web sign-in reached in a browser not signed in as whoever started it:
    a link sent on to someone else, or a session that ended meanwhile."""
    logger.warning(
        "Refused a %s sign-in step (%s) in a browser not signed in as the person "
        "who started it: tenant=%s user=%s",
        service,
        request.url.path.rsplit("/", 1)[-1],
        tenant_id,
        user_id,
    )


def opened_elsewhere(request: Request, callback: str, name: str) -> str | None:
    """Why a sign-in started from this page could not finish, or None.

    The vendor returns the browser to `callback`, where the Switch session it
    must carry is only if the page is open on that host too: a cookie is the
    host's, whatever the port. The dashboard's POST names the page's origin.
    Both addresses are named: the person is already on a Switch address, so
    naming only the other reads as being told to go where they are. Where a
    proxy sends the callback's host on to the page's, opening it lands right
    back here, so the last sentence says who can put the two on one address.
    """
    origin = request.headers.get("origin")
    if origin is None:
        return None
    page, back = urlsplit(origin), urlsplit(callback)
    if page.hostname == back.hostname:
        return None
    where = f"{back.scheme}://{back.netloc}"
    if not page.hostname:
        return (
            f"This page is open at another address; {name} returns sign-ins to "
            f"{where}. Open Switch at {where} and connect from there."
        )
    here = f"{page.scheme}://{page.netloc}"
    return (
        f"You're on {here}; {name} returns sign-ins to {where}. "
        f"Open Switch at {where} and connect from there. If that brings you "
        f"back here, ask whoever runs Switch to have {name} return sign-ins "
        f"to {here}."
    )


def connector_page(service: str, state: str) -> str:
    """The gateway page a sign-in started there returns to: the connector's,
    which reads the flow's outcome by its id."""
    return f"/connectors/{service}?" + urlencode({"sign_in": state})


@router.post("/web", response_model=None)
async def start_web(
    service: str,
    request: Request,
    body: Annotated[StartWebFlow, Body(default_factory=StartWebFlow)],
    user: Annotated[User, Depends(get_current_user)],
    session: Annotated[AsyncSession, Depends(get_session)],
    broker: Annotated[ServiceBroker, Depends(get_service_broker)],
    flows: Annotated[ServiceFlows, Depends(get_service_flows)],
) -> dict | JSONResponse:
    """Begin signing in from the gateway: the browser goes to `url`, and
    comes back to the connector's page with the flow's id."""
    try:
        broker.require_usable(service, user.id)
        await broker.require_workspace_enabled(session, service)
        broker.require_connectable_anew(service)
        definition, adapter = await broker.sign_in(session, service)
    except ServiceError as error:
        return service_refusal(error)
    if flows.public_url is not None:
        elsewhere = opened_elsewhere(request, flows.public_url, definition.name)
        if elsewhere is not None:
            raise HTTPException(409, elsewhere)
    try:
        choices = adapter.checked_choices(body.choices)
    except ChoicesError as error:
        raise HTTPException(422, str(error)) from None
    tenant = await session.get(Tenant, require_tenant_id())
    if tenant is None:
        raise HTTPException(404, "Workspace not found.")
    try:
        flow = await flows.start_web(
            definition=definition,
            tenant_id=require_tenant_id(),
            user_id=user.id,
            owner_label=f"{user.name} ({user.email}) in {tenant.name}",
            choices=choices,
            level=connect_level(definition, body.level),
        )
    except FlowError as error:
        raise HTTPException(409, str(error)) from None
    return {"id": flow.state, "url": flows.authorize_url(service, flow.state)}


@router.post("/paste", response_model=None)
async def start_paste(
    service: str,
    body: Annotated[StartWebFlow, Body(default_factory=StartWebFlow)],
    user: Annotated[User, Depends(get_current_user)],
    session: Annotated[AsyncSession, Depends(get_session)],
    broker: Annotated[ServiceBroker, Depends(get_service_broker)],
    flows: Annotated[ServiceFlows, Depends(get_service_flows)],
) -> dict | JSONResponse:
    """Begin a manual-step sign-in from the gateway: the browser opens the
    vendor's `url`, comes back to the loopback address, and the person pastes
    that address to `…/{id}/paste`. Needs no admin at the vendor."""
    try:
        broker.require_usable(service, user.id)
        await broker.require_workspace_enabled(session, service)
        broker.require_connectable_anew(service)
        definition, adapter = await broker.sign_in(session, service)
    except ServiceError as error:
        return service_refusal(error)
    try:
        choices = adapter.checked_choices(body.choices)
    except ChoicesError as error:
        raise HTTPException(422, str(error)) from None
    tenant = await session.get(Tenant, require_tenant_id())
    if tenant is None:
        raise HTTPException(404, "Workspace not found.")
    try:
        flow = await flows.start_paste(
            definition=definition,
            tenant_id=require_tenant_id(),
            user_id=user.id,
            owner_label=f"{user.name} ({user.email}) in {tenant.name}",
            choices=choices,
            level=connect_level(definition, body.level),
        )
    except FlowError as error:
        raise HTTPException(409, str(error)) from None
    try:
        url, _ = await flows.vendor_url(flow, adapter)
    except ServiceAdapterError as error:
        await flows.discard(flow)
        status = 503 if isinstance(error, ServiceUnavailableError) else 502
        raise HTTPException(status, str(error)) from None
    return {"id": flow.state, "url": url}


@router.post("/{flow_id}/paste", response_model=None)
async def finish_paste(
    service: str,
    flow_id: str,
    body: PastedAddress,
    user: Annotated[User, Depends(get_current_user)],
    session: Annotated[AsyncSession, Depends(get_session)],
    broker: Annotated[ServiceBroker, Depends(get_service_broker)],
    flows: Annotated[ServiceFlows, Depends(get_service_flows)],
) -> dict | JSONResponse:
    """The person pasted the address their browser landed on: Core takes the
    code from it, exchanges it, and writes the connection, as for Console's.
    Only the person who started the sign-in can finish it. One that can no
    longer finish answers 410, so the dashboard offers to start again."""
    try:
        flow = await flows.owned(flow_id, require_tenant_id(), user.id)
    except FlowError:
        raise HTTPException(410, PASTE_ENDED) from None
    if flow.service != service:
        raise HTTPException(404, "Sign-in not found.")
    if flows.pasted_again(flow, body.address):
        return {"already": True, "warning": flow.warning, "account": flow.account_label}
    try:
        _, adapter = await broker.sign_in(session, service)
    except ServiceError as error:
        await flows.refuse(flow.stored, error.message)
        return service_refusal(error)
    own = await STORE.get_connection(session, user.id, service)
    try:
        exchange = await flows.finish_paste(
            flow,
            address=body.address,
            adapter=adapter,
            discard=lambda signed_in: broker.discard_sign_in(
                session,
                service=service,
                kept=own,
                secret=signed_in.secret,
                oauth_client_id=signed_in.client_id,
                account_id=None,
                choices=flow.choices,
            ),
        )
    except PasteEndedError as error:
        raise HTTPException(410, str(error)) from None
    except FlowError as error:
        raise HTTPException(400, str(error)) from None
    except ServiceUnavailableError as error:
        raise HTTPException(410, str(error)) from None
    try:
        written = await _connect(session, broker, flows, flow, exchange, user.id)
    except Exception:
        logger.exception(
            "Writing a %s connection from a pasted sign-in failed: tenant=%s user=%s",
            service,
            flow.tenant_id,
            user.id,
        )
        await flows.failed(exchange.flow, not_saved(flow.name))
        await session.rollback()
        return JSONResponse(status_code=500, content={"detail": not_saved(flow.name)})
    if isinstance(written, JSONResponse) and written.status_code < 500:
        # The flow failed with why: this sign-in can't finish now.
        return JSONResponse(status_code=410, content=json.loads(bytes(written.body)))
    return written


@router.post("", response_model=None)
async def start(
    service: str,
    body: StartFlow,
    user: Annotated[User, Depends(get_current_user)],
    session: Annotated[AsyncSession, Depends(get_session)],
    broker: Annotated[ServiceBroker, Depends(get_service_broker)],
    flows: Annotated[ServiceFlows, Depends(get_service_flows)],
) -> dict | JSONResponse:
    """Begin signing in: where to send the browser, which way it returns,
    and, in core mode, Core's callback it returns to, for Console to show in
    case the vendor refuses it."""
    try:
        broker.require_usable(service, user.id)
        await broker.require_workspace_enabled(session, service)
        broker.require_connectable_anew(service)
        definition, adapter = await broker.sign_in(session, service)
    except ServiceError as error:
        return service_refusal(error)
    try:
        choices = adapter.checked_choices(body.choices or {})
    except ChoicesError as error:
        raise HTTPException(422, str(error)) from None
    tenant = await session.get(Tenant, require_tenant_id())
    if tenant is None:
        raise HTTPException(404, "Workspace not found.")
    try:
        flow = await flows.start(
            definition=definition,
            tenant_id=require_tenant_id(),
            user_id=user.id,
            state=body.state,
            port=body.port,
            completion_secret=body.completion_secret,
            owner_label=f"{user.name} ({user.email}) in {tenant.name}",
            choices=choices,
            level=connect_level(definition, body.level),
        )
    except FlowError as error:
        raise HTTPException(409, str(error)) from None
    if flow.mode == "core":
        url = flows.authorize_url(service, body.state)
    else:
        try:
            url, _ = await flows.vendor_url(flow, adapter)
        except ServiceAdapterError as error:
            # Console reads the reason from this answer, so the flow goes.
            await flows.discard(flow)
            status = 503 if isinstance(error, ServiceUnavailableError) else 502
            raise HTTPException(status, str(error)) from None
    return {
        "id": body.state,
        "url": url,
        "mode": flow.mode,
        "callback_url": flow.callback_url,
        "callback_service": flow.callback_service,
    }


@router.get("/authorize")
async def authorize(
    service: str,
    state: str,
    broker: Annotated[ServiceBroker, Depends(get_service_broker)],
    flows: Annotated[ServiceFlows, Depends(get_service_flows)],
    session_factory: Annotated[
        async_sessionmaker[AsyncSession], Depends(get_session_factory)
    ],
    request: Request,
    user_store: Annotated[UserStore, Depends(get_user_store)],
    config: Annotated[SwitchConfig, Depends(get_config)],
) -> Response:
    """The browser leaves for the vendor through Core, which marks it. A
    refusal on the way, by this server or the vendor, fails the flow with its
    reason, so Console or the connector's page shows it at once, and the page
    here says it too.

    Nobody need be signed in here, so the workspace is the flow's: its app
    is the one the browser is sent to. A flow the gateway started leaves only
    with its owner's browser, which it returns to."""
    try:
        flow = await flows.flow(state)
        if flow.service != service or flow.mode != "core":
            raise FlowError(INTERRUPTED)
    except FlowError:
        return _page("Connections", LOST, 400)
    if flow.on_web and not await _owners_browser(
        request, flow, session_factory, user_store, config
    ):
        return _page(flow.name, NOT_YOURS, 403)
    refusal: ServiceError | None
    async with tenant_session(session_factory, flow.tenant_id) as session:
        try:
            _, adapter = await broker.sign_in(session, service)
        except ServiceError as error:
            refusal = error
        else:
            refusal = None
    if refusal is not None:
        await flows.refuse(flow.stored, refusal.message)
        if flow.on_web:
            return _returned(flow, connector_page(service, state))
        return _page(flow.name, refusal.message, refusal.status_code)
    try:
        url, nonce = await flows.vendor_url(flow, adapter)
    except FlowError:
        return _page(flow.name, flow.interrupted, 400)
    except ServiceAdapterError as error:
        # The flow failed with why.
        if flow.on_web:
            return _returned(flow, connector_page(service, state))
        status = 503 if isinstance(error, ServiceUnavailableError) else 502
        return _page(flow.name, str(error), status)
    response = RedirectResponse(
        url, headers={"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"}
    )
    response.set_cookie(
        _cookie(state),
        nonce,
        max_age=600,
        secure=secure_cookie(flow.stored.redirect_uri),
        httponly=True,
        samesite="lax",
        path=_cookie_path(flow.callback_service),
    )
    return response


@router.get("/callback", dependencies=[Depends(writes_on_get)])
async def callback(
    service: str,
    request: Request,
    flows: Annotated[ServiceFlows, Depends(get_service_flows)],
    broker: Annotated[ServiceBroker, Depends(get_service_broker)],
    session_factory: Annotated[
        async_sessionmaker[AsyncSession], Depends(get_session_factory)
    ],
    user_store: Annotated[UserStore, Depends(get_user_store)],
    config: Annotated[SwitchConfig, Depends(get_config)],
) -> Response:
    """Back from the vendor: the browser takes the code on to Switch Console,
    on the computer it left from, or, for a sign-in started in the gateway,
    Core finishes it here and sends the browser back to the gateway."""
    state = request.query_params.get("state", "")
    try:
        flow = await flows.flow(state)
        if flow.callback_service != service:
            raise FlowError(INTERRUPTED)
    except FlowError:
        return _page("Connections", LOST, 400)
    if flow.on_web:
        return await _finish_on_web(
            request,
            flow,
            flows=flows,
            broker=broker,
            session_factory=session_factory,
            user_store=user_store,
            config=config,
        )
    try:
        target = await flows.deliver(
            flow,
            code=request.query_params.get("code", ""),
            error=request.query_params.get("error", ""),
            description=request.query_params.get("error_description"),
            nonce=request.cookies.get(_cookie(state), ""),
        )
    except SignInRefusedError as refusal:
        return _page(flow.name, f"{refusal} Return to Switch Console.", 400)
    except FlowError:
        return _page("Connections", INTERRUPTED, 400)
    return _returned(flow, target)


def _returned(flow: ServiceFlow, target: str) -> Response:
    """The browser sent on from Core, its flow cookie spent."""
    response = RedirectResponse(
        target,
        status_code=303,
        headers={"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"},
    )
    response.delete_cookie(
        _cookie(flow.state),
        path=_cookie_path(flow.callback_service),
        secure=secure_cookie(flow.stored.redirect_uri),
        httponly=True,
        samesite="lax",
    )
    return response


async def _finish_on_web(
    request: Request,
    flow: ServiceFlow,
    *,
    flows: ServiceFlows,
    broker: ServiceBroker,
    session_factory: async_sessionmaker[AsyncSession],
    user_store: UserStore,
    config: SwitchConfig,
) -> Response:
    """A sign-in started in the gateway, back from the vendor: Core
    exchanges the code and writes the connection, for the person whose
    session the browser carries and who started it, then returns the
    browser to the connector's page, where the flow says how it ended."""
    if not await _owners_browser(request, flow, session_factory, user_store, config):
        return _page(flow.name, NOT_YOURS, 403)
    back = _returned(flow, connector_page(flow.service, flow.state))
    async with tenant_session(session_factory, flow.tenant_id) as session:
        try:
            _, adapter = await broker.sign_in(session, flow.service)
        except ServiceError as error:
            await flows.refuse(flow.stored, error.message)
            return back
        own = await STORE.get_connection(session, flow.user_id, flow.service)
        try:
            exchange = await flows.finish_web(
                flow,
                code=request.query_params.get("code", ""),
                error=request.query_params.get("error", ""),
                description=request.query_params.get("error_description"),
                nonce=request.cookies.get(_cookie(flow.state), ""),
                adapter=adapter,
                discard=lambda signed_in: broker.discard_sign_in(
                    session,
                    service=flow.service,
                    kept=own,
                    secret=signed_in.secret,
                    oauth_client_id=signed_in.client_id,
                    account_id=None,
                    choices=flow.choices,
                ),
            )
        except (FlowError, ServiceAdapterError):
            # The flow failed with why, for the page to say.
            return back
        try:
            await _connect(session, broker, flows, flow, exchange, flow.user_id)
        except Exception:
            # The browser goes back to the page all the same, which says the
            # sign-in failed, rather than to an error page with no way on.
            logger.exception(
                "Writing a %s connection from the web failed: tenant=%s user=%s",
                flow.service,
                flow.tenant_id,
                flow.user_id,
            )
            await flows.failed(exchange.flow, not_saved(flow.name))
    return back


def not_saved(name: str) -> str:
    return f"Switch couldn't save your {name} connection. Connect again."


@router.post("/{flow_id}/complete", response_model=None)
async def complete(
    service: str,
    flow_id: str,
    body: CompleteFlow,
    user: Annotated[User, Depends(get_current_user)],
    session: Annotated[AsyncSession, Depends(get_session)],
    broker: Annotated[ServiceBroker, Depends(get_service_broker)],
    flows: Annotated[ServiceFlows, Depends(get_service_flows)],
) -> dict | JSONResponse:
    """Console hands back the code its listener received, with its secret:
    Core exchanges it, reads the account and writes the connection."""
    flow = await _owned(flows, service, flow_id, user)
    try:
        _, adapter = await broker.sign_in(session, service)
    except ServiceError as error:
        await flows.refuse(flow.stored, error.message)
        return service_refusal(error)
    own = await STORE.get_connection(session, user.id, service)
    try:
        exchange = await flows.complete(
            flow,
            completion_secret=body.completion_secret,
            code=body.code,
            adapter=adapter,
            discard=lambda signed_in: broker.discard_sign_in(
                session,
                service=service,
                kept=own,
                secret=signed_in.secret,
                oauth_client_id=signed_in.client_id,
                account_id=None,
                choices=flow.choices,
            ),
        )
    except FlowError as error:
        raise HTTPException(400, str(error)) from None
    except ServiceUnavailableError as error:
        raise HTTPException(503, str(error)) from None
    try:
        return await _connect(session, broker, flows, flow, exchange, user.id)
    except Exception:
        # The flow fails with why, as the web's does, rather than read as
        # pending until it expires.
        logger.exception(
            "Writing a %s connection from Switch Console failed: tenant=%s user=%s",
            service,
            flow.tenant_id,
            user.id,
        )
        await flows.failed(exchange.flow, not_saved(flow.name))
        await session.rollback()
        return JSONResponse(status_code=500, content={"detail": not_saved(flow.name)})


async def _connect(
    session: AsyncSession,
    broker: ServiceBroker,
    flows: ServiceFlows,
    flow: ServiceFlow,
    exchange: Exchange,
    user_id: str,
) -> dict | JSONResponse:
    """Write the connection an exchange signed in, for `user_id` in the
    session's workspace, and settle its flow: connected, or failed with why.
    Answers as `complete` does."""
    service = flow.service
    try:
        consent = flows.consent(exchange)
    except FlowError as error:
        await flows.failed(exchange.flow, str(error))
        return JSONResponse(status_code=400, content={"detail": str(error)})
    account, signed_in = exchange.account, exchange.signed_in
    # The entries that sign in through the same app reach the same account
    # at the vendor (and, at Google, the same grant): one Switch user holds it.
    app = app_owner(broker.definition(service))
    same_app = [
        slug
        for slug, entry in broker.catalog.items()
        if app_owner(entry.definition) == app
    ]
    if service not in same_app:
        same_app.append(service)
    await session.execute(
        text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"),
        {"key": f"service-link:{require_tenant_id()}:{app}"},
    )
    holder = await session.scalar(
        select(ServiceConnection)
        .where(
            ServiceConnection.tenant_id == require_tenant_id(),
            ServiceConnection.service.in_(same_app),
            ServiceConnection.user_id != user_id,
            ServiceConnection.account_id == account.account_id,
        )
        .order_by(ServiceConnection.service != service, ServiceConnection.service)
        .limit(1)
    )
    if holder is not None:
        linked = (
            f"This {flow.name} account is already linked to another Switch "
            "user in this Switch workspace"
            + (
                ""
                if holder.service == service
                else f", through {broker.definition(holder.service).name}"
            )
            + ". Remove that link first."
        )
        try:
            note = await broker.discard_sign_in(
                session,
                service=service,
                kept=holder,
                secret=signed_in.secret,
                oauth_client_id=signed_in.client_id,
                account_id=account.account_id,
                choices=exchange.choices,
            )
        except Exception:
            # The refusal must still reach the person and end the flow.
            logger.exception("%s unkept sign-in discard failed", service)
            note = f"Switch could not check the sign-in {flow.name} just issued."
        if note is not None:
            linked = f"{linked} {note}"
        await flows.failed(exchange.flow, linked)
        return JSONResponse(
            status_code=409,
            content={
                "detail": linked,
                "code": "account_linked_elsewhere",
                "retryable": False,
            },
        )
    try:
        warning = await broker.connect(
            session,
            user_id=user_id,
            service=service,
            consent=consent,
            granted_scopes=signed_in.granted_scopes,
            account_id=account.account_id,
            external_identity=account.label,
            secret=signed_in.secret,
            oauth_client_id=signed_in.client_id,
            method="oauth",
            choices=exchange.choices,
        )
    except ServiceError as error:
        await flows.failed(exchange.flow, error.message)
        return service_refusal(error)
    with as_person(user_id, on_behalf=False):
        report_service_connected(current_telemetry(), service, "oauth")
    await flows.connected(exchange, warning)
    logger.info(
        "Service account linked: tenant=%s user=%s service=%s",
        require_tenant_id(),
        user_id,
        service,
    )
    return {"warning": warning, "consent": consent, "account": account.label}


@router.post("/{flow_id}/fail", status_code=204)
async def fail(
    service: str,
    flow_id: str,
    body: FailFlow,
    user: Annotated[User, Depends(get_current_user)],
    flows: Annotated[ServiceFlows, Depends(get_service_flows)],
) -> Response:
    """Console's listener was sent the vendor's refusal rather than a code,
    in loopback mode: the flow fails with what the vendor said, at once."""
    flow = await _owned(flows, service, flow_id, user)
    try:
        await flows.vendor_refused(
            flow,
            completion_secret=body.completion_secret,
            error=body.error,
            description=body.error_description,
        )
    except FlowError as error:
        raise HTTPException(400, str(error)) from None
    return Response(status_code=204)


@router.get("/{flow_id}")
async def flow_status(
    service: str,
    flow_id: str,
    user: Annotated[User, Depends(get_current_user)],
    flows: Annotated[ServiceFlows, Depends(get_service_flows)],
) -> dict:
    flow = await _owned(flows, service, flow_id, user)
    return {
        "status": (
            flow.status
            if flow.status in ("checking", "connected", "failed")
            else "pending"
        ),
        "account": flow.account_label,
        "error": flow.error,
        "warning": flow.warning,
    }


@router.delete("/{flow_id}", status_code=204)
async def drop(
    service: str,
    flow_id: str,
    user: Annotated[User, Depends(get_current_user)],
    flows: Annotated[ServiceFlows, Depends(get_service_flows)],
) -> Response:
    """Console is done with the flow: cancelled, or its outcome read."""
    await flows.discard(await _owned(flows, service, flow_id, user))
    return Response(status_code=204)
