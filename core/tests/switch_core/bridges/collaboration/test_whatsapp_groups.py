"""WhatsApp groups through the adapter, against a Graph API mocked at the
HTTP transport.

A room made from Switch is a WhatsApp group. Nobody can be put in one: the
adapter sends each person the group's invite link and hands each request to
join to the bridge, which approves only people it invited. WhatsApp makes a
group after the call asking for it returns, so a new room starts on a
placeholder id and moves when the webhook names the group. Payloads are
shaped as Meta's Groups API reference draws them.
"""

from __future__ import annotations

import asyncio
import json
from typing import Any

import httpx
import pytest

from switch_core.bridges.collaboration.adapter import CardRejectedError
from switch_core.bridges.collaboration.models import (
    BridgeOperationError,
    InboundJoinRequest,
    InboundPostRefused,
    InboundUserJoin,
    InboundUserLeave,
)
from switch_core.bridges.collaboration.whatsapp import adapter as whatsapp_adapter
from switch_core.bridges.collaboration.whatsapp.adapter import (
    GROUP_FIELDS,
    PENDING_GROUP_PREFIX,
    WhatsAppAdapter,
    WhatsAppConnectionConfig,
    groups_blocker,
    is_group,
    is_pending_group,
)
from switch_core.bridges.collaboration.whatsapp.errors import WhatsAppRefused
from switch_core.ui_spec import UISpec

from .agent_senders import every_sender_an_agent
from .test_whatsapp_adapter import (
    API,
    BUSINESS_NUMBER,
    CONFIG,
    GROUP_ID,
    MESSAGES,
    OK,
    PERSON,
    PERSON_ID,
    PHONE_NUMBER_ID,
    FakeGraph,
    Heard,
    answers,
    deliver,
    graph,
    graph_refusal,
    listening,
    post,
    refusing,
    text,
)

__all__ = ["graph"]

PENDING = f"{PENDING_GROUP_PREFIX}req-1"
LINK = "https://chat.whatsapp.com/LINK1"
BOB_ID = "US.20000000000000000002"
CAROL_ID = "US.30000000000000000003"
GROUP = f"{API}/{GROUP_ID}"


def group_event(field: str, group: dict[str, Any]) -> dict[str, Any]:
    return {
        "object": "whatsapp_business_account",
        "entry": [
            {
                "id": "102290129340398",
                "changes": [
                    {
                        "field": field,
                        "value": {
                            "messaging_product": "whatsapp",
                            "metadata": {
                                "display_phone_number": BUSINESS_NUMBER,
                                "phone_number_id": PHONE_NUMBER_ID,
                            },
                            "groups": [{"timestamp": "1761700000", **group}],
                        },
                    }
                ],
            }
        ],
    }


def made(request_id: str = "req-1", group_id: str = GROUP_ID) -> dict[str, Any]:
    return group_event(
        "group_lifecycle_update",
        {
            "type": "group_create",
            "request_id": request_id,
            "group_id": group_id,
            "subject": "Launch",
            "invite_link": LINK,
            "join_approval_mode": "approval_required",
        },
    )


def adapter_with(**config: Any) -> WhatsAppAdapter:
    adapter = WhatsAppAdapter(
        config=WhatsAppConnectionConfig.model_validate({**CONFIG, **config})
    )
    every_sender_an_agent(adapter)
    adapter.set_webhook_url("https://switch.example/messaging/bridges/b-1/events")
    return adapter


@pytest.fixture
async def adapter(graph: FakeGraph) -> Any:
    adapter = adapter_with()
    yield adapter
    await adapter.stop()


@pytest.fixture
async def heard(adapter: WhatsAppAdapter) -> Heard:
    return await listening(adapter)


