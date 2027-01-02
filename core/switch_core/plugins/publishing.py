"""An agent publishing a package of a plug-in Switch hosts.

An agent builds a plug-in's web app where it runs and uploads it as a
version, a draft of its owner's: nothing live changes until a workspace admin
makes the version live (their own agent asks with
`request_plugin_version_live`, approved in the room). Any owned agent may
start a plug-in under a slug nobody has used and add versions to one its
owner made; only a workspace admin's agent gives a package to anyone else's
(`PluginPackages.require_maker`, the rule a person's upload is held to). It
uploads from a shell, where it has no credential of Switch's, so it asks for
a publish pass first (`get_plugin_publish_pass`):

    pass    = "pp1." + b64url(payload) + "." + b64url(signature)
    payload = compact UTF-8 JSON:
              {"tenant", "slug", "owner", "agent", "agent_name", "exp"}
    signature = HMAC-SHA256(key = the server's key for publish passes,
                            message = "pp1." + b64url(payload))

base64url without padding; `exp` is Unix seconds, `PUBLISH_PASS_SECONDS`
after it was made. The key is derived from the server's keys
(`keys.Purpose.PLUGIN_PUBLISH_PASS`), so only Switch makes or checks one. A
pass is for one slug in one workspace: the package's `plugin.json` must
carry that slug.

The routes are on the public side of Switch, beside the kept stores:

- `GET  /plugins/v1/packages/publish.py`: the script an agent publishes with
  (`publish_plugin.py`, beside this module), open.
- `POST /plugins/v1/packages[?note=]`: `Authorization: Bearer <publish pass>`
  and the package's zip as the body. Kept as the slug's next version
  (`PluginPackages.publish`), published by the agent. Answers 201 `{"slug",
  "version", "files", "bytes", "preview_url"}`; a refusal is `{"detail":
  "<sentence>"}`.
"""

from __future__ import annotations

import binascii
import hashlib
import hmac
import json
import time
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, Response

from switch_core.body_limit import PLUGIN_PUBLISH_ROUTE
from switch_core.db.models import Agent, User
from switch_core.db.session_scope import tenant_session
from switch_core.keys import Purpose
from switch_core.plugins.manifest import PluginError
from switch_core.plugins.packages import Publisher
from switch_core.plugins.passes import b64url, unb64url
from switch_core.plugins.relay import address_on_switch

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

    from switch_core.db.stores.user_store import UserStore
    from switch_core.keys import Keyring
    from switch_core.plugins.packages import PluginPackages

PUBLISH_SCRIPT = Path(__file__).resolve().parent / "publish_plugin.py"
PUBLISH_PASS_VERSION = "pp1"
PUBLISH_PASS_SECONDS = 300
_HEADERS = {"X-Content-Type-Options": "nosniff", "Cache-Control": "no-store"}


class PublishPassInvalid(ValueError):
    """A publish pass that is malformed, not signed by this server, or
    expired."""


@dataclass(frozen=True)
class PublishClaims:
    tenant: str
    slug: str
    # The person the agent publishes for: the draft is theirs.
    owner: str
    agent: str
    agent_name: str
    exp: int


def _signature(key: bytes, signed: str) -> bytes:
    return hmac.new(key, signed.encode("ascii"), hashlib.sha256).digest()


def sign_publish_pass(keyring: Keyring, claims: PublishClaims) -> str:
    payload = json.dumps(
        asdict(claims), separators=(",", ":"), ensure_ascii=False
    ).encode()
    signed = f"{PUBLISH_PASS_VERSION}.{b64url(payload)}"
    key = keyring.derive(Purpose.PLUGIN_PUBLISH_PASS)
    return f"{signed}.{b64url(_signature(key, signed))}"


