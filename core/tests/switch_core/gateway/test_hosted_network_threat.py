"""A box's threat-list hit: its owner operator-suspended and the box stopped,
once, within the hour's limit, and every hit recorded. Against Postgres."""

from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any, cast

import httpx
import pytest
from fastapi import FastAPI
from pydantic import SecretStr
from sqlalchemy import select

from switch_core.accounts.suspension import SuspensionEffects
from switch_core.db.audit import ServerAuditAction
from switch_core.db.models import CloudMachine, ServerAuditEvent, User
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
    [event] = await _events(session_factory)
    assert event.target_type == "cloud_machine"
    assert event.target_id == app.machine_id
    assert event.actor_user_id is None
    assert event.details == {
        "box": app.box,
        "owner_id": app.owner.id,
        "host": "bad.example.net",
        "list": "urlhaus",
        "outcome": "halted",
        "owner_suspended": True,
        "box_stopped": True,
    }
    # The hit's security line, which pages: the box, its owner, the host and the list.
    [line] = [
        structured_fields(r)
        for r in caplog.records
        if r.name == LOGGER_NAME
        and structured_fields(r)["switch"]["action"] == "hosted.box_egress_threat"
    ]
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


async def test_past_the_hours_limit_the_hit_is_recorded_and_nobody_is_suspended(
    threat_app, session_factory
) -> None:
    app = threat_app
    now = datetime.now(UTC)
    async with session_factory() as session:
        for minutes in range(MAX_HALTS_PER_HOUR):
            session.add(
                ServerAuditEvent(
                    action=ServerAuditAction.HOSTED_BOX_EGRESS_THREAT.value,
                    target_type="cloud_machine",
                    target_id=None,
                    details={"outcome": "halted"},
                    occurred_at=now - timedelta(minutes=minutes),
                )
            )
        # Older than the hour: not counted.
        session.add(
            ServerAuditEvent(
                action=ServerAuditAction.HOSTED_BOX_EGRESS_THREAT.value,
                target_type="cloud_machine",
                target_id=None,
                details={"outcome": "halted"},
                occurred_at=now - timedelta(hours=2),
            )
        )
        await session.commit()
    sent = await app.client.post(
        "/hosted-network/threat", headers=_bearer(THREAT), json=_hit(app.box)
    )
    assert sent.status_code == 429
    assert sent.headers["retry-after"] == "3600"
    assert (await _owner(session_factory, app.owner.id)).suspended_at is None
    machine = await _machine(session_factory, app.machine_id)
    assert machine.stop_reason != "suspended"
    assert (await _events(session_factory))[-1].details["outcome"] == "rate_limited"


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