class Told:
    """What the adapter hands the bridge about groups."""

    def __init__(self, adapter: WhatsAppAdapter) -> None:
        self.notices: list[tuple[str, str]] = []
        self.requests: list[InboundJoinRequest] = []
        self.left: list[InboundUserLeave] = []
        self.moves: list[tuple[str, str]] = []
        self.move_answers: list[bool] = []
        # Whether a room is bound to the channel, answer by answer; True
        # once they run out.
        self.room_bound: list[bool] = []
        adapter.set_channel_notice_handler(self._notice)
        adapter.set_join_request_handler(self._request)
        adapter.set_user_left_handler(self._left)
        adapter.set_channel_migration_handler(self._moved)

    async def _notice(self, channel_id: str, text: str) -> bool:
        if self.room_bound and not self.room_bound.pop(0):
            return False
        self.notices.append((channel_id, text))
        return True

    async def _request(self, request: InboundJoinRequest) -> None:
        self.requests.append(request)

    async def _left(self, leave: InboundUserLeave) -> None:
        self.left.append(leave)

    async def _moved(self, old: str, new: str) -> bool:
        self.moves.append((old, new))
        return self.move_answers.pop(0) if self.move_answers else True


@pytest.fixture
def told(adapter: WhatsAppAdapter) -> Told:
    return Told(adapter)


def bodies(graph: FakeGraph, path: str, method: str) -> list[dict[str, Any]]:
    return [
        json.loads(r.content)
        for r in graph.requests
        if r.method == method and r.url.path == path
    ]


def group_info(*participants: dict[str, Any], total: int | None = None) -> Any:
    def answer(request: httpx.Request) -> httpx.Response:
        fields = request.url.params.get("fields", "")
        body: dict[str, Any] = {"id": GROUP_ID, "subject": "Launch"}
        if "participants" in fields:
            body["participants"] = list(participants)
            body["total_participant_count"] = (
                len(participants) if total is None else total
            )
        return httpx.Response(200, json=body)

    return answer


# ── Ids ───────────────────────────────────────────────────────────────────────


class TestIds:
    def test_a_group_id_is_neither_a_person_nor_a_placeholder(self) -> None:
        assert is_group(GROUP_ID)
        assert not is_group(PERSON_ID)
        assert not is_group(PERSON)
        assert not is_group(PENDING)
        assert is_pending_group(PENDING)
        assert not is_pending_group(GROUP_ID)

    async def test_a_group_is_a_private_channel_and_so_is_its_placeholder(
        self, adapter: WhatsAppAdapter
    ) -> None:
        assert await adapter.get_channel_type(GROUP_ID) == "channel_private"
        assert await adapter.get_channel_type(PENDING) == "channel_private"


# ── Who may make groups ───────────────────────────────────────────────────────


