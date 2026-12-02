"""A box's threat-list hit: its owner operator-suspended and the box stopped,
once, within the hour's limit, and every hit recorded. Against Postgres."""

from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any, cast

import httpx
import pytest
from fastapi import FastAPI
from pydantic import SecretStr
from sqlalchemy import select

from switch_core.accounts import suspension as suspension_module
from switch_core.accounts.suspension import (
    Suspender,
    SuspensionEffects,
    unsuspend_user,
)
from switch_core.bridges.agent.api_key_cache import ApiKeyCache
from switch_core.bridges.agent.protocol.agent_connections import (
    AgentConnectionRegistry,
)
from switch_core.db.audit import ServerAuditAction
from switch_core.db.models import Agent, CloudMachine, ServerAuditEvent, User
from switch_core.gateway.dependencies import get_session_factory
from switch_core.gateway.hosted_network import (
    HALT_REASON,
    MAX_HALTS_PER_HOUR,
)
from switch_core.gateway.hosted_network import router as network_router
from switch_core.logging_context import structured_fields
from switch_core.providers.hosted import HostedControllerSettings
from switch_core.security_events import LOGGER_NAME
from switch_core.visibility.box_identity import box_keyed_id_at
from switch_core.visibility.dependencies import set_process_keyed_id_key
from tests.switch_core.gateway.agent_route_harness import add_agent
from tests.switch_core.gateway.test_hosted_network import NETWORK
from tests.switch_core.gateway.test_hosted_provisioner import (
    KEY,
    PROVISIONER,
    TOKEN,
    _bearer,
    _owner_and_machine,
)

THREAT = "SYNTHETIC-EGRESS-THREAT-CREDENTIAL-0123456789"


@pytest.fixture
async def threat_app(session_factory):
    owner, machine_id = await _owner_and_machine(
        session_factory, email="t@example.com", state="ready"
    )
    settings = HostedControllerSettings(
        allowed_tenant_ids=["*"],
        allowed_user_ids=["*"],
        token=TOKEN,
        provisioner_token=PROVISIONER,
        network_report_token=NETWORK,
        egress_threat_token=THREAT,
        agent_api_endpoint="https://switch.example.com/api/agent",
    )
    app = FastAPI()
    app.state.hosted_controller_settings = settings
    # The owner has no agents and no controllers here, so the effects touch
    # nothing beyond what the suspension committed.
    app.state.suspension_effects = SuspensionEffects(
        session_factory=session_factory,
        connections=cast(Any, None),
        api_key_cache=cast(Any, None),
        broker=None,
        management=None,
    )
    app.include_router(network_router)
    app.dependency_overrides[get_session_factory] = lambda: session_factory
    set_process_keyed_id_key(KEY)
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="https://switch.example.com",
        ) as client:
            yield SimpleNamespace(
                client=client,
                fastapi=app,
                machine_id=machine_id,
                owner=owner,
                settings=settings,
                box="box-" + box_keyed_id_at(KEY, machine_id, 0),
            )
    finally:
        set_process_keyed_id_key(None)


def _hit(box: str, host: str = "bad.example.net", listed: str = "urlhaus") -> dict:
    return {"box": box, "host": host, "list": listed}


async def _events(factory) -> list[ServerAuditEvent]:
    async with factory() as session:
        return list(
            await session.scalars(
                select(ServerAuditEvent)
                .where(
                    ServerAuditEvent.action
                    == ServerAuditAction.HOSTED_BOX_EGRESS_THREAT.value
                )
                .order_by(ServerAuditEvent.occurred_at)
            )
        )


async def _owner(factory, user_id: str) -> User:
    async with factory() as session:
        user = await session.get(User, user_id)
        assert user is not None
        return user


async def _machine(factory, machine_id: str) -> CloudMachine:
    async with factory() as session:
        machine = await session.get(CloudMachine, machine_id)
        assert machine is not None
        return machine


