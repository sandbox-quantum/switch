"""A box proves at enrollment that it is its machine's own pod.

A one-time code alone enrolls no box: the box sends its pod's projected
service-account token, which Core checks against the cluster issuer's keys
(a key made here, behind a JWKS served from memory), the namespace Core
recorded for the machine, and the pod Core allows (`box_pod_may_enroll`).
Only a verified box takes over its machine's agents. Against Postgres, with
real agent management."""

from __future__ import annotations

import logging
import time
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from jwt import PyJWKClient
from jwt.algorithms import RSAAlgorithm
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core.db.audit import ServerAuditAction, record_server_audit_event
from switch_core.db.models import AgentDefinition, User, require_tenant_id
from switch_core.db.session_scope import tenant_session
from switch_core.management.box_identity import (
    AUDIENCE,
    POD_NAME,
    BoxIdentity,
    BoxIdentityRefused,
)
from switch_core.observability.catalogue import HOSTED_MACHINE_EVENTS
from switch_core.observability.metrics import MetricsRegistry
from switch_core.providers.hosted import HostedControllerSettings
from switch_core.visibility.dependencies import set_process_keyed_id_key
from tests.switch_core.gateway.test_box_missing import KEY, _app, _missing
from tests.switch_core.gateway.test_box_ready_both_orders import Box, _running
from tests.switch_core.gateway.test_cloud_controller_machines import (
    _metric_points,
    _prepare,
    hosted_metrics,  # noqa: F401  (fixture)
)
from tests.switch_core.gateway.test_machine_revival import _claim
from tests.switch_core.management.harness import (
    Harness,
    add_member,
    bearer,
    build_harness,
    place_agent,
    platform,
)

ISSUER = "https://issuer.example.test"
KID = "test-key"
_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
_OTHER_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)


class _Jwks(PyJWKClient):
    """The issuer's keys, from memory: no network."""

    def __init__(self) -> None:
        super().__init__(f"{ISSUER}/jwks")

    def fetch_data(self) -> Any:
        jwk = RSAAlgorithm.to_jwk(_KEY.public_key(), as_dict=True)
        return {"keys": [{**jwk, "kid": KID, "use": "sig", "alg": "RS256"}]}


def _identity(required_after: datetime | None) -> BoxIdentity:
    return BoxIdentity(
        issuer=ISSUER, required_after=required_after, keys_for=lambda _issuer: _Jwks()
    )


def _token(
    namespace: str,
    pod_uid: str,
    *,
    issued_at: int | None = None,
    lifetime: int = 600,
    audience: str = AUDIENCE,
    issuer: str = ISSUER,
    key: Any = _KEY,
    pod_name: str = POD_NAME,
) -> str:
    """A projected service-account token as the cluster issues one. Issued
    a second ahead by default, so it is newer than anything Core just wrote."""
    iat = int(time.time()) + 1 if issued_at is None else issued_at
    return jwt.encode(
        {
            "iss": issuer,
            "aud": [audience],
            "sub": f"system:serviceaccount:{namespace}:box",
            "iat": iat,
            "nbf": iat,
            "exp": iat + lifetime,
            "kubernetes.io": {
                "namespace": namespace,
                "pod": {"name": pod_name, "uid": pod_uid},
                "serviceaccount": {"name": "box", "uid": "service-account-uid"},
            },
        },
        key,
        algorithm="RS256",
        headers={"kid": KID},
    )


@pytest.fixture
def harness(session_factory: async_sessionmaker[AsyncSession]) -> Harness:
    """Proof required."""
    return build_harness(session_factory, box_identity=_identity(None))


@pytest.fixture
def moving_over(session_factory: async_sessionmaker[AsyncSession]) -> Harness:
    """Proof not required until tomorrow."""
    return build_harness(
        session_factory,
        box_identity=_identity(datetime.now(UTC) + timedelta(days=1)),
    )


