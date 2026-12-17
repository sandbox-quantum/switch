"""A person signing in to a service, for any OAuth/MCP catalog entry.

Switch Console starts a flow with a one-time state, the port of its listener
on 127.0.0.1 and a completion secret. Core keeps the PKCE verifier and
exchanges the code itself, so neither Console nor the browser ever holds a
token. The browser comes back one of two ways, as the catalog allows, the
server names (`SERVICE_SIGN_IN_REDIRECT`) and this server can offer:

- **loopback**: the vendor redirects straight to Console's listener.
- **core**: the vendor redirects to Core's callback, which sends the browser
  straight on to Console's listener with the code. A cookie set when the
  browser left through Core ties the return to that browser.

Either way Console posts the code back with its completion secret, and Core
exchanges it, reads the account and writes the connection through
`ServiceBroker.connect` in that one step. The flow then reads connected, or
failed with the reason, holding no token, until it expires or Console drops
it. A vendor that sends the browser back with an error rather than a code
fails the flow with what it said: at Core's callback in core mode, and
through Console, whose listener received it, in loopback mode.

A flow started from the gateway (`start_web`) finishes in the browser
instead: it leaves and returns through Core as a **core** flow does, and at
the callback Core exchanges the code itself, for the person whose Switch
session the browser carries, and sends the browser back to the connector's
page. Nothing holds its completion secret, so Console cannot complete it.

What the person picked before signing in, where the entry asks
(`auth.oauth.choices`, a vendor's site), Console gives with the start. The
flow keeps it, every step calls the vendor where it says, and the
connection is written with it.

Flows are rows in `sign_in_flows` (`connections/sign_in_flows.py`), as
GitHub's are, so any switch-core process can take any step: ten minutes each,
at most 256 per workspace, one per person.
"""

from __future__ import annotations

import logging
import secrets
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from typing import Literal
from urllib.parse import parse_qs, urlencode, urlsplit

from fastapi import Request

from switch_core.connections.adapters import (
    ReauthorizationRequiredError,
    ServiceAdapterError,
    ServiceUnavailableError,
)
from switch_core.connections.adapters.oauth import (
    Identity,
    OAuthAdapter,
    SignIn,
    s256,
)
from switch_core.connections.loader import (
    AccessLevel,
    ConnectionDefinition,
    RedirectMode,
    app_owner,
)
from switch_core.connections.oauth_clients import (
    core_callback,
    is_https_url,
    loopback_redirect,
    sign_in_mode,
)
from switch_core.connections.sign_in_flows import (
    FlowGoneError,
    FlowsBusyError,
    FlowUsedError,
    SignInFlows,
    StoredFlow,
    digest,
    vendor_refusal,
)
from switch_core.loopback import http_on_loopback

logger = logging.getLogger(__name__)

KIND = "service"
# Some vendors issue codes as signed tokens: Atlassian's run past 2,000
# characters.
MAX_CODE_LENGTH = 8192
INTERRUPTED = "Sign-in was interrupted. Start it again from Switch Console."
WEB_INTERRUPTED = "Sign-in was interrupted. Connect again."
# Marks a flow started from the gateway, in its details: it returns to the
# browser, not to a listener, so it has no port.
RETURNS_TO_WEB = {"returns_to": "web"}
# Marks a flow the gateway started that comes back to the loopback address
# with nothing listening there: the person pastes that address back.
RETURNS_BY_PASTE = {"returns_to": "paste"}
NO_LISTENER = 0
# Where the dashboard offers a manual-step sign-in: `auto`, except on a
# loopback server; `always`, there too, to try it in local development.
ManualSignIn = Literal["auto", "always"]
# The port a pasted sign-in names, for a vendor that takes any loopback port:
# away from the ports Switch Console listens on first, so a Console sign-in
# in progress doesn't answer the browser in place of the page that won't load.
PASTE_PORT = 39299
# A manual sign-in that can no longer finish: the person starts another.
PASTE_ENDED = (
    "This sign-in has ended. It expired, was declined, or a newer one "
    "replaced it. Start again."
)
NOT_THIS_SIGN_IN = (
    "This address is from a sign-in you didn't start here. Paste the one "
    "from the sign-in you just opened."
)


