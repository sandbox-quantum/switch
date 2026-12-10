"""An agent's owner answers its secret request in a chat platform's form,
against Postgres.

Answer on the room's notice opens the form for the owner alone; anyone else
is told privately who can answer. A submission is checked again, sealed at
once to the agent's machine and kept only as ciphertext, which answers the
request and tells the agent. The value is never logged or stored in the
clear, even when giving it fails.
"""

from __future__ import annotations

import asyncio
import json
import logging
from dataclasses import dataclass, field
from types import SimpleNamespace
from typing import Any

import pytest
from pydantic import SecretStr
from sqlalchemy import func, select, update

from switch_core.accounts.suspension import ACCOUNT_SUSPENDED_MESSAGE
from switch_core.addressing import owner_only_policy
from switch_core.bridges.agent.commands import LINK_YOUR_ACCOUNT
from switch_core.bridges.collaboration import collaboration_core
from switch_core.bridges.collaboration.collaboration_core import CollaborationCore
from switch_core.bridges.collaboration.models import (
    InboundInteraction,
    InboundSecretAnswer,
    SecretForm,
)
from switch_core.clients.admin_messages import SECRET_REQUEST_KEY, notice_addressed_to
from switch_core.db.models import (
    TENANT_ZERO_ID,
    Agent,
    AgentController,
    AgentSecret,
    AgentSecretGrant,
    AuditEvent,
    PendingAgentRequest,
    User,
)
from switch_core.management import agent_secret_forms
from switch_core.management.agent_secret_forms import (
    ANSWER_ACTION,
    CANNOT_DELIVER_SECRETS,
    EXPIRY_NOTE,
    GONE,
    HIDDEN_IN_CONSOLE,
    NEVER_EXPIRES,
)
from tests.switch_core.management.harness import add_member, cookies_for
from tests.switch_core.management.test_agent_secret_requests import (  # noqa: F401
    NAME,
    PURPOSE,
    World,
    harness,
    world,
)
from tests.switch_core.management.test_agent_secret_sealing import _open

VALUE = "example-modal-secret-value"
OWNER_ACCOUNT = "U-ada"
GATEWAY = "https://switch.example.test"


@dataclass
class _Adapter:
    platform_name: str = "Slack"
    gateway_public_url: str | None = GATEWAY
    told: list[str] = field(default_factory=list)
    forms: list[SecretForm] = field(default_factory=list)

    async def tell_actor(self, *args: Any) -> None:
        self.told.append(args[-1])

    async def open_secret_form(
        self, interaction: InboundInteraction, form: SecretForm
    ) -> None:
        self.forms.append(form)


class _Accounts:
    """Which Switch users linked each platform account."""

    def __init__(self, claims: dict[str, list[str]]) -> None:
        self.claims = claims

    async def get_by_external_id(
        self, _session: Any, bridge_id: str, external_id: str
    ) -> Any:
        assert bridge_id == "bridge-1"
        if external_id not in self.claims:
            return None
        return SimpleNamespace(id=external_id)

    async def claimant_ids(self, _session: Any, account_id: str) -> list[str]:
        return self.claims[account_id]


def _bridge(at: World) -> Any:
    bridge = SimpleNamespace(
        _bridge_id="bridge-1",
        _bridge_tenant_id=TENANT_ZERO_ID,
        _session_factory=at.harness.session_factory,
        _client_lifecycle=at.harness.protocol.client_lifecycle,
        _external_user_store=_Accounts({OWNER_ACCOUNT: [at.owner.id]}),
        _adapter=_Adapter(),
    )
    for name in ("_claimants", "_press_secret_answer", "_give_secret_answer"):
        setattr(
            bridge,
            name,
            getattr(CollaborationCore, name).__get__(bridge),
        )
    return bridge


async def _can_deliver(at: World, features: list[str] | None) -> None:
    async with at.harness.session_factory() as session:
        await session.execute(
            update(AgentController)
            .where(AgentController.id == at.controller.controller_id)
            .values(features=features)
        )
        await session.commit()