@pytest.fixture(autouse=True)
def keyed_id_key() -> Iterator[None]:
    set_process_keyed_id_key(KEY)
    yield
    set_process_keyed_id_key(None)


async def _made(harness: Harness, machine_id: str) -> str:
    """A provision for the machine that claimed a namespace and finished, as
    Core records one; returns the namespace."""
    namespace = f"agents-box-k1-{machine_id.replace('-', '')[:16]}"
    async with harness.session_factory() as session:
        request = await record_server_audit_event(
            session,
            actor_user_id=None,
            action=ServerAuditAction.HOSTED_BOX_PROVISION,
            target_type="box",
            target_id=namespace,
            details={
                "phase": "requested",
                "by": "core",
                "machine_id": machine_id,
                "user": "u",
                "size": None,
            },
        )
        for details in (
            {"phase": "progress", "step": "claimed", "namespace": namespace},
            {"phase": "result", "result": "done", "machine_id": machine_id},
        ):
            await record_server_audit_event(
                session,
                actor_user_id=None,
                action=ServerAuditAction.HOSTED_BOX_PROVISION,
                target_type="box",
                target_id=namespace,
                details={**details, "linked_to": request.id},
            )
        await session.commit()
    return namespace


async def _enroll(
    client: httpx.AsyncClient, code: str, proof: str | None
) -> httpx.Response:
    return await client.post(
        "/v1/management/controllers/enroll",
        json={
            "proof": {
                "kind": "enrollment_code",
                "code": code,
                **({} if proof is None else {"box_identity": proof}),
            },
            "controller": {
                "kind": "daemon",
                "name": "box",
                "platform": platform(),
                "version": "0.1.1",
            },
        },
    )


async def _code(hosted: httpx.AsyncClient, machine_id: str) -> str:
    [entry] = (await _prepare(hosted, machine_id))["controllers"]
    assert entry["enrollment_code"] is not None
    return str(entry["enrollment_code"])


async def _box(
    harness: Harness,
    owner: User,
    hosted: httpx.AsyncClient,
    client: httpx.AsyncClient,
    proof: str | None,
) -> tuple[Box, str]:
    """A box enrolled with `proof` (a function of the namespace), its
    controller reporting, and the box's namespace."""
    machine = await _claim(harness.session_factory, owner, backend="box")
    namespace = await _made(harness, machine.id)
    code = await _code(hosted, machine.id)
    enrolled = await _enroll(
        client, code, None if proof is None else _token(namespace, proof)
    )
    assert enrolled.status_code == 201, enrolled.text
    return await _as_box(
        harness, owner, hosted, client, machine.id, enrolled
    ), namespace


async def _as_box(
    harness: Harness,
    owner: User,
    hosted: httpx.AsyncClient,
    client: httpx.AsyncClient,
    machine_id: str,
    enrolled: httpx.Response,
) -> Box:
    token = await client.post(
        f"/v1/management/controllers/{enrolled.json()['controller_id']}/token",
        json={"credential": enrolled.json()["credential"]},
    )
    assert token.status_code == 200, token.text
    return Box(
        machine_id=machine_id,
        controller=SimpleNamespace(
            controller_id=enrolled.json()["controller_id"],
            credential=enrolled.json()["credential"],
            access_token=token.json()["access_token"],
            owner=owner,
            harness=harness,
            headers=bearer(token.json()["access_token"]),
        ),
        hosted=hosted,
        client=client,
    )


async def _placed_on(harness: Harness, agent_id: str) -> str | None:
    async with tenant_session(harness.session_factory, require_tenant_id()) as session:
        return await session.scalar(
            select(AgentDefinition.controller_id).where(
                AgentDefinition.agent_id == agent_id
            )
        )


async def _revoke(harness: Harness, box: Box) -> None:
    """The box's controller revoked by anything but a missing box (an owner,
    a pause): the machine's row and pod stay."""
    async with tenant_session(harness.session_factory, require_tenant_id()) as session:
        await harness.management.service.revoke_machine_controller(
            session, require_tenant_id(), box.controller.controller_id
        )
        await session.commit()