async def test_a_hit_suspends_the_owner_as_the_operator_and_stops_the_box(
    threat_app, session_factory, caplog
) -> None:
    app = threat_app
    caplog.set_level(logging.INFO, logger=LOGGER_NAME)
    sent = await app.client.post(
        "/hosted-network/threat", headers=_bearer(THREAT), json=_hit(app.box)
    )
    assert sent.status_code == 200, sent.text
    assert sent.json() == {
        "machine_id": app.machine_id,
        "outcome": "halted",
        "box_stopped": True,
    }
    owner = await _owner(session_factory, app.owner.id)
    # The operator's standing: no workspace or organization admin can lift it.
    assert owner.suspended_at is not None
    assert owner.suspended_by_role == "operator"
    assert owner.suspended_reason == HALT_REASON
    # The reason others read names neither the host nor the list.
    assert "bad.example.net" not in HALT_REASON and "urlhaus" not in HALT_REASON
    machine = await _machine(session_factory, app.machine_id)
    assert (machine.desired_state, machine.stop_reason) == ("stopped", "suspended")
    # The hour's slot it took, then what came of it.
    slot, event = await _events(session_factory)
    hit = {
        "box": app.box,
        "owner_id": app.owner.id,
        "host": "bad.example.net",
        "list": "urlhaus",
    }
    assert slot.details == {**hit, "outcome": "halting", "halt_slot": True}
    assert event.target_type == "cloud_machine"
    assert event.target_id == app.machine_id
    assert event.actor_user_id is None
    assert event.details == {
        **hit,
        "outcome": "halted",
        "owner_suspended": True,
        "box_stopped": True,
    }
    # The hit's security lines, which page: the box, its owner, the host and the list.
    lines = [
        structured_fields(r)
        for r in caplog.records
        if r.name == LOGGER_NAME
        and structured_fields(r)["switch"]["action"] == "hosted.box_egress_threat"
    ]
    assert [line["security_details"]["outcome"] for line in lines] == [
        "halting",
        "halted",
    ]
    for line in lines:
        assert line["switch"]["target_id"] == app.machine_id
        assert line["security_details"]["owner_id"] == app.owner.id
        assert line["security_details"]["host"] == "bad.example.net"
        assert line["security_details"]["list"] == "urlhaus"


async def test_another_hit_from_a_halted_box_is_recorded_and_changes_nothing(
    threat_app, session_factory
) -> None:
    app = threat_app
    first = await app.client.post(
        "/hosted-network/threat", headers=_bearer(THREAT), json=_hit(app.box)
    )
    assert first.status_code == 200, first.text
    suspended_at = (await _owner(session_factory, app.owner.id)).suspended_at
    again = await app.client.post(
        "/hosted-network/threat",
        headers=_bearer(THREAT),
        json=_hit(app.box, host="other.example.org", listed="malware"),
    )
    assert again.status_code == 200, again.text
    assert again.json()["outcome"] == "already_suspended"
    assert again.json()["box_stopped"] is True
    assert (await _owner(session_factory, app.owner.id)).suspended_at == suspended_at
    outcomes = [
        (e.details["outcome"], e.details["host"])
        for e in await _events(session_factory)
    ]
    assert outcomes == [
        ("halting", "bad.example.net"),
        ("halted", "bad.example.net"),
        ("already_suspended", "other.example.org"),
    ]


async def test_an_admins_suspension_is_raised_to_the_operators(
    threat_app, session_factory
) -> None:
    app = threat_app
    async with session_factory() as session:
        owner = await session.get(User, app.owner.id)
        owner.suspended_at = datetime.now(UTC)
        owner.suspended_by_role = "admin"
        owner.suspended_reason = "an admin's"
        await session.commit()
    sent = await app.client.post(
        "/hosted-network/threat", headers=_bearer(THREAT), json=_hit(app.box)
    )
    assert sent.status_code == 200, sent.text
    assert sent.json()["outcome"] == "halted"
    assert (await _owner(session_factory, app.owner.id)).suspended_by_role == "operator"


async def test_a_box_core_cant_name_is_recorded_and_refused(
    threat_app, session_factory
) -> None:
    app = threat_app
    unknown = "box-k1-0000000000000000"
    sent = await app.client.post(
        "/hosted-network/threat", headers=_bearer(THREAT), json=_hit(unknown)
    )
    assert sent.status_code == 404
    [event] = await _events(session_factory)
    assert event.target_id is None
    assert event.details["box"] == unknown
    assert event.details["outcome"] == "box_unknown"
    assert (await _owner(session_factory, app.owner.id)).suspended_at is None


async def _slots(factory, count: int, *, at: datetime | None = None) -> None:
    """`count` halt slots taken for other owners, at `at` (now)."""
    when = at or datetime.now(UTC)
    async with factory() as session:
        for n in range(count):
            session.add(
                ServerAuditEvent(
                    action=ServerAuditAction.HOSTED_BOX_EGRESS_THREAT.value,
                    target_type="cloud_machine",
                    target_id=None,
                    details={
                        "owner_id": f"someone-{when.timestamp()}-{n}",
                        "outcome": "halting",
                        "halt_slot": True,
                    },
                    occurred_at=when - timedelta(minutes=n),
                )
            )
        await session.commit()