@pytest.fixture
async def asked(world: World) -> str:  # noqa: F811
    await _can_deliver(world, ["agent.secrets"])
    response = await world.ask()
    assert response.status_code == 200, response.text
    return str(response.json()["result"]["request_id"])


async def _press(bridge: Any, request_id: str, sender: str = OWNER_ACCOUNT) -> None:
    await CollaborationCore._handle_inbound_interaction(
        bridge,
        InboundInteraction(
            channel_id="C1",
            sender_id=sender,
            sender_name="someone",
            sender_display_name="Someone",
            action_id=ANSWER_ACTION,
            value=request_id,
            message_ref="C1:1.0",
            interaction_id="T-1",
        ),
    )


async def _submit(
    bridge: Any,
    request_id: str,
    *,
    sender: str = OWNER_ACCOUNT,
    delivery: str = "file",
) -> None:
    await CollaborationCore._handle_secret_answer(
        bridge,
        InboundSecretAnswer(
            channel_id="C1",
            sender_id=sender,
            sender_name="someone",
            thread_ref=None,
            request_id=request_id,
            delivery=delivery,
            value=SecretStr(VALUE),
        ),
    )


async def _addressing(at: World, policy: dict[str, Any] | None) -> None:
    async with at.harness.session_factory() as session:
        await session.execute(
            update(Agent)
            .where(Agent.id == at.agent_id)
            .values(addressing_policy=policy)
        )
        await session.commit()


async def _suspend(at: World) -> None:
    async with at.harness.session_factory() as session:
        await session.execute(
            update(User)
            .where(User.id == at.owner.id)
            .values(suspended_at=func.now(), suspended_by_role="admin")
        )
        await session.commit()


async def _decline(at: World, request_id: str) -> int:
    response = await at.client.post(
        f"/gateway/agent-secrets/requests/{request_id}/decline",
        cookies=cookies_for(at.owner),
    )
    return response.status_code


async def _stored(at: World) -> str:
    async with at.harness.session_factory() as session:
        rows: list[Any] = [
            *await session.scalars(select(AgentSecretGrant)),
            *await session.scalars(select(AgentSecret)),
            *await session.scalars(select(AuditEvent)),
            *await session.scalars(select(PendingAgentRequest)),
        ]
    return json.dumps(
        [
            {column: str(getattr(row, column)) for column in row.__mapper__.c.keys()}
            for row in rows
        ]
    )


async def _grants(at: World) -> list[AgentSecretGrant]:
    async with at.harness.session_factory() as session:
        return list(await session.scalars(select(AgentSecretGrant)))