def _refused(response: httpx.Response) -> None:
    assert response.status_code == 401, response.text
    assert response.json()["error"]["code"] == "enrollment_code_invalid"


def _enrollment_events(registry: MetricsRegistry, reason: str) -> float:
    """Counted since the last read."""
    return sum(
        value
        for attributes, value in _metric_points(registry, HOSTED_MACHINE_EVENTS.name)
        if attributes.get("event") == "enrollment"
        and attributes.get("reason") == reason
    )


# ── a verified box ──


@pytest.mark.usefixtures("hosted_v2_on")
async def test_a_box_that_went_missing_comes_back_only_as_its_new_pod(
    harness: Harness,
) -> None:
    """The box_missing path: its controllers revoked and a new code minted.
    The missing pod's token (issued before the revoke) is refused; the new
    pod's enrolls and takes over the machine's agents."""
    owner = await add_member(harness.session_factory, "ada")
    async with _app(harness, owner) as hosted, harness.client() as client:
        old_token_at = int(time.time()) - 60
        box, namespace = await _box(harness, owner, hosted, client, "pod-a")
        agent_id = await place_agent(client, box.controller, name="helper")  # type: ignore[arg-type]
        await _running(box)
        assert (await _missing(box)).status_code == 200
        code = await _code(hosted, box.machine_id)

        _refused(
            await _enroll(
                client, code, _token(namespace, "pod-a", issued_at=old_token_at)
            )
        )
        assert await _placed_on(harness, agent_id) == box.controller.controller_id

        enrolled = await _enroll(client, code, _token(namespace, "pod-b"))
        assert enrolled.status_code == 201, enrolled.text
        assert await _placed_on(harness, agent_id) == enrolled.json()["controller_id"]


@pytest.mark.usefixtures("hosted_v2_on")
async def test_the_pod_that_enrolled_and_any_pod_since_may_enroll_again(
    harness: Harness,
    hosted_metrics: MetricsRegistry,  # noqa: F811
) -> None:
    """A controller revoked with its box still there: the pod that enrolled
    enrolls again, and so does a pod started since. A pod replaced before the
    last enrollment, whose token is still unexpired, never does. Each code
    minted to replace the controller is counted once."""
    owner = await add_member(harness.session_factory, "ada")
    async with _app(harness, owner) as hosted, harness.client() as client:
        replaced_at = int(time.time()) - 120
        box, namespace = await _box(harness, owner, hosted, client, "pod-a")
        await _revoke(harness, box)
        code = await _code(hosted, box.machine_id)
        assert await _code(hosted, box.machine_id) == code
        assert _enrollment_events(hosted_metrics, "replaces_controller") == 1

        _refused(
            await _enroll(
                client, code, _token(namespace, "pod-gone", issued_at=replaced_at)
            )
        )
        again = await _enroll(
            client, code, _token(namespace, "pod-a", issued_at=replaced_at)
        )
        assert again.status_code == 201, again.text

        box = await _as_box(harness, owner, hosted, client, box.machine_id, again)
        await _revoke(harness, box)
        code = await _code(hosted, box.machine_id)
        assert _enrollment_events(hosted_metrics, "replaces_controller") == 1
        _refused(
            await _enroll(
                client, code, _token(namespace, "pod-gone", issued_at=replaced_at)
            )
        )
        since = await _enroll(client, code, _token(namespace, "pod-c"))
        assert since.status_code == 201, since.text


# ── refused proofs ──


