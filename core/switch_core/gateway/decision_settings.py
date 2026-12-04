"""A workspace's decision service for auto-route — that workspace's admins only.

Tenant-scoped, unlike Switch Trust's settings (`gateway/trust_settings.py`):
every route is gated by `require_tenant_admin` and reads or writes the row of
the workspace the request is bound to, never another's.

The model behind auto-route is the operator's choice (the server's decision
service, `decision/settings.py`), so a workspace saves only:

- `server_default`: the server's decision service, with an optional
  confidence threshold;
- `endpoint`: its own decision service and key, on a self-hosted server
  only. With the `switch_cloud` flag on it is refused (`endpoint_not_allowed`)
  and the response says it is not allowed (`endpoint_allowed`).

Any other backend, a model name included, is refused with
`backend_not_offered`. The key is never returned. How the server's service
names its default comes from its `/health` (`decision/server_info.py`).

Mounted only with the `decision_routing` flag on (`gateway/app.py`): on a
server without auto-route there is no decision service to set or test.
"""

from __future__ import annotations

import logging
from typing import Annotated, NoReturn, cast

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from sqlalchemy.ext.asyncio import AsyncSession

from switch_core.config import SwitchConfig
from switch_core.db.models import DecisionSettings, User, require_tenant_id
from switch_core.db.stores.decision_settings_store import DecisionSettingsStore
from switch_core.decision.client import DynamicDecisionClient
from switch_core.decision.server_info import ServerDefaultInfo
from switch_core.decision.settings import (
    CHOICES,
    DecisionAvailability,
    availability,
    resolve,
)
from switch_core.gateway.auth import require_tenant_admin
from switch_core.gateway.dependencies import get_config, get_session
from switch_core.gateway.schemas import (
    DecisionServerDefault,
    DecisionSettingsResponse,
    DecisionSettingsTestRequest,
    DecisionSettingsUpdateRequest,
    DecisionTestError,
    DecisionTestResponse,
    TestErrorCode,
)
from switch_core.keys import UndecryptableError
from switch_core.outbound import OutboundPolicy, OutboundURLRefused

router = APIRouter()

logger = logging.getLogger(__name__)

_STORE = DecisionSettingsStore()

BACKEND_NOT_OFFERED = "backend_not_offered"
ENDPOINT_NOT_ALLOWED = "endpoint_not_allowed"

_NOT_OFFERED_MESSAGE = (
    "The model behind auto-route is chosen by whoever runs Switch, in the "
    "server's decision service, so a workspace can't pick one. Save "
    '"server_default" to use it, or "endpoint" for the workspace\'s own '
    "decision service on a self-hosted server."
)
_NOT_ALLOWED_MESSAGE = (
    "This server doesn't let a workspace use its own decision endpoint: every "
    "workspace uses the server's decision service."
)


def get_decision_client(request: Request) -> DynamicDecisionClient:
    """The process's decision client (`decision/setup.py`)."""
    client: DynamicDecisionClient = request.app.state.decision_client
    return client


def _refuse(code: str, message: str) -> NoReturn:
    raise HTTPException(status_code=422, detail={"code": code, "message": message})


def _refuse_unoffered(backend: str, checks: DecisionAvailability) -> None:
    """Refuse a backend a workspace may not save: anything but the server
    default and, where the server allows it, the workspace's own endpoint."""
    if backend not in CHOICES:
        _refuse(BACKEND_NOT_OFFERED, _NOT_OFFERED_MESSAGE)
    if backend == "endpoint" and not checks.server.endpoint_allowed:
        _refuse(ENDPOINT_NOT_ALLOWED, _NOT_ALLOWED_MESSAGE)


def _response(
    row: DecisionSettings | None,
    checks: DecisionAvailability,
    info: ServerDefaultInfo,
) -> DecisionSettingsResponse:
    resolved = resolve(row, checks.server)
    applies = availability(checks.enabled, resolved)
    own_endpoint = resolved.source == "workspace" and resolved.backend == "endpoint"
    return DecisionSettingsResponse(
        backend="endpoint" if own_endpoint else "server_default",
        endpoint=resolved.endpoint if own_endpoint else None,
        has_key=own_endpoint and resolved.api_key_encrypted is not None,
        threshold=resolved.threshold,
        endpoint_allowed=checks.server.endpoint_allowed,
        server_default=DecisionServerDefault(label=info.label, model=info.model),
        available=applies.available,
        reason=applies.reason,
    )


async def _refuse_unreachable(endpoint: str, policy: OutboundPolicy) -> None:
    """Refuse an endpoint the server would never connect to on the
    workspace's behalf: link-local and metadata addresses always, and private
    ones unless the operator lists them."""
    try:
        await policy.check_url(endpoint)
    except OutboundURLRefused as refused:
        raise HTTPException(
            status_code=422,
            detail=f"{refused} A workspace's decision endpoint must be a public "
            "address, or a private host whoever runs Switch lists in "
            "OUTBOUND_ALLOWED_PRIVATE_HOSTS.",
        ) from refused


_ENDPOINT_MOVED = (
    "The endpoint changed, so the stored key isn't sent to it. Enter the new "
    "endpoint's key, or remove the stored key to call it without one."
)


def _kept_key(
    req: DecisionSettingsUpdateRequest, existing: DecisionSettings | None
) -> str | None:
    """The stored key a request leaves in place: only for the same endpoint,
    so a token is never sent to a URL other than the one it was saved for."""
    if (
        req.clear_api_key
        or req.backend != "endpoint"
        or existing is None
        or existing.backend != "endpoint"
        or existing.endpoint != req.endpoint
    ):
        return None
    return existing.api_key_encrypted


