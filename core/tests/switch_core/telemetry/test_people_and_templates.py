"""What the people, template, device and chat-account events say: the small
mappings they go through, where an agent runs, and whose a linked chat
account's messages are."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core.bridges.collaboration.collaboration_core import CollaborationCore
from switch_core.bridges.collaboration.models import InboundMessage
from switch_core.db.models import (
    TENANT_ZERO_ID,
    AgentController,
    Client,
    CollaborationBridge,
    ExternalUser,
    ExternalUserClaim,
    User,
)
from switch_core.gateway.email_domains import email_kind
from switch_core.telemetry.agents import placement_of
from switch_core.telemetry.attribution import (
    Attribution,
    attributed,
    chat_account_key,
    current_attribution,
)
from switch_core.telemetry.catalogue import TEMPLATE, validate
from switch_core.telemetry.people import provider_of, service_of, workspace_role
from switch_core.telemetry.templates import (
    report_template_run,
    template_of_room,
    template_of_run,
)
from tests.switch_core.hosted_machine_helpers import place_managed_agent
from tests.telemetry_records import recording_telemetry


class TestMappings:
    @pytest.mark.parametrize(
        ("email", "kind"),
        [
            ("ada@acme-robotics.example", "work"),
            ("ada@gmail.com", "free"),
            ("ada@mailinator.com", "disposable"),
            ("", "unknown"),
            (None, "unknown"),
            ("no-domain", "unknown"),
        ],
    )
    def test_an_address_says_what_kind_of_sign_up_it_was(
        self, email: str | None, kind: str
    ) -> None:
        assert email_kind(email) == kind

    def test_a_run_names_its_template_only_when_it_is_an_official_one(self) -> None:
        assert template_of_run("official:incident-war-room") == "incident-war-room"
        assert template_of_run("3f2a9c41-8d7e-4b16-9a55-c0e1d2f47b83") == "saved"
        assert template_of_run(None) == "custom"

    def test_a_room_names_its_template_by_the_run_it_came_from(self) -> None:
        assert (
            template_of_room(True, "Architecture Decision Room")
            == "architecture-decision-room"
        )
        assert template_of_room(True, "Our own retro") == "saved"
        assert template_of_room(True, None) == "saved"
        assert template_of_room(False, "Architecture Decision Room") == "none"

    def test_every_official_template_and_switch_expert_are_values_the_catalogue_takes(
        self,
    ) -> None:
        assert {
            "switch-buddy",
            "switch-expert",
            "saved",
            "custom",
            "none",
        } <= TEMPLATE.values

    def test_names_outside_the_closed_sets_are_other(self) -> None:
        assert provider_of("claude") == "claude"
        assert provider_of("gemini-cli") == "other"
        assert service_of("github") == "github"
        assert service_of("not-a-service") == "other"
        assert workspace_role("admin") == "admin"
        assert workspace_role("member") == "member"

    async def test_a_run_counts_what_it_made(self) -> None:
        telemetry, sink = recording_telemetry()
        report_template_run(
            telemetry,
            template_id="official:incident-war-room",
            run_by_kind="user",
            result={"room_id": "r", "created_agents": [{"agent_id": "a"}]},
        )
        report_template_run(
            telemetry,
            template_id=None,
            run_by_kind="agent",
            result={"group_id": "g", "rooms": [{}, {}, {}]},
        )
        assert sink.events("template_run") == [
            {
                "template": "incident-war-room",
                "run_by_kind": "user",
                "ran_on": "server",
                "room_count": 1,
                "agent_count": 1,
            },
            {
                "template": "custom",
                "run_by_kind": "agent",
                "ran_on": "server",
                "room_count": 3,
                "agent_count": 0,
            },
        ]

    def test_a_reported_client_run_carries_no_counts(self) -> None:
        validate(
            "template_run",
            {
                "template": "saved",
                "run_by_kind": "user",
                "ran_on": "client",
                "room_count": None,
                "agent_count": None,
            },
        )


async def _user(session: AsyncSession) -> str:
    user = User(name="o", email=f"o-{uuid.uuid4().hex[:8]}@test", role="user")
    session.add(user)
    await session.flush()
    return user.id


async def test_an_agent_runs_where_its_device_is(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    async with session_factory() as session:
        owner = await _user(session)
        device = AgentController(owner_id=owner, name="laptop", kind="console")
        session.add(device)
        await session.flush()
        placed = await place_managed_agent(
            session,
            owner_id=owner,
            controller_id=device.id,
            name=f"a-{uuid.uuid4().hex[:6]}",
        )
        await session.commit()

        assert await placement_of(session, TENANT_ZERO_ID, placed.agent_id) == "console"
        assert await placement_of(session, TENANT_ZERO_ID, "not-managed") == "none"


async def _linked_world(
    session_factory: async_sessionmaker[AsyncSession], claimants: int, *, verified: bool
) -> tuple[CollaborationBridge, ExternalUser, list[str]]:
    async with session_factory() as session:
        bridge_client = Client(
            type="bridge",
            transport_user_id=f"@b-{uuid.uuid4().hex[:6]}:t",
            display_name="b",
        )
        account_client = Client(
            type="user",
            transport_user_id=f"@u-{uuid.uuid4().hex[:6]}:t",
            display_name="u",
        )
        session.add_all([bridge_client, account_client])
        await session.flush()
        bridge = CollaborationBridge(
            type="slack",
            display_name="Acme",
            client_id=bridge_client.id,
            status="active",
        )
        session.add(bridge)
        await session.flush()
        account = ExternalUser(
            bridge_id=bridge.id,
            external_user_id=f"U-{uuid.uuid4().hex[:6]}",
            external_username="ada",
            client_id=account_client.id,
        )
        session.add(account)
        await session.flush()
        people = [await _user(session) for _ in range(claimants)]
        for person in people:
            session.add(
                ExternalUserClaim(
                    external_user_id=account.id,
                    user_id=person,
                    verified_at=datetime.now(UTC) if verified else None,
                )
            )
        await session.commit()
    return bridge, account, people


def _bridge(
    session_factory: async_sessionmaker[AsyncSession], bridge_id: str
) -> object:
    telemetry, _ = recording_telemetry()
    core = SimpleNamespace(
        _telemetry=telemetry,
        _linked_people={},
        _session_factory=session_factory,
        _bridge_tenant_id=TENANT_ZERO_ID,
        _bridge_id=bridge_id,
    )
    core._read_linked_person = lambda external_user_id: (
        CollaborationCore._read_linked_person(core, external_user_id)  # type: ignore[arg-type]
    )
    return core


@pytest.mark.parametrize(
    ("claimants", "verified", "is_theirs"),
    [(1, True, True), (2, True, False), (1, False, False), (0, True, False)],
)
async def test_a_chat_account_speaks_as_the_one_person_who_confirmed_it(
    session_factory: async_sessionmaker[AsyncSession],
    claimants: int,
    verified: bool,
    is_theirs: bool,
) -> None:
    """Only a confirmed link, and only one: an account several people claim
    could be any of them."""
    bridge, account, people = await _linked_world(
        session_factory, claimants, verified=verified
    )
    core = _bridge(session_factory, bridge.id)

    found = await CollaborationCore._linked_person(core, account.external_user_id)  # type: ignore[arg-type]

    assert found == (people[0] if is_theirs else None)


async def test_who_a_chat_account_is_is_read_once(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    bridge, account, people = await _linked_world(session_factory, 1, verified=True)
    core = _bridge(session_factory, bridge.id)

    await CollaborationCore._linked_person(core, account.external_user_id)  # type: ignore[arg-type]
    core._session_factory = None  # type: ignore[attr-defined]
    again = await CollaborationCore._linked_person(core, account.external_user_id)  # type: ignore[arg-type]

    assert again == people[0]


def _message(sender_id: str, *, from_app: bool) -> InboundMessage:
    return InboundMessage(
        channel_id="C1",
        channel_type="channel_public",
        sender_id=sender_id,
        sender_name="ada",
        content="hi",
        message_ref="m1",
        sender_is_app=from_app,
    )


@pytest.mark.parametrize("linked", [True, False])
async def test_a_message_is_its_senders_by_their_chat_account(
    session_factory: async_sessionmaker[AsyncSession], linked: bool
) -> None:
    """The chat account counts the sender whether or not a Switch account is
    linked to it, so a person who only uses agents from Slack is still one
    person; a linked one is also reported as their account."""
    bridge, account, people = await _linked_world(
        session_factory, 1 if linked else 0, verified=True
    )
    core = _bridge(session_factory, bridge.id)

    with attributed("messaging_app", person=None):
        await CollaborationCore._attribute_sender(  # type: ignore[arg-type]
            core, _message(account.external_user_id, from_app=False)
        )
        bound = current_attribution()

    assert bound == Attribution(
        source="messaging_app",
        person=people[0] if linked else None,
        chat_account=chat_account_key(bridge.id, account.external_user_id),
    )


async def test_an_apps_message_is_no_ones(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """A workflow, an integration or another server's agent is not a person,
    linked or not."""
    bridge, account, _ = await _linked_world(session_factory, 1, verified=True)
    core = _bridge(session_factory, bridge.id)

    with attributed("messaging_app", person=None):
        await CollaborationCore._attribute_sender(  # type: ignore[arg-type]
            core, _message(account.external_user_id, from_app=True)
        )
        bound = current_attribution()

    assert bound == Attribution(source="messaging_app", person=None)


async def test_an_account_several_people_post_as_is_no_ones(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Telegram's stand-in for a group's anonymous admins, a Slack app, a
    Mattermost webhook: the accounts no one can link, for the same reason."""
    bridge, account, _ = await _linked_world(session_factory, 0, verified=True)
    core = _bridge(session_factory, bridge.id)
    core._adapter = SimpleNamespace(  # type: ignore[attr-defined]
        unlinkable_account_reason=lambda _id: "Several people post as this."
    )

    with attributed("messaging_app", person=None):
        await CollaborationCore._attribute_sender(  # type: ignore[arg-type]
            core, _message(account.external_user_id, from_app=False)
        )
        bound = current_attribution()

    assert bound == Attribution(source="messaging_app", person=None)


async def test_nothing_of_an_earlier_sender_is_left_on_the_next(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Two messages handled in one task: the second sender, with no Switch
    account, is not reported beside the first one's account, which would
    merge their chat account into it for good."""
    linked_bridge, linked, people = await _linked_world(
        session_factory, 1, verified=True
    )
    core = _bridge(session_factory, linked_bridge.id)
    stranger = f"U-{uuid.uuid4().hex[:6]}"

    with attributed("messaging_app", person=None):
        await CollaborationCore._attribute_sender(  # type: ignore[arg-type]
            core, _message(linked.external_user_id, from_app=False)
        )
        assert current_attribution().person == people[0]
        await CollaborationCore._attribute_sender(  # type: ignore[arg-type]
            core, _message(stranger, from_app=False)
        )
        after_stranger = current_attribution()
        await CollaborationCore._attribute_sender(  # type: ignore[arg-type]
            core, _message(stranger, from_app=True)
        )
        after_app = current_attribution()

    assert after_stranger == Attribution(
        source="messaging_app",
        person=None,
        chat_account=chat_account_key(linked_bridge.id, stranger),
    )
    assert after_app == Attribution(source="messaging_app", person=None)