@pytest.mark.parametrize(
    "forged",
    [
        pytest.param(lambda ns: _token("agents-box-k1-0000000000000000", "pod-x"), id="another box's"),
        pytest.param(lambda ns: _token(ns, "pod-x", audience="https://kubernetes.default.svc"), id="the API's audience"),
        pytest.param(lambda ns: _token(ns, "pod-x", issued_at=int(time.time()) - 3600), id="expired"),
        pytest.param(lambda ns: _token(ns, "pod-x", issuer="https://other.example.test"), id="another issuer"),
        pytest.param(lambda ns: _token(ns, "pod-x", key=_OTHER_KEY), id="another key"),
        pytest.param(lambda ns: _token(ns, "pod-x", pod_name="migration-copy"), id="another pod"),
        pytest.param(lambda ns: _token(ns, "pod-x", lifetime=86400), id="long-lived"),
        pytest.param(lambda ns: "not-a-token", id="not a token"),
    ],
)  # fmt: skip
@pytest.mark.usefixtures("hosted_v2_on")
async def test_a_proof_that_is_not_this_boxs_pod_is_refused(
    harness: Harness, forged: Any
) -> None:
    """Refused as an invalid code, and nothing is spent: the box's own token
    enrolls with the same code afterwards."""
    owner = await add_member(harness.session_factory, "ada")
    async with _app(harness, owner) as hosted, harness.client() as client:
        machine = await _claim(harness.session_factory, owner, backend="box")
        namespace = await _made(harness, machine.id)
        code = await _code(hosted, machine.id)
        _refused(await _enroll(client, code, forged(namespace)))
        enrolled = await _enroll(client, code, _token(namespace, "pod-a"))
        assert enrolled.status_code == 201, enrolled.text


@pytest.mark.usefixtures("hosted_v2_on")
async def test_a_spent_code_is_refused_whatever_the_proof(harness: Harness) -> None:
    owner = await add_member(harness.session_factory, "ada")
    async with _app(harness, owner) as hosted, harness.client() as client:
        machine = await _claim(harness.session_factory, owner, backend="box")
        namespace = await _made(harness, machine.id)
        code = await _code(hosted, machine.id)
        enrolled = await _enroll(client, code, _token(namespace, "pod-a"))
        assert enrolled.status_code == 201, enrolled.text
        _refused(await _enroll(client, code, _token(namespace, "pod-a")))


# ── no proof ──


@pytest.mark.usefixtures("hosted_v2_on")
async def test_no_proof_is_refused_once_required(harness: Harness) -> None:
    owner = await add_member(harness.session_factory, "ada")
    async with _app(harness, owner) as hosted, harness.client() as client:
        machine = await _claim(harness.session_factory, owner, backend="box")
        await _made(harness, machine.id)
        _refused(await _enroll(client, await _code(hosted, machine.id), None))