class TestOnlyABlueTickMakesGroups:
    def test_an_approved_official_business_account_may(self) -> None:
        assert (
            WhatsAppAdapter.channel_creation_blocker({"groups_eligibility": "APPROVED"})
            is None
        )

    def test_any_other_status_says_the_blue_tick_is_needed(self) -> None:
        blocker = groups_blocker("UNDER_REVIEW")
        assert blocker is not None
        assert "blue tick" in blocker and "under review" in blocker

    def test_a_number_never_checked_says_so(self) -> None:
        blocker = WhatsAppAdapter.channel_creation_blocker({})
        assert blocker is not None and "hasn't yet asked" in blocker

    async def test_the_status_is_stored_when_it_changes_and_only_then(
        self, adapter: WhatsAppAdapter, graph: FakeGraph
    ) -> None:
        stored: list[tuple[str, object]] = []

        async def store(key: str, value: object) -> None:
            stored.append((key, value))

        adapter.set_learned_config_persister(store)
        graph.on(
            "GET",
            f"{API}/{PHONE_NUMBER_ID}",
            lambda r: httpx.Response(
                200, json={"official_business_account": {"oba_status": "APPROVED"}}
            ),
        )
        await adapter._check_groups_eligibility()
        await adapter._check_groups_eligibility()
        assert stored == [("groups_eligibility", "APPROVED")]

    async def test_missing_group_webhook_fields_are_logged_as_an_error(
        self,
        adapter: WhatsAppAdapter,
        graph: FakeGraph,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        graph.on(
            "GET",
            f"{API}/{CONFIG['app_id']}/subscriptions",
            lambda r: httpx.Response(
                200,
                json={
                    "data": [
                        {
                            "object": "whatsapp_business_account",
                            "fields": [
                                {"name": "messages", "version": "v26.0"},
                                {"name": "group_lifecycle_update", "version": "v26.0"},
                            ],
                        }
                    ]
                },
            ),
        )
        await adapter._check_group_subscriptions()
        (error,) = [r for r in caplog.records if r.levelname == "ERROR"]
        missing = sorted(GROUP_FIELDS - {"group_lifecycle_update"})
        assert ", ".join(missing) in error.getMessage()


# ── Making a group ────────────────────────────────────────────────────────────


class TestMakingAGroup:
    async def test_it_asks_for_an_approval_group_and_answers_with_a_placeholder(
        self, adapter: WhatsAppAdapter, graph: FakeGraph
    ) -> None:
        graph.on(
            "POST",
            f"{API}/{PHONE_NUMBER_ID}/groups",
            lambda r: httpx.Response(
                200, json={"messaging_product": "whatsapp", "request_id": "req-9"}
            ),
        )
        created = await adapter.create_channel("  Launch   plan " + "x" * 200, "Topic")
        (body,) = bodies(graph, f"{API}/{PHONE_NUMBER_ID}/groups", "POST")
        assert body["join_approval_mode"] == "approval_required"
        assert body["description"] == "Topic"
        assert len(body["subject"]) == 128
        assert body["subject"].startswith("Launch plan x")
        assert created.id == f"{PENDING_GROUP_PREFIX}req-9"
        assert created.setup_note is not None
        assert "group_participants_update" in created.setup_note

    async def test_a_number_not_eligible_is_told_why(
        self, adapter: WhatsAppAdapter, graph: FakeGraph
    ) -> None:
        graph.on(
            "POST",
            f"{API}/{PHONE_NUMBER_ID}/groups",
            refusing(400, 131215, "not eligible"),
        )
        with pytest.raises(BridgeOperationError, match="blue tick"):
            await adapter.create_channel("Launch", "")

    async def test_the_webhook_moves_the_room_onto_the_group(
        self, adapter: WhatsAppAdapter, heard: Heard, told: Told
    ) -> None:
        await deliver(adapter, made())
        assert told.moves == [(PENDING, GROUP_ID)]

    async def test_a_room_not_yet_bound_is_waited_for(
        self,
        adapter: WhatsAppAdapter,
        heard: Heard,
        told: Told,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setattr(whatsapp_adapter, "_GROUP_ROOM_STEP", 0.0)
        told.move_answers = [False, False, True]
        await deliver(adapter, made())
        assert told.moves == [(PENDING, GROUP_ID)] * 3

    async def test_a_group_no_room_waits_for_is_deleted(
        self,
        adapter: WhatsAppAdapter,
        heard: Heard,
        told: Told,
        graph: FakeGraph,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setattr(whatsapp_adapter, "_GROUP_ROOM_STEP", 0.0)
        monkeypatch.setattr(whatsapp_adapter, "_GROUP_ROOM_WAIT", 0.0)
        told.move_answers = [False]
        graph.on("DELETE", GROUP, lambda r: httpx.Response(200, json={"success": True}))
        await deliver(adapter, made())
        assert [r.method for r in graph.requests if r.url.path == GROUP] == ["DELETE"]

    async def test_a_group_whatsapp_could_not_make_is_told_to_its_room(
        self, adapter: WhatsAppAdapter, heard: Heard, told: Told
    ) -> None:
        await deliver(
            adapter,
            group_event(
                "group_lifecycle_update",
                {
                    "type": "group_create",
                    "request_id": "req-1",
                    "errors": [{"code": 131211, "message": "limit"}],
                },
            ),
        )
        ((channel, notice),) = told.notices
        assert channel == PENDING
        assert "as many groups as WhatsApp allows" in notice
        assert told.moves == []

    async def test_a_failure_before_its_room_is_bound_is_told_once_it_is(
        self,
        adapter: WhatsAppAdapter,
        heard: Heard,
        told: Told,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setattr(whatsapp_adapter, "_GROUP_ROOM_STEP", 0.0)
        told.room_bound = [False, False]
        await deliver(
            adapter,
            group_event(
                "group_lifecycle_update",
                {
                    "type": "group_create",
                    "request_id": "req-1",
                    "errors": [{"code": 131211, "message": "limit"}],
                },
            ),
        )
        ((channel, _),) = told.notices
        assert channel == PENDING

    def test_a_repeat_of_the_same_event_has_the_same_receipt(
        self, adapter: WhatsAppAdapter
    ) -> None:
        first = adapter.parse_webhook(post(made()))
        again = adapter.parse_webhook(post(made()))
        other = adapter.parse_webhook(post(made(request_id="req-2")))
        assert first.envelope_type == "group"
        assert first.external_event_id == again.external_event_id
        assert first.external_event_id != other.external_event_id


# ── Sending to a group ────────────────────────────────────────────────────────


class TestSendingToAGroup:
    async def test_a_message_is_addressed_to_the_group(
        self, adapter: WhatsAppAdapter, graph: FakeGraph
    ) -> None:
        await adapter.send_message(GROUP_ID, "helper", "hello all")
        (sent,) = graph.sends()
        assert sent["recipient_type"] == "group"
        assert sent["to"] == GROUP_ID

    async def test_nothing_is_sent_to_a_group_still_being_made(
        self, adapter: WhatsAppAdapter, graph: FakeGraph
    ) -> None:
        with pytest.raises(WhatsAppRefused, match="still being made"):
            await adapter.send_message(PENDING, "helper", "hello")
        assert await adapter.admin_message(PENDING, "notice") is None
        assert graph.sends() == []

    async def test_a_notice_to_a_group_nobody_joined_is_not_a_failure(
        self, adapter: WhatsAppAdapter, graph: FakeGraph
    ) -> None:
        graph.on("POST", MESSAGES, refusing(400, 131020, "single member group"))
        assert await adapter.admin_message(GROUP_ID, "Room connected") is None

    async def test_an_agents_message_to_an_empty_group_says_why(
        self, adapter: WhatsAppAdapter, graph: FakeGraph
    ) -> None:
        graph.on("POST", MESSAGES, refusing(400, 131020, "single member group"))
        with pytest.raises(WhatsAppRefused) as refused:
            await adapter.send_message(GROUP_ID, "helper", "hello")
        assert "nobody has joined" in refused.value.reason
        assert not refused.value.channel_reachable

    async def test_a_card_with_buttons_goes_as_its_text(
        self, adapter: WhatsAppAdapter, graph: FakeGraph
    ) -> None:
        spec = UISpec.model_validate(
            {
                "root": "c",
                "elements": {
                    "c": {
                        "type": "Card",
                        "props": {"title": "Ship?"},
                        "children": ["a"],
                    },
                    "a": {"type": "Actions", "props": {}, "children": ["b"]},
                    "b": {
                        "type": "Button",
                        "props": {"id": "go", "label": "Go"},
                        "children": [],
                    },
                },
            }
        )
        with pytest.raises(CardRejectedError):
            await adapter.send_ui_message(
                GROUP_ID, "helper", spec, "Ship?", None, room_wide_mention=False
            )
        assert graph.sends() == []

    async def test_a_card_with_one_link_goes_as_text_with_the_link_written(
        self, adapter: WhatsAppAdapter, graph: FakeGraph
    ) -> None:
        spec = UISpec.model_validate(
            {
                "root": "c",
                "elements": {
                    "c": {
                        "type": "Card",
                        "props": {"title": "Deployed"},
                        "children": ["a"],
                    },
                    "a": {"type": "Actions", "props": {}, "children": ["l"]},
                    "l": {
                        "type": "LinkButton",
                        "props": {"label": "Open", "url": "https://example.com/d"},
                        "children": [],
                    },
                },
            }
        )
        await adapter.send_ui_message(
            GROUP_ID, "helper", spec, "Deployed", None, room_wide_mention=False
        )
        (sent,) = graph.sends()
        assert sent["type"] == "text"
        assert sent["recipient_type"] == "group"
        assert "https://example.com/d" in sent["text"]["body"]

    async def test_a_failure_whatsapp_reports_later_names_the_group(
        self, adapter: WhatsAppAdapter, heard: Heard
    ) -> None:
        refused: list[InboundPostRefused] = []

        async def note(event: InboundPostRefused) -> None:
            refused.append(event)

        adapter.set_post_refused_handler(note)
        await deliver(
            adapter,
            {
                "object": "whatsapp_business_account",
                "entry": [
                    {
                        "id": "1",
                        "changes": [
                            {
                                "field": "messages",
                                "value": {
                                    "messaging_product": "whatsapp",
                                    "metadata": {
                                        "display_phone_number": BUSINESS_NUMBER,
                                        "phone_number_id": PHONE_NUMBER_ID,
                                    },
                                    "statuses": [
                                        {
                                            "id": "wamid.out1",
                                            "status": "failed",
                                            "recipient_id": GROUP_ID,
                                            "recipient_type": "group",
                                            "recipient_participant_user_id": PERSON_ID,
                                            "errors": [{"code": 131026}],
                                        }
                                    ],
                                },
                            }
                        ],
                    }
                ],
            },
        )
        (event,) = refused
        assert event.channel_id == GROUP_ID


# ── Inviting people ───────────────────────────────────────────────────────────


class TestInvitingPeople:
    @pytest.fixture(autouse=True)
    def a_group(self, graph: FakeGraph) -> None:
        graph.on(
            "GET",
            f"{GROUP}/invite_link",
            lambda r: httpx.Response(200, json={"invite_link": LINK}),
        )
        graph.on("GET", GROUP, group_info())

    async def test_each_person_is_sent_the_link_and_the_room_is_given_it(
        self, adapter: WhatsAppAdapter, graph: FakeGraph, told: Told
    ) -> None:
        unsent = await adapter.add_users_to_channel(
            GROUP_ID, ["bob_" + BOB_ID, "carol_" + CAROL_ID], [BOB_ID, CAROL_ID]
        )
        assert unsent == []
        sent = graph.sends()
        assert [s["recipient"] for s in sent] == [BOB_ID, CAROL_ID]
        assert all(LINK in s["text"]["body"] for s in sent)
        assert all("“Launch”" in s["text"]["body"] for s in sent)
        ((channel, notice),) = told.notices
        assert channel == GROUP_ID
        assert LINK in notice and "24 hours" in notice and "bob" in notice

    async def test_someone_it_could_not_be_sent_to_is_not_named_as_sent(
        self, adapter: WhatsAppAdapter, graph: FakeGraph, told: Told
    ) -> None:
        graph.on("POST", MESSAGES, answers(refusing(400, 131026, "undeliverable"), OK))
        unsent = await adapter.add_users_to_channel(
            GROUP_ID, ["bob_" + BOB_ID, "carol_" + CAROL_ID], [BOB_ID, CAROL_ID]
        )
        assert unsent == [BOB_ID]
        (sent_notice, missed_notice) = [notice for _, notice in told.notices]
        assert sent_notice.startswith("Sent carol")
        assert "bob" not in sent_notice
        assert missed_notice.startswith("Couldn't send bob")
        assert LINK in missed_notice

    async def test_with_the_invite_template_it_is_sent_instead(
        self, graph: FakeGraph
    ) -> None:
        adapter = adapter_with(
            group_invite_template="group_invite", group_invite_template_language="en"
        )
        told = Told(adapter)
        try:
            assert await adapter.add_users_to_channel(GROUP_ID, ["bob"], [BOB_ID]) == []
        finally:
            await adapter.stop()
        (sent,) = graph.sends()
        assert sent["type"] == "template"
        assert sent["template"]["name"] == "group_invite"
        assert sent["template"]["components"] == [
            {"type": "body", "parameters": [{"type": "group_id", "group_id": GROUP_ID}]}
        ]
        assert told.notices == []

    async def test_with_the_template_only_those_it_missed_are_given_the_link(
        self, graph: FakeGraph
    ) -> None:
        graph.on("POST", MESSAGES, answers(refusing(400, 131026, "undeliverable"), OK))
        adapter = adapter_with(group_invite_template="group_invite")
        told = Told(adapter)
        try:
            unsent = await adapter.add_users_to_channel(
                GROUP_ID, ["bob_" + BOB_ID, "carol_" + CAROL_ID], [BOB_ID, CAROL_ID]
            )
        finally:
            await adapter.stop()
        assert unsent == [BOB_ID]
        ((_, notice),) = told.notices
        assert "bob" in notice and "carol" not in notice and LINK in notice

    async def test_a_group_still_being_made_sends_nothing_yet_and_fails_nobody(
        self, adapter: WhatsAppAdapter, graph: FakeGraph
    ) -> None:
        assert await adapter.add_users_to_channel(PENDING, ["bob"], [BOB_ID]) == []
        assert graph.requests == []

    async def test_a_persons_own_chat_takes_nobody_else(
        self, adapter: WhatsAppAdapter
    ) -> None:
        assert await adapter.add_users_to_channel(PERSON_ID, ["bob"], [BOB_ID]) == [
            BOB_ID
        ]

    async def test_no_link_fails_everyone_and_tells_the_room(
        self, adapter: WhatsAppAdapter, graph: FakeGraph, told: Told
    ) -> None:
        graph.on("GET", f"{GROUP}/invite_link", refusing(400, 131207, "suspended"))
        assert await adapter.add_users_to_channel(GROUP_ID, ["bob"], [BOB_ID]) == [
            BOB_ID
        ]
        ((_, notice),) = told.notices
        assert "suspended" in notice
        assert graph.sends() == []


# ── Requests to join ──────────────────────────────────────────────────────────


class TestRequestsToJoin:
    async def test_a_request_is_handed_to_the_bridge(
        self, adapter: WhatsAppAdapter, heard: Heard, told: Told
    ) -> None:
        await deliver(
            adapter,
            group_event(
                "group_participants_update",
                {
                    "type": "group_join_request_created",
                    "group_id": GROUP_ID,
                    "join_request_id": "jr-1",
                    "user_id": BOB_ID,
                    "username": "bob",
                },
            ),
        )
        assert told.requests == [
            InboundJoinRequest(
                channel_id=GROUP_ID,
                external_user_id=BOB_ID,
                external_username="bob",
                request_ref="jr-1",
            )
        ]

    async def test_waiting_requests_are_read(
        self, adapter: WhatsAppAdapter, graph: FakeGraph
    ) -> None:
        graph.on(
            "GET",
            f"{GROUP}/join_requests",
            lambda r: httpx.Response(
                200,
                json={
                    "data": [
                        {"join_request_id": "jr-1", "user_id": BOB_ID},
                        {
                            "join_request_id": "jr-2",
                            "user_id": CAROL_ID,
                            "username": "c",
                        },
                    ]
                },
            ),
        )
        waiting = await adapter.pending_join_requests(GROUP_ID)
        assert [(r.request_ref, r.external_user_id) for r in waiting] == [
            ("jr-1", BOB_ID),
            ("jr-2", CAROL_ID),
        ]
        assert await adapter.pending_join_requests(PENDING) == []

    async def test_approving_says_who_whatsapp_would_not_let_in(
        self, adapter: WhatsAppAdapter, graph: FakeGraph
    ) -> None:
        graph.on(
            "POST",
            f"{GROUP}/join_requests",
            lambda r: httpx.Response(
                200,
                json={
                    "approved_join_requests": ["jr-1"],
                    "failed_join_requests": [
                        {
                            "join_request_id": "jr-2",
                            "errors": [{"code": 131203, "message": "terms"}],
                        }
                    ],
                },
            ),
        )
        graph.on(
            "DELETE",
            f"{GROUP}/join_requests",
            lambda r: httpx.Response(
                200,
                json={
                    "rejected_join_requests": [],
                    "failed_join_requests": [
                        {
                            "join_request_id": "jr-3",
                            "errors": [{"code": 131213, "message": "gone"}],
                        }
                    ],
                },
            ),
        )
        failed = await adapter.answer_join_requests(
            GROUP_ID, approve=["jr-1", "jr-2"], reject=["jr-3"]
        )
        assert failed == {
            "jr-2": "they haven't accepted WhatsApp's latest terms of service"
        }
        (approve,) = bodies(graph, f"{GROUP}/join_requests", "POST")
        assert approve == {
            "messaging_product": "whatsapp",
            "join_requests": ["jr-1", "jr-2"],
        }
        (reject,) = bodies(graph, f"{GROUP}/join_requests", "DELETE")
        assert reject["join_requests"] == ["jr-3"]

    async def test_a_refused_call_fails_every_request_in_it(
        self, adapter: WhatsAppAdapter, graph: FakeGraph
    ) -> None:
        graph.on("POST", f"{GROUP}/join_requests", refusing(400, 131204, "full"))
        failed = await adapter.answer_join_requests(
            GROUP_ID, approve=["jr-1"], reject=[]
        )
        assert failed == {
            "jr-1": "the group is full: WhatsApp groups hold 8 people besides the business"
        }


# ── Joining, leaving and removal ──────────────────────────────────────────────


class TestComingAndGoing:
    async def test_someone_joining_is_handed_on_as_joining_the_group(
        self, graph: FakeGraph
    ) -> None:
        adapter = adapter_with()
        joined: list[InboundUserJoin] = []

        async def join(event: InboundUserJoin) -> None:
            joined.append(event)

        async def ignore(_: Any) -> None:
            return None

        await adapter.start(ignore, ignore, ignore, join, ignore)
        try:
            await deliver(
                adapter,
                group_event(
                    "group_participants_update",
                    {
                        "type": "group_participants_add",
                        "group_id": GROUP_ID,
                        "reason": "invite_link",
                        "added_participants": [{"user_id": BOB_ID, "username": "bob"}],
                    },
                ),
            )
        finally:
            await adapter.stop()
        (event,) = joined
        assert (event.channel_id, event.external_user_id) == (GROUP_ID, BOB_ID)
        assert event.external_username == f"bob_{BOB_ID}"

    async def test_leaving_on_their_own_names_no_remover(
        self, adapter: WhatsAppAdapter, heard: Heard, told: Told
    ) -> None:
        await deliver(
            adapter,
            group_event(
                "group_participants_update",
                {
                    "type": "group_participants_remove",
                    "group_id": GROUP_ID,
                    "initiated_by": "participant",
                    "removed_participants": [{"user_id": BOB_ID}],
                },
            ),
        )
        (leave,) = told.left
        assert (leave.channel_id, leave.external_user_id) == (GROUP_ID, BOB_ID)
        assert leave.removed_by_name is None

    async def test_removal_by_the_business_is_put_down_to_switch(
        self, adapter: WhatsAppAdapter, heard: Heard, told: Told
    ) -> None:
        await deliver(
            adapter,
            group_event(
                "group_participants_update",
                {
                    "type": "group_participants_remove",
                    "group_id": GROUP_ID,
                    "request_id": "rm-1",
                    "initiated_by": "business",
                    "removed_participants": [{"user_id": BOB_ID}],
                    "failed_participants": [
                        {
                            "user_id": CAROL_ID,
                            "errors": [{"code": 131212, "message": "not in group"}],
                        },
                        {
                            "user_id": PERSON_ID,
                            "errors": [{"code": 131207, "message": "suspended"}],
                        },
                    ],
                },
            ),
        )
        (leave,) = told.left
        assert leave.removed_by_name == "Switch"
        ((_, notice),) = told.notices
        assert notice.startswith("1 person taken out of this room is still in")

    async def test_only_people_in_the_group_are_asked_to_be_removed(
        self, adapter: WhatsAppAdapter, graph: FakeGraph
    ) -> None:
        graph.on("GET", GROUP, group_info({"user_id": BOB_ID}))
        graph.on(
            "DELETE",
            f"{GROUP}/participants",
            lambda r: httpx.Response(200, json={"success": True}),
        )
        assert (
            await adapter.remove_users_from_channel(GROUP_ID, [BOB_ID, CAROL_ID]) == []
        )
        (body,) = bodies(graph, f"{GROUP}/participants", "DELETE")
        assert body["participants"] == [{"user_id": BOB_ID}]
        assert await adapter.remove_users_from_channel(PENDING, [BOB_ID]) == []

    async def test_a_suspension_and_its_end_are_told_to_the_room(
        self, adapter: WhatsAppAdapter, heard: Heard, told: Told
    ) -> None:
        for kind in ("group_suspend", "group_suspend_cleared"):
            await deliver(
                adapter,
                group_event(
                    "group_status_update", {"type": kind, "group_id": GROUP_ID}
                ),
            )
        assert [channel for channel, _ in told.notices] == [GROUP_ID, GROUP_ID]
        assert "suspended" in told.notices[0][1]
        assert "lifted" in told.notices[1][1]


# ── Who is in a group ─────────────────────────────────────────────────────────


class TestListingAGroup:
    async def test_people_are_listed_by_user_id(
        self, adapter: WhatsAppAdapter, graph: FakeGraph
    ) -> None:
        graph.on(
            "GET",
            GROUP,
            group_info({"user_id": BOB_ID, "username": "bob"}, {"user_id": CAROL_ID}),
        )
        listing = await adapter.list_channel_members(GROUP_ID, known_people=[CAROL_ID])
        assert listing is not None and listing.complete
        assert listing.members == {BOB_ID: f"bob_{BOB_ID}", CAROL_ID: ""}

    async def test_a_listing_missing_someone_is_cut_short(
        self, adapter: WhatsAppAdapter, graph: FakeGraph
    ) -> None:
        graph.on("GET", GROUP, group_info({"user_id": BOB_ID}, total=2))
        listing = await adapter.list_channel_members(GROUP_ID)
        assert listing is not None and not listing.complete and listing.members == {}

    async def test_a_placeholder_lists_nobody_and_a_persons_chat_cannot_be_listed(
        self, adapter: WhatsAppAdapter
    ) -> None:
        pending = await adapter.list_channel_members(PENDING)
        assert pending is not None and not pending.complete
        assert await adapter.list_channel_members(PERSON_ID) is None


# ── Deleting a room ───────────────────────────────────────────────────────────


class TestRetiringAGroup:
    async def test_a_deleted_rooms_group_is_deleted(
        self, adapter: WhatsAppAdapter, graph: FakeGraph
    ) -> None:
        graph.on("DELETE", GROUP, lambda r: httpx.Response(200, json={"success": True}))
        assert (await adapter.retire_channel(GROUP_ID)).outcome == "deleted"

    async def test_a_group_already_gone_counts_as_deleted(
        self, adapter: WhatsAppAdapter, graph: FakeGraph
    ) -> None:
        graph.on("DELETE", GROUP, refusing(400, 131041, "unknown group"))
        assert (await adapter.retire_channel(GROUP_ID)).outcome == "deleted"

    async def test_a_refusal_is_reported(
        self, adapter: WhatsAppAdapter, graph: FakeGraph
    ) -> None:
        graph.on("DELETE", GROUP, lambda r: graph_refusal(400, 131208, "slow down"))
        outcome = await adapter.retire_channel(GROUP_ID)
        assert outcome.outcome == "failed" and "too many" in (outcome.reason or "")

    async def test_a_persons_chat_is_kept(self, adapter: WhatsAppAdapter) -> None:
        assert (await adapter.retire_channel(PERSON_ID)).outcome == "kept"


def test_a_group_message_from_text_helper_is_shaped_as_meta_sends_it() -> None:
    message = text("wamid.g1", "hi", group_id=GROUP_ID)
    (value,) = [c["value"] for e in message["entry"] for c in e["changes"]]
    assert value["messages"][0]["group_id"] == GROUP_ID


class TestUpkeep:
    async def test_a_failed_round_of_any_kind_is_tried_again_soon(
        self,
        adapter: WhatsAppAdapter,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        rounds: list[str] = []
        pauses: list[float] = []

        async def check() -> None:
            rounds.append("checked")
            if len(rounds) < 3:
                raise BridgeOperationError("no app id")
            raise asyncio.CancelledError

        async def pause(seconds: float) -> None:
            pauses.append(seconds)

        monkeypatch.setattr(adapter, "still_holds", lambda: True)
        monkeypatch.setattr(adapter, "_check_groups_eligibility", check)
        monkeypatch.setattr(whatsapp_adapter.asyncio, "sleep", pause)
        with pytest.raises(asyncio.CancelledError):
            await adapter._keep_groups_checked()
        assert rounds == ["checked"] * 3
        assert pauses == [60.0, 120.0]
        assert [r.levelname for r in caplog.records].count("ERROR") == 2

    async def test_stopping_closes_the_client_whatever_the_upkeep_died_of(
        self, adapter: WhatsAppAdapter
    ) -> None:
        async def died() -> None:
            raise RuntimeError("upkeep died")

        adapter._groups_task = asyncio.create_task(died())
        await asyncio.sleep(0)
        with pytest.raises(RuntimeError, match="upkeep died"):
            await adapter.stop()
        assert adapter._http.is_closed
        assert adapter._groups_task is None