def connect_levels(definition: ConnectionDefinition) -> list[AccessLevel]:
    """The levels a person may connect `definition` at, lowest first: each
    one it names where it lets them pick (`pick_level_at_connect`), else the
    highest alone. Unscoped access is write alone: no scope can narrow it."""
    access = definition.access
    if access is None:
        return []
    if access.unscoped:
        return ["write"]
    levels: list[AccessLevel] = []
    if access.read is not None:
        levels.append("read")
    if access.write is not None:
        levels.append("write")
    return levels if definition.pick_level_at_connect else levels[-1:]


def connect_level(
    definition: ConnectionDefinition, asked: AccessLevel | None
) -> AccessLevel:
    """The level a sign-in asks for: `asked`, or, where the person named
    none (a Console or page from before levels), the highest the entry
    offers, which grants may then use up to."""
    levels = connect_levels(definition)
    if not levels:
        raise FlowError(f"{definition.name} names no access level to connect at.")
    if asked is None:
        return levels[-1]
    if asked not in levels:
        raise FlowError(f"{definition.name} can't be connected for {asked} access.")
    return asked


def client_changed(name: str) -> str:
    return f"Switch's {name} app changed during your sign-in. Start it again."


class FlowError(Exception):
    """The flow cannot go on; the message is for the person."""


class PasteEndedError(FlowError):
    """A manual sign-in that can no longer finish: it failed, was used, or
    is gone. Unlike other `FlowError`s, pasting again cannot help."""


class SignInRefusedError(FlowError):
    """The vendor sent the browser back with a refusal, and the flow failed
    with it. Unlike other `FlowError`s, the message is for the browser too."""


@dataclass(frozen=True)
class ServiceFlow:
    """A service sign-in as its row stands.

    Status runs pending → authorizing → (core: delivered) → checking →
    connected | failed.
    """

    stored: StoredFlow

    @property
    def state(self) -> str:
        return self.stored.state

    @property
    def service(self) -> str:
        return self.stored.service

    @property
    def tenant_id(self) -> str:
        return self.stored.tenant_id

    @property
    def user_id(self) -> str:
        return self.stored.user_id

    @property
    def name(self) -> str:
        return str(self.stored.details["name"])

    @property
    def mode(self) -> RedirectMode:
        return "core" if self.stored.mode == "core" else "loopback"

    @property
    def on_web(self) -> bool:
        """Started from the gateway: it finishes at Core's callback."""
        return self.stored.details.get("returns_to") == "web"

    @property
    def by_paste(self) -> bool:
        """Started from the gateway to come back to the loopback address,
        which the person pastes back."""
        return self.stored.details.get("returns_to") == "paste"

    @property
    def interrupted(self) -> str:
        return WEB_INTERRUPTED if self.on_web else INTERRUPTED

    @property
    def callback_url(self) -> str | None:
        """Core's callback the vendor sends the browser back to, in core
        mode, which the vendor may refuse until its admin allow-lists it."""
        return self.stored.redirect_uri if self.mode == "core" else None

    @property
    def callback_service(self) -> str:
        """The entry whose callback the sign-in comes back to: the one whose
        app it signs in through. A flow started before flows kept it went
        through its own entry's."""
        return str(self.stored.details.get("callback_service", self.service))

    @property
    def status(self) -> str:
        return self.stored.status

    @property
    def port(self) -> int:
        return self.stored.port

    @property
    def choices(self) -> dict[str, str]:
        """What the person picked before signing in; none from a flow
        started before flows kept it, when no entry offered a choice."""
        return dict(self.stored.details.get("choices", {}))

    @property
    def error(self) -> str | None:
        return self.stored.error

    @property
    def account_label(self) -> str | None:
        return self.stored.account_label

    @property
    def warning(self) -> str | None:
        return self.stored.warning


@dataclass(frozen=True)
class Exchange:
    """What the vendor issued for a flow's code: held in memory only until
    the connection is written, never in the flow's row."""

    flow: StoredFlow
    signed_in: SignIn
    account: Identity
    choices: dict[str, str]