class TestPress:
    async def test_the_notice_names_the_request_for_its_answer_button(
        self,
        world: World,  # noqa: F811
        asked: str,
    ) -> None:
        [notice] = world.notices
        assert notice.extra[SECRET_REQUEST_KEY] == asked

    async def test_the_owner_gets_the_form(
        self,
        world: World,  # noqa: F811
        asked: str,
    ) -> None:
        await _addressing(world, None)
        bridge = _bridge(world)

        await _press(bridge, asked)

        assert bridge._adapter.told == []
        [form] = bridge._adapter.forms
        assert (form.request_id, form.name, form.purpose) == (asked, NAME, PURPOSE)
        assert form.agent_name == "builder"
        assert "through Slack and Switch's server" in form.warning
        assert "Switch Console is the safer way" in form.warning
        assert form.console_url == f"{GATEWAY}/deeplink/open/agent/{world.agent_id}"
        assert form.consent == [
            "builder's model can read this value and could leak it. A hidden "
            "secret, given in Switch Console, keeps it out of the agent's "
            "environment, its files and the model's context.",
            "Others who can address builder can ask it to use the secret.",
            NEVER_EXPIRES,
        ]

    async def test_an_owner_only_agent_with_an_expiring_secret_is_warned_so(
        self,
        world: World,  # noqa: F811
        asked: str,
    ) -> None:
        await world.secret()
        await _addressing(world, owner_only_policy([]).model_dump(mode="json"))
        bridge = _bridge(world)

        await _press(bridge, asked)

        [form] = bridge._adapter.forms
        assert form.consent[1:] == [EXPIRY_NOTE]

    async def test_a_suspended_owner_gets_no_form(
        self,
        world: World,  # noqa: F811
        asked: str,
    ) -> None:
        await _suspend(world)
        bridge = _bridge(world)

        await _press(bridge, asked)

        assert bridge._adapter.forms == []
        assert bridge._adapter.told == [ACCOUNT_SUSPENDED_MESSAGE]

    async def test_someone_else_is_told_privately_who_can_answer(
        self,
        world: World,  # noqa: F811
        asked: str,
    ) -> None:
        other = await add_member(world.harness.session_factory, "bob")
        bridge = _bridge(world)
        bridge._external_user_store.claims["U-bob"] = [other.id]

        await _press(bridge, asked, sender="U-bob")
        await _press(bridge, asked, sender="U-unlinked")

        assert bridge._adapter.forms == []
        assert bridge._adapter.told == [
            "Only ada can answer this.",
            f"Only ada can answer this. {LINK_YOUR_ACCOUNT}",
        ]

    async def test_a_hidden_request_is_answered_in_console(
        self,
        world: World,  # noqa: F811
    ) -> None:
        await _can_deliver(world, ["agent.secrets"])
        request_id = (await world.ask(delivery="hidden")).json()["result"]["request_id"]
        bridge = _bridge(world)

        await _press(bridge, request_id)

        assert bridge._adapter.forms == []
        assert bridge._adapter.told == [HIDDEN_IN_CONSOLE]

    async def test_a_machine_that_cannot_deliver_is_refused_before_the_form(
        self,
        world: World,  # noqa: F811
        asked: str,
    ) -> None:
        await _can_deliver(world, None)
        bridge = _bridge(world)

        await _press(bridge, asked)

        assert bridge._adapter.forms == []
        assert bridge._adapter.told == [
            f"You can't give it here: {CANNOT_DELIVER_SECRETS}"
        ]

    async def test_an_unknown_request_opens_nothing(
        self,
        world: World,  # noqa: F811
    ) -> None:
        bridge = _bridge(world)

        await _press(bridge, "no-such-request")

        assert bridge._adapter.forms == []
        assert bridge._adapter.told == [GONE]