def verify_publish_pass(keyring: Keyring, token: str, now: int) -> PublishClaims:
    """The claims of `token`, when this server signed it and it has not
    expired at `now`. Raises `PublishPassInvalid` otherwise."""
    parts = token.split(".")
    if len(parts) != 3 or parts[0] != PUBLISH_PASS_VERSION:
        raise PublishPassInvalid(
            "That is not a publish pass: ask get_plugin_publish_pass for one."
        )
    signed = f"{parts[0]}.{parts[1]}"
    try:
        signature = unb64url(parts[2])
        payload = json.loads(unb64url(parts[1]))
    except (binascii.Error, ValueError) as error:
        raise PublishPassInvalid("The publish pass is not base64url JSON.") from error
    if not any(
        hmac.compare_digest(signature, _signature(key, signed))
        for key in keyring.verification_keys(Purpose.PLUGIN_PUBLISH_PASS)
    ):
        raise PublishPassInvalid("The publish pass is not one this Switch signed.")
    try:
        claims = PublishClaims(**payload)
    except TypeError as error:
        raise PublishPassInvalid(
            "The publish pass does not carry its claims."
        ) from error
    if not isinstance(claims.exp, int) or claims.exp <= now:
        raise PublishPassInvalid(
            "The publish pass has expired: ask get_plugin_publish_pass for a new one."
        )
    return claims


def publish_url(switch_url: str, https_hosts: frozenset[str]) -> str:
    """Where an agent that reached Switch at `switch_url` publishes a
    package."""
    return f"{address_on_switch(switch_url, https_hosts)}{PLUGIN_PUBLISH_ROUTE}"


def _bearer(request: Request) -> str | None:
    value = request.headers.get("authorization", "")
    scheme, _, token = value.partition(" ")
    return token.strip() if scheme.lower() == "bearer" and token.strip() else None


def _refusal(status: int, message: str) -> JSONResponse:
    return JSONResponse(
        status_code=status, content={"detail": message}, headers=_HEADERS
    )


def create_package_publish_router(
    packages: PluginPackages,
    session_factory: async_sessionmaker[AsyncSession],
    *,
    keyring: Keyring,
    user_store: UserStore,
) -> APIRouter:
    """The routes an agent publishes a hosted plug-in's package through, on
    the public side of Switch."""
    router = APIRouter()

    @router.get(PLUGIN_PUBLISH_ROUTE + "/publish.py", include_in_schema=False)
    async def publish_script() -> Response:
        return Response(
            content=PUBLISH_SCRIPT.read_bytes(),
            media_type="text/x-python; charset=utf-8",
            headers=_HEADERS,
        )

    @router.post(PLUGIN_PUBLISH_ROUTE, include_in_schema=False)
    async def publish_package(request: Request) -> Response:
        token = _bearer(request)
        if token is None:
            return _refusal(
                401,
                "Send the pass from get_plugin_publish_pass as "
                "`Authorization: Bearer <pass>`.",
            )
        try:
            claims = verify_publish_pass(keyring, token, int(time.time()))
        except PublishPassInvalid as error:
            return _refusal(401, str(error))
        body = await request.body()
        async with tenant_session(session_factory, claims.tenant) as session:
            agent = await session.get(Agent, claims.agent)
            owner = await session.get(User, claims.owner)
            if (
                agent is None
                or owner is None
                or agent.owner_id != owner.id
                or agent.suspended_at is not None
            ):
                return _refusal(
                    403,
                    "The publish pass no longer stands: the agent it was made "
                    "for is gone, suspended or has another owner.",
                )
            try:
                version = await packages.publish(
                    session,
                    body,
                    note=request.query_params.get("note", ""),
                    publisher=Publisher(
                        kind="agent", id=claims.agent, name=claims.agent_name
                    ),
                )
            except PluginError as error:
                return _refusal(error.status, error.message)
            if version.slug != claims.slug:
                await packages.cleanup_uncommitted_source(version)
                return _refusal(
                    403,
                    f"The package's plugin.json is plug-in {version.slug!r}, and "
                    f"the publish pass is for {claims.slug!r}: nothing was kept. "
                    "Ask get_plugin_publish_pass for the plug-in the package is.",
                )
            if not await user_store.administers(session, owner):
                try:
                    await packages.require_maker(session, version, owner.id)
                except PluginError as error:
                    await packages.cleanup_uncommitted_source(version)
                    return _refusal(error.status, f"{error.message} Nothing was kept.")
            answer = {
                "slug": version.slug,
                "version": version.version,
                "files": version.files,
                "bytes": version.bytes,
                "has_source": version.has_source,
                "preview_url": packages.preview_url(version),
            }
            await session.commit()
        return JSONResponse(status_code=201, content=answer, headers=_HEADERS)

    return router