async def test_past_the_hours_limit_the_hit_is_recorded_and_nobody_is_suspended(
    threat_app, session_factory
) -> None:
    app = threat_app
    await _slots(session_factory, MAX_HALTS_PER_HOUR)
    # Older than the hour: not counted.
    await _slots(session_factory, 3, at=datetime.now(UTC) - timedelta(hours=2))
    sent = await app.client.post(
        "/hosted-network/threat", headers=_bearer(THREAT), json=_hit(app.box)
    )
    assert sent.status_code == 429
    assert sent.headers["retry-after"] == "3600"
    assert (await _owner(session_factory, app.owner.id)).suspended_at is None
    machine = await _machine(session_factory, app.machine_id)
    assert machine.stop_reason != "suspended"
    assert (await _events(session_factory))[-1].details["outcome"] == "rate_limited"


async def _second_box(factory, email: str) -> tuple[str, str]:
    owner, machine_id = await _owner_and_machine(factory, email=email, state="ready")
    return owner.id, "box-" + box_keyed_id_at(KEY, machine_id, 0)


class _FailingEffects(SuspensionEffects):
    """The effects of a committed suspension, failing every time."""

    async def committed(self, changes) -> None:
        raise RuntimeError("effects down")


async def test_the_hours_limit_holds_when_every_halt_fails_after_suspending(
    threat_app, session_factory
) -> None:
    app = threat_app
    app.fastapi.state.suspension_effects = _FailingEffects(
        session_factory=session_factory,
        connections=cast(Any, None),
        api_key_cache=cast(Any, None),
        broker=None,
        management=None,
    )
    await _slots(session_factory, MAX_HALTS_PER_HOUR - 1)
    with pytest.raises(RuntimeError):
        await app.client.post(
            "/hosted-network/threat", headers=_bearer(THREAT), json=_hit(app.box)
        )
    # The owner's suspension committed before the failure, and is counted.
    assert (await _owner(session_factory, app.owner.id)).suspended_by_role == "operator"
    failed = (await _events(session_factory))[-1].details
    assert (failed["outcome"], failed["owner_suspended"]) == ("failed", True)
    # Its retry fails too, and takes no second slot.
    with pytest.raises(RuntimeError):
        await app.client.post(
            "/hosted-network/threat", headers=_bearer(THREAT), json=_hit(app.box)
        )
    other_id, other_box = await _second_box(session_factory, "t2@example.com")
    sent = await app.client.post(
        "/hosted-network/threat", headers=_bearer(THREAT), json=_hit(other_box)
    )
    assert sent.status_code == 429
    assert (await _owner(session_factory, other_id)).suspended_at is None


async def test_two_hits_at_once_cant_both_take_the_last_slot(
    threat_app, session_factory
) -> None:
    app = threat_app
    await _slots(session_factory, MAX_HALTS_PER_HOUR - 1)
    other_id, other_box = await _second_box(session_factory, "t2@example.com")
    sent = await asyncio.gather(
        *(
            app.client.post(
                "/hosted-network/threat", headers=_bearer(THREAT), json=_hit(box)
            )
            for box in (app.box, other_box)
        )
    )
    assert sorted(r.status_code for r in sent) == [200, 429]
    suspended = [
        (await _owner(session_factory, user_id)).suspended_at is not None
        for user_id in (app.owner.id, other_id)
    ]
    assert sorted(suspended) == [False, True]


async def test_a_halt_that_failed_part_way_is_finished_by_a_retry(
    threat_app, session_factory, monkeypatch
) -> None:
    app = threat_app
    async with session_factory() as session:
        agent = await add_agent(session, name="halted-agent", owner_id=app.owner.id)
        await session.commit()
        agent_id = agent.id
    # The agent's keys are dropped and its connections told, once suspended.
    app.fastapi.state.suspension_effects = SuspensionEffects(
        session_factory=session_factory,
        connections=AgentConnectionRegistry(),
        api_key_cache=ApiKeyCache(ttl_seconds=5, max_entries=8),
        broker=None,
        management=None,
    )
    real = suspension_module._shut_out
    calls = 0

    async def fail_once(*args, **kwargs):
        nonlocal calls
        calls += 1
        if calls == 1:
            raise RuntimeError("agents' transaction failed")
        return await real(*args, **kwargs)

    monkeypatch.setattr(suspension_module, "_shut_out", fail_once)
    with pytest.raises(RuntimeError):
        await app.client.post(
            "/hosted-network/threat", headers=_bearer(THREAT), json=_hit(app.box)
        )
    # The account committed; its agent and the box did not.
    assert (await _owner(session_factory, app.owner.id)).suspended_by_role == "operator"
    async with session_factory() as session:
        stored = await session.get(Agent, agent_id)
        assert stored is not None and stored.suspended_at is None
    assert (await _machine(session_factory, app.machine_id)).stop_reason == "suspended"

    retry = await app.client.post(
        "/hosted-network/threat", headers=_bearer(THREAT), json=_hit(app.box)
    )
    assert retry.status_code == 200, retry.text
    assert retry.json()["outcome"] == "already_suspended"
    assert retry.json()["box_stopped"] is True
    async with session_factory() as session:
        stored = await session.get(Agent, agent_id)
        assert stored is not None and stored.suspended_at is not None
    assert [e.details["outcome"] for e in await _events(session_factory)] == [
        "halting",
        "failed",
        "already_suspended",
    ]