@pytest.mark.usefixtures("hosted_v2_on")
async def test_no_proof_before_the_cutoff_enrolls_warned_and_counted_but_takes_no_agents(
    moving_over: Harness,
    hosted_metrics: MetricsRegistry,  # noqa: F811
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A box older than the proof still enrolls during the move-over, said
    and counted, but leaves the agents on the controller it replaced."""
    harness = moving_over
    owner = await add_member(harness.session_factory, "ada")
    async with _app(harness, owner) as hosted, harness.client() as client:
        with caplog.at_level(logging.WARNING):
            box, _namespace = await _box(harness, owner, hosted, client, None)
        assert "with no box identity proof" in caplog.text
        assert _enrollment_events(hosted_metrics, "identity_missing") == 1
        agent_id = await place_agent(client, box.controller, name="helper")  # type: ignore[arg-type]

        await _revoke(harness, box)
        unproven = await _enroll(client, await _code(hosted, box.machine_id), None)
        assert unproven.status_code == 201, unproven.text
        assert await _placed_on(harness, agent_id) == box.controller.controller_id
        assert _enrollment_events(hosted_metrics, "identity_missing") == 1


@pytest.mark.usefixtures("hosted_v2_on")
async def test_a_v1_machine_enrolls_with_its_code_alone_as_before(
    harness: Harness,
) -> None:
    owner = await add_member(harness.session_factory, "ada")
    async with _app(harness, owner) as hosted, harness.client() as client:
        machine = await _claim(harness.session_factory, owner, backend="vm")
        enrolled = await _enroll(client, await _code(hosted, machine.id), None)
        assert enrolled.status_code == 201, enrolled.text


# ── configuration ──


@pytest.mark.usefixtures("hosted_v2_on")
async def test_with_no_issuer_a_box_without_proof_enrolls_unverified_and_one_with_proof_is_refused(
    session_factory: async_sessionmaker[AsyncSession],
    hosted_metrics: MetricsRegistry,  # noqa: F811
) -> None:
    """A server upgraded without `box_identity_issuer` keeps enrolling its
    boxes, warned and counted, without the agent takeover; a proof it cannot
    check is refused."""
    harness = build_harness(
        session_factory,
        box_identity=BoxIdentity(
            issuer=None, required_after=None, keys_for=lambda _issuer: _Jwks()
        ),
    )
    owner = await add_member(harness.session_factory, "ada")
    async with _app(harness, owner) as hosted, harness.client() as client:
        machine = await _claim(harness.session_factory, owner, backend="box")
        namespace = await _made(harness, machine.id)
        code = await _code(hosted, machine.id)
        _refused(await _enroll(client, code, _token(namespace, "pod-a")))
        enrolled = await _enroll(client, code, None)
        assert enrolled.status_code == 201, enrolled.text
        assert _enrollment_events(hosted_metrics, "identity_missing") == 1


def test_proof_is_required_from_the_cutoff_or_once_an_issuer_is_set() -> None:
    now = datetime.now(UTC)

    def required(issuer: str | None, after: datetime | None) -> bool:
        identity = BoxIdentity(
            issuer=issuer, required_after=after, keys_for=lambda _issuer: _Jwks()
        )
        return identity.required(now)

    assert not required(None, None)
    assert required(ISSUER, None)
    assert not required(None, now + timedelta(hours=1))
    assert not required(ISSUER, now + timedelta(hours=1))
    assert required(None, now - timedelta(hours=1))
    assert required(ISSUER, now - timedelta(hours=1))


@pytest.mark.usefixtures("hosted_v2_on")
async def test_with_no_issuer_no_proof_is_refused_after_the_cutoff(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    harness = build_harness(
        session_factory,
        box_identity=BoxIdentity(
            issuer=None,
            required_after=datetime.now(UTC) - timedelta(minutes=1),
            keys_for=lambda _issuer: _Jwks(),
        ),
    )
    owner = await add_member(harness.session_factory, "ada")
    async with _app(harness, owner) as hosted, harness.client() as client:
        machine = await _claim(harness.session_factory, owner, backend="box")
        await _made(harness, machine.id)
        _refused(await _enroll(client, await _code(hosted, machine.id), None))


async def test_with_no_issuer_every_proof_is_refused() -> None:
    identity = BoxIdentity(
        issuer=None, required_after=None, keys_for=lambda _issuer: _Jwks()
    )
    with pytest.raises(BoxIdentityRefused):
        await identity.verify(_token("agents-box-k1-x", "pod-a"), "agents-box-k1-x")


def test_the_issuer_must_be_https() -> None:
    base = {
        "allowed_tenant_ids": None,
        "token": "t" * 32,
        "agent_api_endpoint": "https://switch.example.test",
    }
    with pytest.raises(ValueError, match="HTTPS issuer"):
        HostedControllerSettings.model_validate(
            {**base, "box_identity_issuer": "http://issuer.example.test"}
        )
    with pytest.raises(ValueError, match="UTC offset"):
        HostedControllerSettings.model_validate(
            {**base, "box_identity_required_after": "2030-01-01T00:00:00"}
        )
    settings = HostedControllerSettings.model_validate(
        {
            **base,
            "box_identity_issuer": ISSUER,
            "box_identity_required_after": "2030-01-01T00:00:00Z",
        }
    )
    assert settings.box_identity_issuer == ISSUER
    assert (
        HostedControllerSettings.model_validate(
            {**base, "box_identity_required_after": "2030-01-01T00:00:00Z"}
        ).box_identity_issuer
        is None
    )