class TestSubmit:
    async def test_the_owner_gives_it_sealed_and_the_agent_is_told(
        self,
        world: World,  # noqa: F811
        asked: str,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        caplog.set_level(logging.DEBUG)
        bridge = _bridge(world)

        await _submit(bridge, asked)

        assert bridge._adapter.told == [
            f"Gave {NAME} to builder as a file. Its next session gets it."
        ]
        [grant] = await _grants(world)
        assert grant.delivery == "file"
        assert grant.scope["controllerId"] == world.controller.controller_id
        assert _open(world.keys, grant.scope, grant.sealed) == VALUE
        assert await world.requests(world.owner) == []
        told = world.notices[-1]
        assert told.body == (
            f"Your secret request {asked} was granted; call list_my_secrets."
        )
        assert notice_addressed_to(told.content) == world.agent_id
        async with world.harness.session_factory() as session:
            secret = await session.scalar(select(AgentSecret))
        assert secret is not None and secret.note == PURPOSE
        assert VALUE not in caplog.text
        assert VALUE not in await _stored(world)
        assert all(VALUE not in notice.body for notice in world.notices)

    async def test_a_forged_submission_by_someone_else_is_refused(
        self,
        world: World,  # noqa: F811
        asked: str,
    ) -> None:
        other = await add_member(world.harness.session_factory, "bob")
        bridge = _bridge(world)
        bridge._external_user_store.claims["U-bob"] = [other.id]

        await _submit(bridge, asked, sender="U-bob")

        assert bridge._adapter.told == [
            "Only the agent's owner can answer this. Nothing was kept."
        ]
        assert await _grants(world) == []
        assert len(await world.requests(world.owner)) == 1

    async def test_a_submission_after_the_request_was_answered_is_refused(
        self,
        world: World,  # noqa: F811
        asked: str,
    ) -> None:
        bridge = _bridge(world)
        await _submit(bridge, asked)
        bridge._adapter.told.clear()

        await _submit(bridge, asked, delivery="env")

        assert bridge._adapter.told == [f"{GONE} Nothing was kept."]
        [grant] = await _grants(world)
        assert grant.delivery == "file"

    async def test_a_failure_says_so_and_never_logs_the_value(
        self,
        world: World,  # noqa: F811
        asked: str,
        caplog: pytest.LogCaptureFixture,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        caplog.set_level(logging.DEBUG)

        async def failing(*_args: Any, value: str, **_kwargs: Any) -> None:
            raise RuntimeError(f"could not seal {value}")

        monkeypatch.setattr(collaboration_core, "answer_from_value", failing)
        bridge = _bridge(world)

        await _submit(bridge, asked)

        assert bridge._adapter.told == [
            "Switch couldn't give the secret, so nothing was kept. Try again, "
            "or give it in Switch Console."
        ]
        assert "RuntimeError" in caplog.text
        assert VALUE not in caplog.text
        assert await _grants(world) == []
        assert VALUE not in await _stored(world)

    async def test_the_agent_not_being_told_is_said(
        self,
        world: World,  # noqa: F811
        asked: str,
    ) -> None:
        world.harness.protocol.client_lifecycle.get_by_type = (  # type: ignore[attr-defined]
            lambda _type, _tenant: []
        )
        bridge = _bridge(world)

        await _submit(bridge, asked)

        assert bridge._adapter.told == [
            f"Saved {NAME} for builder as a file, but the agent could not be "
            "told; it will see it in list_my_secrets."
        ]
        assert len(await _grants(world)) == 1

    async def test_a_suspended_owner_cannot_submit(
        self,
        world: World,  # noqa: F811
        asked: str,
    ) -> None:
        await _suspend(world)
        bridge = _bridge(world)

        await _submit(bridge, asked)

        assert bridge._adapter.told == [ACCOUNT_SUSPENDED_MESSAGE]
        assert await _grants(world) == []


class TestRaces:
    async def test_a_decline_waits_for_a_submission_that_claimed_first(
        self,
        world: World,  # noqa: F811
        asked: str,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        claimed, go = asyncio.Event(), asyncio.Event()
        real = agent_secret_forms.grant_from_value

        async def paused(*args: Any, **kwargs: Any) -> Any:
            claimed.set()
            await go.wait()
            return await real(*args, **kwargs)

        monkeypatch.setattr(agent_secret_forms, "grant_from_value", paused)
        bridge = _bridge(world)
        submitting = asyncio.create_task(_submit(bridge, asked))
        await claimed.wait()
        declining = asyncio.create_task(_decline(world, asked))
        await asyncio.sleep(0.3)

        assert not declining.done()
        go.set()
        await submitting
        assert await declining == 404
        [grant] = await _grants(world)
        assert grant.delivery == "file"
        assert bridge._adapter.told[0].startswith(f"Gave {NAME}")

    async def test_a_submission_after_a_decline_stores_nothing(
        self,
        world: World,  # noqa: F811
        asked: str,
    ) -> None:
        bridge = _bridge(world)
        assert await _decline(world, asked) == 200

        await _submit(bridge, asked)

        assert bridge._adapter.told == [f"{GONE} Nothing was kept."]
        assert await _grants(world) == []

    async def test_a_decline_and_a_submission_at_once_have_one_winner(
        self,
        world: World,  # noqa: F811
        asked: str,
    ) -> None:
        bridge = _bridge(world)

        _, declined = await asyncio.gather(
            _submit(bridge, asked), _decline(world, asked)
        )

        grants = await _grants(world)
        assert (declined == 200) != bool(grants)
        assert len(grants) <= 1
        assert await world.requests(world.owner) == []

    async def test_a_stale_form_does_not_answer_a_newer_request_for_the_name(
        self,
        world: World,  # noqa: F811
        asked: str,
    ) -> None:
        assert await _decline(world, asked) == 200
        newer = (await world.ask()).json()["result"]["request_id"]
        assert newer != asked
        bridge = _bridge(world)

        await _submit(bridge, asked)

        assert await _grants(world) == []
        [waiting] = await world.requests(world.owner)
        assert waiting["request_id"] == newer