def get_service_flows(request: Request) -> ServiceFlows:
    """The flows `gateway/app.py` installs on the gateway."""
    flows = getattr(request.app.state, "service_flows", None)
    if not isinstance(flows, ServiceFlows):
        raise RuntimeError("No service sign-in flows are installed on this app.")
    return flows


class ServiceFlows:
    def __init__(
        self,
        public_url: str | None,
        redirects: Mapping[str, RedirectMode],
        flows: SignInFlows,
        manual_sign_in: ManualSignIn,
        apps_in_review: frozenset[str],
    ) -> None:
        self._public_url = public_url
        # Services whose server-registered app awaits the vendor's review
        # (`SERVICE_APPS_IN_REVIEW`).
        self._apps_in_review = apps_in_review
        # Where the dashboard offers a manual-step sign-in
        # (`SERVICE_MANUAL_SIGN_IN`).
        self._manual_sign_in = manual_sign_in
        # The way back each service's sign-ins take where the server names
        # one (`SERVICE_SIGN_IN_REDIRECT`).
        self._redirects = redirects
        self._flows = flows

    def mode(self, definition: ConnectionDefinition) -> RedirectMode | None:
        """The way back the server names for the service where it can offer
        it, else the first the catalog allows that it can."""
        assert definition.auth.oauth is not None
        return sign_in_mode(
            definition.auth.oauth.redirect,
            self._redirects.get(definition.slug),
            self._public_url,
        )

    def app_in_review(self, slug: str) -> bool:
        """Whether the server's own app for the service awaits the vendor's
        review, so the vendor's consent page warns it is unverified."""
        return slug in self._apps_in_review

    @property
    def public_url(self) -> str | None:
        """Where Core's callback is, when this server knows its address."""
        return self._public_url

    @property
    def on_loopback(self) -> bool:
        """This server is at this computer's own address, as in local
        development: a web sign-in comes back to a loopback address, which a
        vendor takes without its admin's approval, as it does Console's."""
        return self._public_url is not None and http_on_loopback(self._public_url)

    def offers_manual(self, definition: ConnectionDefinition) -> bool:
        """Whether the dashboard offers a manual-step sign-in to the entry:
        where the entry has one, except on a loopback server, whose direct
        sign-in needs no admin either, unless the server always offers it."""
        oauth = definition.auth.oauth
        if oauth is None or not oauth.manual_sign_in:
            return False
        return self._manual_sign_in == "always" or not self.on_loopback

    def web_ready(self, definition: ConnectionDefinition) -> bool:
        """Whether a sign-in to `definition` can start and finish in the
        browser: GitHub's always returns to Core, and an OAuth entry's does
        where the entry lists Core's callback and this server has a public
        URL. That holds whichever way Console's sign-ins come back: the
        client is registered with Core's callback beside Console's listener,
        and a vendor that admits Core's callback only once its admin
        allow-lists it refuses the web sign-in at its own page until then."""
        if definition.adapter == "github":
            return True
        oauth = definition.auth.oauth
        return (
            oauth is not None
            and "core" in oauth.redirect
            and self._public_url is not None
            and (oauth.registration != "cimd" or is_https_url(self._public_url))
        )

    def authorize_url(self, service: str, state: str) -> str:
        """Core's own step in front of the vendor's, in core mode."""
        assert self._public_url is not None
        return (
            f"{self._public_url.rstrip('/')}/gateway/service-connections/"
            f"{service}/flows/authorize?" + urlencode({"state": state})
        )

    async def start(
        self,
        *,
        definition: ConnectionDefinition,
        tenant_id: str,
        user_id: str,
        state: str,
        port: int,
        completion_secret: str,
        owner_label: str,
        choices: dict[str, str],
        level: AccessLevel,
    ) -> ServiceFlow:
        """Start a sign-in at `level` (`connect_level`) with `choices`,
        already checked against the entry's (`OAuthClient.checked_choices`)."""
        mode = self.mode(definition)
        if mode is None:
            raise FlowError(
                f"{definition.name} can return a sign-in only to Switch's public "
                "address, and none is set (GATEWAY_PUBLIC_URL)."
            )
        assert definition.auth.oauth is not None
        ports = definition.auth.oauth.loopback_ports
        if mode == "loopback" and ports is not None and port not in ports:
            raise FlowError(
                f"{definition.name} takes a sign-in back only on port "
                f"{', '.join(str(p) for p in ports)} of this computer. Close "
                "whatever is using them, and connect again."
            )
        return await self._start(
            definition=definition,
            tenant_id=tenant_id,
            user_id=user_id,
            state=state,
            mode=mode,
            port=port,
            completion_secret=completion_secret,
            owner_label=owner_label,
            choices=choices,
            level=level,
            marks={},
        )

    async def start_web(
        self,
        *,
        definition: ConnectionDefinition,
        tenant_id: str,
        user_id: str,
        owner_label: str,
        choices: dict[str, str],
        level: AccessLevel,
    ) -> ServiceFlow:
        """A flow the gateway starts, which finishes at Core's callback, at
        `level` (`connect_level`) and with
        `choices` already checked against the entry's
        (`OAuthClient.checked_choices`)."""
        if not self.web_ready(definition):
            raise FlowError(
                f"{definition.name} can't be connected from the web here. "
                "Connect it from Switch Console."
            )
        return await self._start(
            definition=definition,
            tenant_id=tenant_id,
            user_id=user_id,
            state=secrets.token_urlsafe(32),
            mode="core",
            port=NO_LISTENER,
            completion_secret=secrets.token_urlsafe(32),
            owner_label=owner_label,
            choices=choices,
            level=level,
            marks=RETURNS_TO_WEB,
        )

    async def start_paste(
        self,
        *,
        definition: ConnectionDefinition,
        tenant_id: str,
        user_id: str,
        owner_label: str,
        choices: dict[str, str],
        level: AccessLevel,
    ) -> ServiceFlow:
        """A flow the gateway starts, at `level` (`connect_level`), that comes
        back to the loopback address,
        which a vendor takes without its admin's approval. Nothing listens
        there: the person copies the address the browser lands on and pastes
        it back (`finish_paste`). Only for an entry that offers it
        (`OAuthClient.manual_sign_in`), with `choices` already checked."""
        oauth = definition.auth.oauth
        if oauth is None or not self.offers_manual(definition):
            raise FlowError(
                f"{definition.name} has no manual sign-in step on this server. "
                "Connect it directly or from Switch Console."
            )
        # Console listens on the first free port of the list, so this takes
        # the last.
        port = PASTE_PORT if oauth.loopback_ports is None else oauth.loopback_ports[-1]
        return await self._start(
            definition=definition,
            tenant_id=tenant_id,
            user_id=user_id,
            state=secrets.token_urlsafe(32),
            mode="loopback",
            port=port,
            completion_secret=secrets.token_urlsafe(32),
            owner_label=owner_label,
            choices=choices,
            level=level,
            marks=RETURNS_BY_PASTE,
        )

    def pasted_again(self, flow: ServiceFlow, address: str) -> bool:
        """The address of a manual sign-in that has already connected,
        pasted a second time (a double click, or a reload before the answer
        arrived): nothing more to do."""
        if not flow.by_paste or flow.status != "connected":
            return False
        params = pasted_params(address)
        return params is not None and params.get("state") == flow.state

    async def finish_paste(
        self,
        flow: ServiceFlow,
        *,
        address: str,
        adapter: OAuthAdapter,
        discard: Callable[[SignIn], Awaitable[str | None]],
    ) -> Exchange:
        """The person pasted the address the vendor sent their browser to:
        Core takes the code from it and exchanges it, as for Console's. The
        caller has checked the flow is theirs. The address must name this
        flow's state, so one from another sign-in is refused; a vendor's
        refusal in it fails the flow with what it said. An address that isn't
        right leaves the flow for another paste; anything else ends it
        (`PasteEndedError`), and the person starts again.

        Nothing ties the address to the browser that approved at the vendor:
        whoever pastes it finishes the sign-in, for the account that approved.
        Someone could start one, send its vendor page to another person, and
        talk them into sending the address back. The dialog says never to
        send it to anyone; Switch Console's loopback sign-in shares the same
        exposure."""
        if not flow.by_paste or flow.status != "authorizing":
            raise PasteEndedError(PASTE_ENDED)
        params = pasted_params(address)
        if params is None:
            raise FlowError(
                f"That isn't the address {flow.name} sent you to. Copy the one "
                "starting 127.0.0.1 from the tab that wouldn't load."
            )
        state = params.get("state")
        if state is not None and state != flow.state:
            raise FlowError(NOT_THIS_SIGN_IN)
        code = params.get("code", "")
        if not code:
            if not params.get("error"):
                raise FlowError(NOT_THIS_SIGN_IN)
            # A vendor may send its refusal without the state.
            refusal = vendor_refusal(
                flow.name, params["error"], params.get("error_description")
            )
            await self._fail(flow.stored, expect=("authorizing",), error=refusal)
            raise PasteEndedError(refusal)
        if state is None:
            raise FlowError(NOT_THIS_SIGN_IN)
        if len(code) > MAX_CODE_LENGTH:
            raise FlowError(WEB_INTERRUPTED)
        checking = await self._flows.advance(
            flow.stored, expect=("authorizing",), to="checking", changes={}
        )
        if checking is None:
            raise PasteEndedError(PASTE_ENDED)
        try:
            return await self._exchange(flow, checking, code, adapter, discard)
        except ServiceUnavailableError:
            raise
        except FlowError as error:
            # The exchange failed the flow with why.
            raise PasteEndedError(str(error)) from None

    async def _start(
        self,
        *,
        definition: ConnectionDefinition,
        tenant_id: str,
        user_id: str,
        state: str,
        mode: RedirectMode,
        port: int,
        completion_secret: str,
        owner_label: str,
        choices: dict[str, str],
        level: AccessLevel,
        marks: dict[str, str],
    ) -> ServiceFlow:
        access = definition.access
        assert access is not None
        consent = connect_level(definition, level)
        asked = access.write if consent == "write" else access.read
        assert asked is not None and asked.scopes is not None
        try:
            stored = await self._flows.start(
                kind=KIND,
                service=definition.slug,
                tenant_id=tenant_id,
                user_id=user_id,
                state=state,
                mode=mode,
                port=port,
                redirect_uri=(
                    loopback_redirect(port)
                    if mode == "loopback"
                    else core_callback(self._public_url or "", app_owner(definition))
                ),
                owner_label=owner_label,
                details={
                    "name": definition.name,
                    "callback_service": app_owner(definition),
                    "unscoped": access.unscoped,
                    "consent": consent,
                    "scopes": list(asked.scopes),
                    # None where the entry offers no read level: a sign-in
                    # short of the write scopes is then refused.
                    "read_scopes": (
                        None if access.read is None else access.read.answered_scopes
                    ),
                    "write_scopes": asked.answered_scopes if consent == "write" else [],
                    # What only the write level asks for: a read sign-in that
                    # comes back with any of it is refused, as its token
                    # would let agents write.
                    "beyond_read": (
                        sorted(
                            set(access.write.answered_scopes)
                            - set(access.read.answered_scopes)
                        )
                        if consent == "read"
                        and access.read is not None
                        and access.write is not None
                        else []
                    ),
                    "consent_markers": (
                        None
                        if access.consent is None
                        else access.consent.model_dump(mode="json")
                    ),
                    "choices": choices,
                    "short_grant": (
                        None
                        if definition.auth.oauth is None
                        else definition.auth.oauth.short_grant
                    ),
                    **marks,
                },
                completion_secret=completion_secret,
            )
        except FlowUsedError:
            raise FlowError(
                "This sign-in has already been used. Connect again."
            ) from None
        except FlowsBusyError:
            raise FlowError(
                "Too many sign-ins are under way. Please try again shortly."
            ) from None
        return ServiceFlow(stored)

    async def flow(self, state: str) -> ServiceFlow:
        """The flow under `state`, for the browser's steps."""
        try:
            stored = await self._flows.find(state)
        except FlowGoneError:
            raise FlowError(INTERRUPTED) from None
        if stored.kind != KIND:
            raise FlowError(INTERRUPTED)
        return ServiceFlow(stored)

    async def owned(self, state: str, tenant_id: str, user_id: str) -> ServiceFlow:
        try:
            stored = await self._flows.get(state, tenant_id)
        except FlowGoneError:
            raise FlowError(INTERRUPTED) from None
        if stored.kind != KIND or stored.user_id != user_id:
            raise FlowError(INTERRUPTED)
        return ServiceFlow(stored)

    async def vendor_url(
        self, flow: ServiceFlow, adapter: OAuthAdapter
    ) -> tuple[str, str]:
        """Where the browser signs in at the vendor, and the nonce that marks
        the browser sent there; once per flow. The flow records the client it
        is sent through, so a code issued to one client is never exchanged
        with another. When the adapter or the vendor refuses, the flow fails
        with why, for Console to show: trying the same sign-in again cannot
        help. The `ServiceAdapterError` is raised on."""
        nonce = secrets.token_urlsafe(32)
        try:
            client_id = await adapter.client_id(flow.choices)
        except ServiceAdapterError as error:
            await self.refuse(flow.stored, str(error))
            raise
        taken = await self._flows.advance(
            flow.stored,
            expect=("pending",),
            to="authorizing",
            changes={
                "browser_nonce_hash": digest(nonce),
                "details": {**flow.stored.details, "client_id": client_id},
            },
        )
        if taken is None:
            raise FlowError("This sign-in has already been used. Connect again.")
        try:
            url = await adapter.authorization_url(
                redirect_uri=flow.stored.redirect_uri,
                state=flow.state,
                code_challenge=s256(flow.stored.verifier),
                scopes=list(flow.stored.details["scopes"]),
                choices=flow.choices,
            )
        except ServiceAdapterError as error:
            await self.refuse(taken, str(error))
            raise
        except BaseException:
            await self._flows.discard(flow.stored)
            raise
        return url, nonce

    async def deliver(
        self,
        flow: ServiceFlow,
        *,
        code: str,
        error: str,
        description: str | None,
        nonce: str,
    ) -> str:
        """The browser is back at Core's callback, in core mode: where it
        takes the code on to Console's listener. Once per flow. Back with the
        vendor's `error` instead, the flow fails with it and
        `SignInRefusedError` says why."""
        if flow.on_web:
            raise FlowError("The sign-in could not be verified.")
        await self._back_from_vendor(
            flow, code=code, error=error, description=description, nonce=nonce
        )
        taken = await self._flows.advance(
            flow.stored, expect=("authorizing",), to="delivered", changes={}
        )
        if taken is None:
            raise FlowError("The sign-in could not be verified.")
        return f"{loopback_redirect(flow.port)}?" + urlencode(
            {"code": code, "state": flow.state}
        )

    async def _back_from_vendor(
        self,
        flow: ServiceFlow,
        *,
        code: str,
        error: str,
        description: str | None,
        nonce: str,
    ) -> None:
        """The browser is back at Core's callback: it is the one that left
        through Core, and the vendor issued a code, or refused, which fails
        the flow with what it said (`SignInRefusedError`)."""
        if (
            flow.mode != "core"
            or flow.status != "authorizing"
            or len(code) > MAX_CODE_LENGTH
            or not flow.stored.holds_nonce(nonce)
        ):
            raise FlowError("The sign-in could not be verified.")
        if not code:
            refusal = vendor_refusal(flow.name, error, description)
            await self._fail(flow.stored, expect=("authorizing",), error=refusal)
            raise SignInRefusedError(refusal)

    async def finish_web(
        self,
        flow: ServiceFlow,
        *,
        code: str,
        error: str,
        description: str | None,
        nonce: str,
        adapter: OAuthAdapter,
        discard: Callable[[SignIn], Awaitable[str | None]],
    ) -> Exchange:
        """The browser is back at Core's callback with a flow the gateway
        started: Core exchanges the code there and then. The caller has
        checked whose session the browser carries. Every way it cannot go on
        fails the flow with why, for the page the browser returns to; as
        `complete`, a flow that can stays `checking` until the caller settles
        it."""
        unverified = f"{flow.name} sign-in could not be verified. Connect again."
        if not flow.on_web:
            raise FlowError(unverified)
        try:
            await self._back_from_vendor(
                flow, code=code, error=error, description=description, nonce=nonce
            )
        except SignInRefusedError:
            raise
        except FlowError:
            await self.refuse(flow.stored, unverified)
            raise FlowError(unverified) from None
        checking = await self._flows.advance(
            flow.stored, expect=("authorizing",), to="checking", changes={}
        )
        if checking is None:
            raise FlowError(unverified)
        return await self._exchange(flow, checking, code, adapter, discard)

    async def vendor_refused(
        self,
        flow: ServiceFlow,
        *,
        completion_secret: str,
        error: str,
        description: str | None,
    ) -> None:
        """Console's listener was sent the vendor's refusal rather than a
        code, in loopback mode, and hands it on with its secret: the flow
        fails with what the vendor said. Once per flow."""
        if (
            not flow.stored.holds_secret(completion_secret)
            or flow.mode != "loopback"
            or flow.status != "authorizing"
        ):
            raise FlowError(
                f"{flow.name} sign-in could not be verified. Connect again."
            )
        failed = await self._fail(
            flow.stored,
            expect=("authorizing",),
            error=vendor_refusal(flow.name, error, description),
        )
        if failed is None:
            raise FlowError(
                f"{flow.name} sign-in could not be verified. Connect again."
            )

    async def complete(
        self,
        flow: ServiceFlow,
        *,
        completion_secret: str,
        code: str,
        adapter: OAuthAdapter,
        discard: Callable[[SignIn], Awaitable[str | None]],
    ) -> Exchange:
        """Console hands back the code; Core exchanges it and reads the account.
        The flow stays `checking` until the caller writes the connection and
        settles it with `connected` or `failed`. When the account cannot be
        read, `discard` revokes the sign-in the vendor just issued, and returns
        a sentence for the person when it could not."""
        ready_for = "authorizing" if flow.mode == "loopback" else "delivered"
        refused = FlowError(
            f"{flow.name} sign-in could not be verified. Connect again."
        )
        if (
            flow.on_web
            or not flow.stored.holds_secret(completion_secret)
            or flow.status != ready_for
            or not code
            or len(code) > MAX_CODE_LENGTH
        ):
            raise refused
        checking = await self._flows.advance(
            flow.stored, expect=(ready_for,), to="checking", changes={}
        )
        if checking is None:
            raise refused
        return await self._exchange(flow, checking, code, adapter, discard)

    async def _exchange(
        self,
        flow: ServiceFlow,
        checking: StoredFlow,
        code: str,
        adapter: OAuthAdapter,
        discard: Callable[[SignIn], Awaitable[str | None]],
    ) -> Exchange:
        """Exchange a `checking` flow's code and read the account it signed
        in. A failure settles the flow with why; when the account cannot be
        read, `discard` revokes the sign-in the vendor just issued."""
        try:
            recorded = flow.stored.details.get("client_id")
            if recorded is not None and recorded != await adapter.client_id(
                flow.choices
            ):
                raise ServiceAdapterError(client_changed(flow.name))
            signed_in = await adapter.exchange_code(
                code=code,
                verifier=flow.stored.verifier,
                redirect_uri=flow.stored.redirect_uri,
                scopes=list(flow.stored.details["scopes"]),
                choices=flow.choices,
            )
        except ServiceAdapterError as error:
            raise await self._refused(flow, checking, error, None) from None
        except BaseException:
            await self.failed(checking, flow.interrupted)
            raise
        try:
            account = await adapter.identify_sign_in(signed_in, flow.choices)
        except ServiceAdapterError as error:
            try:
                note = await discard(signed_in)
            except Exception:
                logger.exception("%s unkept sign-in discard failed", flow.service)
                note = f"Switch could not check the sign-in {flow.name} just issued."
            except BaseException:
                await self.failed(checking, flow.interrupted)
                raise
            raise await self._refused(flow, checking, error, note) from None
        except BaseException:
            await self.failed(checking, flow.interrupted)
            raise
        return Exchange(
            flow=checking, signed_in=signed_in, account=account, choices=flow.choices
        )

    async def _refused(
        self,
        flow: ServiceFlow,
        checking: StoredFlow,
        error: ServiceAdapterError,
        note: str | None,
    ) -> Exception:
        """Mark the flow failed with why, and return the error to raise. An
        outage stays a `ServiceUnavailableError`: the code is spent, but a new
        sign-in can succeed, and the route answers 503."""
        if isinstance(error, ReauthorizationRequiredError):
            message = f"{flow.name} refused the sign-in. Connect again."
        else:
            message = str(error)
        if note is not None:
            message = f"{message} {note}"
        await self.failed(checking, message)
        if isinstance(error, ServiceUnavailableError):
            return ServiceUnavailableError(message)
        return FlowError(message)

    def consent(self, exchange: Exchange) -> AccessLevel:
        """What the person consented to, as the vendor granted it: by the
        entry's consent markers where it names them, else write where every
        write scope was granted and read where every read one was."""
        granted = set(exchange.signed_in.granted_scopes)
        details = exchange.flow.details
        if details.get("unscoped"):
            return "write"
        if granted & set(details.get("beyond_read", [])):
            raise FlowError(
                f"{details['name']} granted more than read access, which was asked "
                "for. Switch did not keep it, so agents can't write with it. "
                "Connect again."
            )
        markers = details.get("consent_markers")
        if markers is not None:
            if markers["write"] in granted:
                return "write"
            if markers["read"] in granted:
                return "read"
        else:
            write_scopes = set(details["write_scopes"])
            if write_scopes and write_scopes <= granted:
                return "write"
            read_scopes = details["read_scopes"]
            if read_scopes is not None and set(read_scopes) <= granted:
                return "read"
        need = "read" if details["read_scopes"] is not None else "connect"
        what = details.get("short_grant") or "allow what it asks for."
        raise FlowError(
            f"{details['name']} granted less than Switch needs to {need}. Connect "
            f"again and {what}"
        )

    async def connected(self, exchange: Exchange, warning: str | None) -> None:
        """The connection is written: the outcome stays on the flow, without
        the token, for Console to read."""
        await self._flows.advance(
            exchange.flow,
            expect=("checking",),
            to="connected",
            changes={"account_label": exchange.account.label, "warning": warning},
        )

    async def failed(self, flow: StoredFlow, error: str) -> None:
        await self._fail(flow, expect=("checking",), error=error)

    async def refuse(self, flow: StoredFlow, error: str) -> None:
        """The sign-in was refused before Core took a code: the flow fails
        with `error`, for Console to read at once, rather than wait to
        expire."""
        await self._fail(
            flow, expect=("pending", "authorizing", "delivered"), error=error
        )

    async def _fail(
        self, flow: StoredFlow, *, expect: tuple[str, ...], error: str
    ) -> StoredFlow | None:
        """Fail the flow with `error`, the sentence the person is shown, and
        log it: the flow is deleted once dismissed, and the log is then the
        only record of why a sign-in failed."""
        failed = await self._flows.advance(
            flow, expect=expect, to="failed", changes={"error": error}
        )
        if failed is not None:
            logger.warning(
                "%s sign-in failed: tenant=%s user=%s: %s",
                flow.service,
                flow.tenant_id,
                flow.user_id,
                error,
            )
        return failed

    async def discard(self, flow: ServiceFlow) -> None:
        await self._flows.discard(flow.stored)


def pasted_params(address: str) -> dict[str, str] | None:
    """The query of an address pasted back from a loopback sign-in, or None
    where it is not one: copied with or without its scheme, and with any
    spaces or line breaks a copy picked up.

    Some vendors (such as Canva) land on an HTTPS handoff page whose
    `redirectTo` query parameter holds the URL-encoded loopback callback; when
    the outer host is not loopback, unwrap a single `redirectTo` / `redirect_to`
    parameter if it points to `127.0.0.1` or `localhost`.
    """
    compact = "".join(address.split())
    if "://" not in compact:
        compact = "http://" + compact
    try:
        parts = urlsplit(compact)
    except ValueError:
        return None
    if not parts.query:
        return None
    if parts.hostname not in ("127.0.0.1", "localhost"):
        outer = parse_qs(parts.query)
        nested = outer.get("redirectTo") or outer.get("redirect_to")
        if not nested:
            return None
        try:
            parts = urlsplit(nested[-1])
        except ValueError:
            return None
        if parts.hostname not in ("127.0.0.1", "localhost") or not parts.query:
            return None
    return {key: values[-1] for key, values in parse_qs(parts.query).items()}