async def test_lifting_the_suspension_releases_the_box_the_hit_stopped(
    threat_app, session_factory
) -> None:
    app = threat_app
    sent = await app.client.post(
        "/hosted-network/threat", headers=_bearer(THREAT), json=_hit(app.box)
    )
    assert sent.status_code == 200, sent.text
    assert (await _machine(session_factory, app.machine_id)).stop_reason == "suspended"
    await unsuspend_user(
        session_factory,
        user_id=app.owner.id,
        by=Suspender(user_id=None, role="operator"),
    )
    machine = await _machine(session_factory, app.machine_id)
    assert machine.stop_reason == "idle"


async def test_ip_literal_hosts_are_halted(threat_app, session_factory) -> None:
    app = threat_app
    for host in ("2001:db8::1", "[2001:db8::1]", "192.0.2.7"):
        sent = await app.client.post(
            "/hosted-network/threat",
            headers=_bearer(THREAT),
            json=_hit(app.box, host=host),
        )
        assert sent.status_code == 200, (host, sent.text)
    assert [e.details["host"] for e in await _events(session_factory)][1:] == [
        "2001:db8::1",
        "[2001:db8::1]",
        "192.0.2.7",
    ]


async def test_only_the_threat_bearer_is_accepted_and_bad_hits_are_refused(
    threat_app,
) -> None:
    app = threat_app
    for bearer in (TOKEN, PROVISIONER, NETWORK, "nope"):
        refused = await app.client.post(
            "/hosted-network/threat", headers=_bearer(bearer), json=_hit(app.box)
        )
        assert refused.status_code == 401
    for bad in (
        _hit(app.box, host="https://bad.example.net/x"),
        _hit(app.box, host="bad example"),
        _hit(app.box, host="[192.0.2.7]"),
        _hit(app.box, host="fe80::1%eth0"),
        _hit(app.box, host="2001:DB8::1"),
        _hit(app.box, host="2001:db8::zz"),
        _hit(app.box, listed="Not A List"),
        _hit("agents-user-1"),
        {**_hit(app.box), "extra": 1},
    ):
        assert (
            await app.client.post(
                "/hosted-network/threat", headers=_bearer(THREAT), json=bad
            )
        ).status_code == 422
    app.settings.egress_threat_token = None
    assert (
        await app.client.post(
            "/hosted-network/threat", headers=_bearer(THREAT), json=_hit(app.box)
        )
    ).status_code == 401
    with pytest.raises(ValueError, match="separate identity"):
        HostedControllerSettings(
            allowed_tenant_ids=None,
            token=TOKEN,
            network_report_token=SecretStr(NETWORK),
            egress_threat_token=SecretStr(NETWORK),
            agent_api_endpoint="https://switch.example.com/api/agent",
        )


async def test_a_reports_threat_list_requests_are_refused_ones_too(
    threat_app, caplog
) -> None:
    app = threat_app
    caplog.set_level(logging.INFO, logger=LOGGER_NAME)
    sent = await app.client.post(
        "/hosted-network/report",
        headers=_bearer(NETWORK),
        json={
            "window_seconds": 60,
            "boxes": [
                {
                    "box": app.box,
                    "requests": 4,
                    "denied": 3,
                    "categories": {
                        "ours": {"requests": 1, "policy": "block"},
                        "urlhaus": {"requests": 2, "policy": "halt"},
                    },
                    "bytes_up": 0,
                    "bytes_down": 0,
                    "distinct_hosts": 2,
                    "hosts": [],
                }
            ],
            "unattributed_requests": 0,
        },
    )
    assert sent.status_code == 204, sent.text
    [details] = [
        structured_fields(r)["security_details"]
        for r in caplog.records
        if r.name == LOGGER_NAME
        and structured_fields(r)["switch"]["action"] == "hosted.box_network"
    ]
    assert (details["blocked_total"], details["halted_total"]) == (3, 2)