def _endpoint_moved(
    req: DecisionSettingsUpdateRequest, existing: DecisionSettings | None
) -> bool:
    """Whether a request moves the saved endpoint to another URL without saying
    what becomes of its key: neither a new key nor `clear_api_key`. Taken
    silently as "no key", it would look as if the key had been kept."""
    return (
        req.backend == "endpoint"
        and req.api_key is None
        and not req.clear_api_key
        and existing is not None
        and existing.backend == "endpoint"
        and existing.api_key_encrypted is not None
        and existing.endpoint != req.endpoint
    )


@router.get("/decision-settings")
async def get_decision_settings(
    session: Annotated[AsyncSession, Depends(get_session)],
    client: Annotated[DynamicDecisionClient, Depends(get_decision_client)],
    _admin: Annotated[User, Depends(require_tenant_admin)],
) -> DecisionSettingsResponse:
    row = await _STORE.get(session, require_tenant_id())
    # Not held across the read of the decision service's health.
    await session.commit()
    info = await client.server_info.read()
    return _response(row, client.availability, info)


@router.put("/decision-settings")
async def update_decision_settings(
    req: DecisionSettingsUpdateRequest,
    session: Annotated[AsyncSession, Depends(get_session)],
    config: Annotated[SwitchConfig, Depends(get_config)],
    client: Annotated[DynamicDecisionClient, Depends(get_decision_client)],
    _admin: Annotated[User, Depends(require_tenant_admin)],
) -> DecisionSettingsResponse:
    _refuse_unoffered(req.backend, client.availability)
    if req.backend == "endpoint":
        assert req.endpoint is not None
        await _refuse_unreachable(req.endpoint, client.outbound_policy)
    info = await client.server_info.read()
    tenant_id = require_tenant_id()
    existing = await _STORE.get_for_update(session, tenant_id)
    if _endpoint_moved(req, existing):
        raise HTTPException(status_code=422, detail=_ENDPOINT_MOVED)
    api_key_encrypted: str | None = None
    if req.backend == "endpoint":
        api_key_encrypted = (
            config.keyring.encrypt(req.api_key)
            if req.api_key is not None
            else _kept_key(req, existing)
        )
    saved = await _STORE.save(
        session,
        tenant_id,
        backend="endpoint" if req.backend == "endpoint" else None,
        endpoint=req.endpoint if req.backend == "endpoint" else None,
        api_key_encrypted=api_key_encrypted,
        threshold=req.threshold,
    )
    await session.commit()
    client.forget(tenant_id)
    return _response(saved, client.availability, info)


@router.delete("/decision-settings", status_code=204)
async def delete_decision_settings(
    session: Annotated[AsyncSession, Depends(get_session)],
    client: Annotated[DynamicDecisionClient, Depends(get_decision_client)],
    _admin: Annotated[User, Depends(require_tenant_admin)],
) -> Response:
    """Back to the server's decision service, with no threshold, endpoint or
    key of the workspace's."""
    tenant_id = require_tenant_id()
    await _STORE.clear(session, tenant_id)
    await session.commit()
    client.forget(tenant_id)
    return Response(status_code=204)


def _test_failed(
    backend: str, code: TestErrorCode, message: str
) -> DecisionTestResponse:
    return DecisionTestResponse(
        ok=False,
        agent=None,
        model_choice=None,
        confidence=None,
        latency_ms=None,
        backend=backend,
        error=DecisionTestError(code=code, message=message),
    )


@router.post("/decision-settings/test")
async def test_decision_settings(
    req: DecisionSettingsTestRequest,
    session: Annotated[AsyncSession, Depends(get_session)],
    config: Annotated[SwitchConfig, Depends(get_config)],
    client: Annotated[DynamicDecisionClient, Depends(get_decision_client)],
    _admin: Annotated[User, Depends(require_tenant_admin)],
) -> DecisionTestResponse:
    """Run the sample decision against the values entered, saved or not; an
    omitted key means the stored one, used only for the endpoint it was saved
    for. `backend: "default"` (or `server_default`) tests the server's
    decision service, with the server's own endpoint and key and never the
    workspace's. Nothing is
    saved, and no room's data is sent."""
    if req.backend not in ("default", "server_default"):
        _refuse_unoffered(req.backend, client.availability)
    if req.backend == "endpoint":
        assert req.endpoint is not None
        await _refuse_unreachable(req.endpoint, client.outbound_policy)
    existing = await _STORE.get(session, require_tenant_id())
    # Not held across the call to the decision service.
    await session.commit()
    if _endpoint_moved(req, existing):
        return _test_failed(req.backend, "not_configured", _ENDPOINT_MOVED)
    api_key = req.api_key
    if api_key is None and req.backend == "endpoint":
        stored = _kept_key(req, existing)
        if stored is not None:
            try:
                api_key = config.keyring.decrypt(stored)
            except UndecryptableError:
                return _test_failed(
                    req.backend,
                    "not_configured",
                    "The stored key can't be decrypted here; enter it again.",
                )
    outcome = await client.test(
        backend="endpoint" if req.backend == "endpoint" else "default",
        endpoint=req.endpoint if req.backend == "endpoint" else None,
        api_key=api_key if req.backend == "endpoint" else None,
        threshold=req.threshold,
    )
    return DecisionTestResponse(
        ok=outcome.ok,
        agent=outcome.agent,
        model_choice=outcome.model_choice,
        confidence=outcome.confidence,
        latency_ms=outcome.latency_ms,
        backend=outcome.backend,
        error=(
            DecisionTestError(
                code=cast("TestErrorCode", outcome.error_code),
                message=outcome.error_message or "",
            )
            if outcome.error_code is not None
            else None
        ),
    )
