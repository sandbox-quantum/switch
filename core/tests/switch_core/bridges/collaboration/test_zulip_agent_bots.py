"""One Zulip bot per agent, made with the connection's owner account, against
`FakeZulip`: each agent posts, edits, votes and reacts as its own bot, and
falls back to the Switch bot, named, wherever its bot can't."""

from __future__ import annotations

import logging
from dataclasses import replace

import pytest

from switch_core.bridges.collaboration.adapter import (
    AgentIdentity,
    AgentIdentityConflict,
    AgentPresentation,
    RequestCard,
)
from switch_core.bridges.collaboration.models import BridgeCredentialError
from switch_core.bridges.collaboration.session.renderers import RequestReference
from switch_core.bridges.collaboration.zulip import adapter as zulip_adapter
from switch_core.bridges.collaboration.zulip import setup
from switch_core.bridges.collaboration.zulip.adapter import (
    OWNER_KEY_NEEDED,
    ZulipAdapter,
    ZulipReactionsRateLimited,
)
from switch_core.outbound import OutboundPolicy

from .session_fixtures import open_request
from .zulip_fakes import (
    BOT_ID,
    CONFIG,
    OWNER_CONFIG,
    OWNER_ID,
    FakeZulip,
    Heard,
    form,
    listened_before,
    make_adapter,
    rate_limited,
    start,
    until,
)

PERSON = 9
NOTES = AgentIdentity(
    agent_id="11111111-1111-4111-8111-111111111111",
    name="notes-helper",
    description="Takes notes",
    display_name="Notes Helper",
)
DEPLOYER = AgentIdentity(
    agent_id="22222222-2222-4222-8222-222222222222",
    name="deployer",
    description="Deploys",
    display_name=None,
)
NOTES_EMAIL = "switch-11111111111141118111111111111111-bot@zulip.example.com"


@pytest.fixture
def zulip(monkeypatch: pytest.MonkeyPatch) -> FakeZulip:
    fake = FakeZulip()
    fake.install(monkeypatch)
    fake.add_user(PERSON, "Test Person")
    return fake


@pytest.fixture
def icons(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """The agents' icons fetched, by URL; each comes back as a picture."""
    fetched: list[str] = []

    async def fetch(url: str, policy: OutboundPolicy) -> bytes:
        fetched.append(url)
        return b"\x89PNG picture"

    monkeypatch.setattr(zulip_adapter, "fetch_agent_icon", fetch)
    return fetched


def _icon(name: str) -> str:
    return f"https://icons.example.com/{name}.png"


def _presented(adapter: ZulipAdapter) -> None:
    """Each agent drawn with its display name and an icon of its own."""
    shown = {NOTES.name: NOTES.display_name}

    async def resolver(name: str) -> AgentPresentation | None:
        return AgentPresentation(display_name=shown.get(name), icon_url=_icon(name))

    adapter.set_agent_presentation_resolver(resolver)


async def _holding(
    zulip: FakeZulip,
    state: dict[str, object] | None = None,
    *,
    config: dict[str, object] = OWNER_CONFIG,
) -> tuple[ZulipAdapter, Heard]:
    adapter, heard = make_adapter(
        state if state is not None else listened_before(),
        listening=True,
        config=config,
    )
    adapter.agent_dm_seconds = 3600.0
    _presented(adapter)
    await start(adapter, heard)
    await until(lambda: adapter._queue_id in zulip.queues)
    return adapter, heard


def _by(zulip: FakeZulip, method: str, path: str) -> list[int | None]:
    """Who made each call to `method path`."""
    return [zulip.caller_of(r) for r in zulip.sent(method, path)]


# ── Making and keeping the bots ──────────────────────────────────────────────


async def test_each_agent_gets_a_bot_of_its_own_named_and_pictured_as_it(
    zulip: FakeZulip, icons: list[str]
) -> None:
    adapter, heard = await _holding(zulip)
    failures = await adapter.sync_agent_identities([NOTES, DEPLOYER])
    await adapter.stop()
    assert failures == []
    bots = zulip.agent_bots()
    assert {u["full_name"] for u in bots.values()} == {"Notes Helper", "deployer"}
    assert NOTES_EMAIL in bots
    assert all(u["bot_owner_id"] == OWNER_ID for u in bots.values())
    assert all(zulip.avatars[u["user_id"]] == 1 for u in bots.values())
    assert set(_by(zulip, "POST", "/api/v1/bots")) == {OWNER_ID}
    assert heard.saved[-1]["agent_pictures"] == {
        NOTES.agent_id: _icon(NOTES.name),
        DEPLOYER.agent_id: _icon(DEPLOYER.name),
    }


async def test_bringing_the_bots_in_line_again_changes_nothing_in_zulip(
    zulip: FakeZulip, icons: list[str]
) -> None:
    """Core brings every agent's bot in line on each agent change, so one
    already in line costs one listing of the owner's bots and no more; and a
    restart gives no bot its picture again."""
    adapter, heard = await _holding(zulip)
    await adapter.sync_agent_identities([NOTES])
    asked = len(zulip.requests)
    await adapter.sync_agent_identities([NOTES])
    again = [
        (r.method, r.url.path)
        for r in zulip.requests[asked:]
        if zulip.caller_of(r) == OWNER_ID
    ]
    await adapter.stop()
    assert again == [("GET", "/api/v1/bots")]

    restarted, _ = await _holding(zulip, heard.saved[-1])
    assert await restarted.sync_agent_identities([NOTES]) == []
    await restarted.stop()
    assert len(zulip.agent_bots()) == 1
    assert zulip.avatars[zulip.agent_bot("Notes Helper")["user_id"]] == 1
    assert icons == [_icon(NOTES.name)]


async def test_a_new_icon_is_given_to_the_bot(
    zulip: FakeZulip, icons: list[str]
) -> None:
    adapter, _ = await _holding(zulip)
    await adapter.sync_agent_identities([NOTES])

    async def reiconed(name: str) -> AgentPresentation | None:
        return AgentPresentation(display_name=None, icon_url=_icon("new"))

    adapter.set_agent_presentation_resolver(reiconed)
    await adapter.sync_agent_identities([NOTES])
    await adapter.stop()
    assert zulip.avatars[zulip.agent_bot("Notes Helper")["user_id"]] == 2


async def test_a_renamed_agent_keeps_its_bot_under_the_new_name(
    zulip: FakeZulip, icons: list[str]
) -> None:
    ops = zulip.add_stream("ops")
    adapter, _ = await _holding(zulip)
    await adapter.sync_agent_identities([NOTES])
    bot_id = zulip.agent_bot("Notes Helper")["user_id"]
    renamed = replace(NOTES, name="scribe", display_name="Scribe")
    await adapter.rename_agent_identity(NOTES.name, renamed)
    ref = await adapter.send_message(str(ops), "scribe", "renamed and here")
    await adapter.stop()
    assert len(zulip.agent_bots()) == 1
    assert zulip.users[bot_id]["full_name"] == "Scribe"
    assert ref is not None and zulip.messages[int(ref)]["sender_id"] == bot_id


async def test_a_name_another_account_holds_leaves_the_agent_on_the_switch_bot(
    zulip: FakeZulip, icons: list[str]
) -> None:
    """Zulip gives a name to one active account only: the agent is refused a
    bot under it, said as its failure, and posts through the Switch bot with
    its name at the head."""
    ops = zulip.add_stream("ops")
    zulip.add_user(12, "Notes Helper")
    adapter, _ = await _holding(zulip)
    failures = await adapter.sync_agent_identities([NOTES])
    ref = await adapter.send_message(str(ops), NOTES.name, "still heard")
    await adapter.stop()
    assert [(name, type(exc)) for name, exc in failures] == [
        ("notes-helper", AgentIdentityConflict)
    ]
    assert zulip.agent_bots() == {}
    assert ref is not None
    sent = zulip.messages[int(ref)]
    assert sent["sender_id"] == BOT_ID
    assert sent["content"] == "**Notes Helper:** still heard"


async def test_a_rename_another_account_holds_stops_the_bot_posting_under_the_old_name(
    zulip: FakeZulip, icons: list[str]
) -> None:
    ops = zulip.add_stream("ops")
    adapter, _ = await _holding(zulip)
    await adapter.sync_agent_identities([NOTES])
    zulip.add_user(12, "Scribe")
    renamed = replace(NOTES, name="scribe", display_name="Scribe")
    with pytest.raises(AgentIdentityConflict):
        await adapter.rename_agent_identity(NOTES.name, renamed)
    ref = await adapter.send_message(str(ops), "scribe", "who am I")
    await adapter.stop()
    assert ref is not None and zulip.messages[int(ref)]["sender_id"] == BOT_ID


async def test_a_removed_agents_bot_is_deactivated(
    zulip: FakeZulip, icons: list[str]
) -> None:
    ops = zulip.add_stream("ops")
    adapter, _ = await _holding(zulip)
    await adapter.sync_agent_identities([NOTES])
    await adapter.remove_agent_identity(NOTES)
    ref = await adapter.send_message(str(ops), NOTES.name, "gone")
    await adapter.stop()
    assert zulip.users[zulip.agent_bot("Notes Helper")["user_id"]]["is_active"] is False
    assert ref is not None and zulip.messages[int(ref)]["sender_id"] == BOT_ID


async def test_a_deactivated_bot_is_brought_back_for_its_agent(
    zulip: FakeZulip, icons: list[str]
) -> None:
    adapter, _ = await _holding(zulip)
    await adapter.sync_agent_identities([NOTES])
    await adapter.remove_agent_identity(NOTES)
    assert await adapter.sync_agent_identities([NOTES]) == []
    await adapter.stop()
    bot = zulip.agent_bot("Notes Helper")
    assert bot["is_active"] is True
    assert len(zulip.agent_bots()) == 1


async def test_bots_of_agents_this_switch_doesnt_know_are_left_alone(
    zulip: FakeZulip, icons: list[str]
) -> None:
    """Another Switch sharing the owner account may post as them."""
    adapter, _ = await _holding(zulip)
    await adapter.sync_agent_identities([DEPLOYER])
    await adapter.sync_agent_identities([NOTES])
    await adapter.stop()
    assert zulip.agent_bot("deployer")["is_active"] is True
    assert not zulip.sent(
        "DELETE", f"/api/v1/bots/{zulip.agent_bot('deployer')['user_id']}"
    )


async def test_an_owner_zulip_refuses_is_the_connections_attention(
    zulip: FakeZulip, icons: list[str]
) -> None:
    ops = zulip.add_stream("ops")
    adapter, _ = await _holding(
        zulip, config={**OWNER_CONFIG, "owner_api_key": "not-the-key"}
    )
    failures = await adapter.sync_agent_identities([NOTES])
    attention = await adapter.attention()
    ref = await adapter.send_message(str(ops), NOTES.name, "through the bot")
    await adapter.stop()
    assert [name for name, _ in failures] == ["notes-helper"]
    assert attention is not None and "agent bots owner" in attention
    assert ref is not None and zulip.messages[int(ref)]["sender_id"] == BOT_ID


async def test_without_an_owner_nothing_is_made(
    zulip: FakeZulip, icons: list[str]
) -> None:
    adapter, _ = await _holding(zulip, config=CONFIG)
    assert await adapter.sync_agent_identities([NOTES]) == []
    await adapter.stop()
    assert zulip.agent_bots() == {}
    assert not zulip.sent("GET", "/api/v1/bots")


async def test_a_quiet_copy_posts_as_the_bots_the_holder_made_and_makes_none(
    zulip: FakeZulip, icons: list[str]
) -> None:
    ops = zulip.add_stream("ops")
    holder, _ = await _holding(zulip)
    await holder.sync_agent_identities([NOTES])
    await holder.stop()
    made = len(zulip.sent("POST", "/api/v1/bots"))

    quiet, heard = make_adapter(None, listening=False, config=OWNER_CONFIG)
    _presented(quiet)
    await start(quiet, heard)
    await quiet.learn_agent_identities([NOTES])
    ref = await quiet.send_message(str(ops), NOTES.name, "from the quiet copy")
    await quiet.stop()
    assert len(zulip.sent("POST", "/api/v1/bots")) == made
    bot_id = zulip.agent_bot("Notes Helper")["user_id"]
    assert ref is not None and zulip.messages[int(ref)]["sender_id"] == bot_id


async def test_a_quiet_copy_doesnt_post_as_a_bot_still_under_the_old_name(
    zulip: FakeZulip, icons: list[str]
) -> None:
    """Only the holder renames the bot; until it has, a quiet copy names the
    agent at the head of a Switch bot post rather than post under the name
    the agent had."""
    ops = zulip.add_stream("ops")
    holder, _ = await _holding(zulip)
    await holder.sync_agent_identities([NOTES])
    await holder.stop()
    quiet, heard = make_adapter(None, listening=False, config=OWNER_CONFIG)
    _presented(quiet)
    await start(quiet, heard)
    await quiet.learn_agent_identities([replace(NOTES, display_name="Scribe")])
    ref = await quiet.send_message(str(ops), NOTES.name, "renamed")
    await quiet.stop()
    assert ref is not None and zulip.messages[int(ref)]["sender_id"] == BOT_ID


# ── Posting as the agent ─────────────────────────────────────────────────────


async def test_an_agent_posts_edits_and_deletes_as_its_own_bot(
    zulip: FakeZulip, icons: list[str]
) -> None:
    ops = zulip.add_stream("ops", private=True, members=(PERSON,))
    adapter, _ = await _holding(zulip)
    await adapter.sync_agent_identities([NOTES])
    bot_id = zulip.agent_bot("Notes Helper")["user_id"]
    ref = await adapter.send_message(str(ops), NOTES.name, "hello there")
    assert ref is not None
    sent = zulip.messages[int(ref)]
    assert sent["sender_id"] == bot_id
    assert sent["content"] == "hello there"
    assert bot_id in zulip.streams[ops]["subscribers"]
    await adapter.update_message(str(ops), ref, "hello again")
    assert zulip.messages[int(ref)]["content"] == "hello again"
    await adapter.delete_message(str(ops), ref)
    await adapter.stop()
    assert int(ref) not in zulip.messages
    assert _by(zulip, "PATCH", f"/api/v1/messages/{ref}") == [bot_id]


async def test_after_a_restart_an_edit_is_still_made_by_the_message_author(
    zulip: FakeZulip, icons: list[str]
) -> None:
    ops = zulip.add_stream("ops")
    adapter, heard = await _holding(zulip)
    await adapter.sync_agent_identities([NOTES])
    ref = await adapter.send_message(str(ops), NOTES.name, "before")
    await adapter.stop()
    restarted, _ = await _holding(zulip, heard.saved[-1])
    await restarted.sync_agent_identities([NOTES])
    assert ref is not None
    await restarted.update_message(str(ops), ref, "after")
    await restarted.stop()
    assert zulip.messages[int(ref)]["content"] == "after"


async def test_an_agents_own_post_is_not_heard_back(
    zulip: FakeZulip, icons: list[str]
) -> None:
    ops = zulip.add_stream("ops")
    adapter, heard = await _holding(zulip)
    await adapter.sync_agent_identities([NOTES])
    ref = await adapter.send_message(str(ops), NOTES.name, "said once")
    assert ref is not None
    await until(lambda: int(ref) not in zulip.unread)
    zulip.post(PERSON, ops, "said once", "and a reply")
    await until(lambda: len(heard.messages) == 1)
    await adapter.stop()
    assert [m.content for m in heard.messages] == ["and a reply"]
    assert heard.edited == []


async def test_a_post_from_the_agents_bot_before_it_is_known_is_not_heard_back(
    zulip: FakeZulip, icons: list[str]
) -> None:
    """An agent's bot is known by its address, so what it posted while no
    process was listening is not relayed back as a person's words."""
    ops = zulip.add_stream("ops")
    holder, heard = await _holding(zulip)
    await holder.sync_agent_identities([NOTES])
    await holder.stop()
    bot_id = zulip.agent_bot("Notes Helper")["user_id"]
    zulip.post(bot_id, ops, "missed", "while nobody listened")
    zulip.post(PERSON, ops, "missed", "and a person")
    again, heard = await _holding(zulip, heard.saved[-1], config=CONFIG)
    await until(lambda: len(heard.messages) == 1)
    await again.stop()
    assert [m.content for m in heard.messages] == ["and a person"]


async def test_a_file_is_uploaded_by_the_agents_bot_so_its_post_holds_it(
    zulip: FakeZulip, icons: list[str]
) -> None:
    ops = zulip.add_stream("ops")
    adapter, _ = await _holding(zulip)
    await adapter.sync_agent_identities([NOTES])
    ref = await adapter.send_attachment(
        str(ops), NOTES.name, "notes.txt", "text/plain", b"x", "the notes"
    )
    await adapter.stop()
    bot_id = zulip.agent_bot("Notes Helper")["user_id"]
    assert _by(zulip, "POST", "/api/v1/user_uploads") == [bot_id]
    assert ref is not None and int(ref) in zulip.attached


async def test_where_its_bot_cant_join_a_private_channel_the_agent_posts_through_the_switch_bot(
    zulip: FakeZulip, icons: list[str], caplog: pytest.LogCaptureFixture
) -> None:
    ops = zulip.add_stream("ops", private=True)
    lobby = zulip.add_stream("lobby")
    zulip.members_add_subscribers = False
    adapter, _ = await _holding(zulip)
    await adapter.sync_agent_identities([NOTES])
    with caplog.at_level(logging.WARNING):
        private = await adapter.send_message(str(ops), NOTES.name, "in private")
        public = await adapter.send_message(str(lobby), NOTES.name, "in public")
    await adapter.stop()
    bot_id = zulip.agent_bot("Notes Helper")["user_id"]
    assert private is not None and public is not None
    assert zulip.messages[int(private)]["sender_id"] == BOT_ID
    assert zulip.messages[int(private)]["content"] == "**Notes Helper:** in private"
    assert zulip.messages[int(public)]["sender_id"] == bot_id
    assert "through the Switch bot" in caplog.text


async def test_a_bot_zulip_no_longer_takes_hands_the_post_to_the_switch_bot(
    zulip: FakeZulip, icons: list[str]
) -> None:
    ops = zulip.add_stream("ops")
    adapter, _ = await _holding(zulip)
    await adapter.sync_agent_identities([NOTES])
    bot_id = zulip.agent_bot("Notes Helper")["user_id"]
    zulip.keys[bot_id] = "regenerated"
    fallback = await adapter.send_message(str(ops), NOTES.name, "still said")
    await adapter.sync_agent_identities([NOTES])
    back = await adapter.send_message(str(ops), NOTES.name, "as myself again")
    attention = await adapter.attention()
    await adapter.stop()
    assert fallback is not None and back is not None
    assert zulip.messages[int(fallback)]["sender_id"] == BOT_ID
    assert zulip.messages[int(fallback)]["content"] == "**Notes Helper:** still said"
    assert zulip.messages[int(back)]["sender_id"] == bot_id
    assert attention is None


async def test_the_switch_bots_own_posts_in_a_dm_stay_its_own(
    zulip: FakeZulip, icons: list[str]
) -> None:
    adapter, _ = await _holding(zulip)
    await adapter.sync_agent_identities([NOTES])
    ref = await adapter.send_message(f"dm:{PERSON}", NOTES.name, "privately")
    await adapter.stop()
    assert ref is not None and zulip.messages[int(ref)]["sender_id"] == BOT_ID


async def test_adding_agents_to_a_channel_adds_their_bots(
    zulip: FakeZulip, icons: list[str]
) -> None:
    ops = zulip.add_stream("ops", private=True)
    adapter, heard = await _holding(zulip)
    await adapter.sync_agent_identities([NOTES, DEPLOYER])
    await adapter.add_agents_to_channel(str(ops), [NOTES.name, DEPLOYER.name])
    await adapter.stop()
    added = {zulip.agent_bot(name)["user_id"] for name in ("Notes Helper", "deployer")}
    assert added <= zulip.streams[ops]["subscribers"]
    assert heard.user_joins == []
    members = await _members(zulip, ops)
    assert added.isdisjoint(members)


async def _members(zulip: FakeZulip, stream_id: int) -> set[int]:
    adapter, heard = make_adapter(None, listening=False)
    await start(adapter, heard)
    listed = await adapter.list_channel_members(str(stream_id))
    await adapter.stop()
    assert listed is not None
    return {int(user_id) for user_id in listed.members}


# ── Mentions ─────────────────────────────────────────────────────────────────


async def test_a_mention_of_an_agents_bot_reaches_the_agent(
    zulip: FakeZulip, icons: list[str]
) -> None:
    ops = zulip.add_stream("ops", members=(PERSON,))
    adapter, heard = await _holding(zulip)
    await adapter.sync_agent_identities([NOTES])
    bot_id = zulip.agent_bot("Notes Helper")["user_id"]
    zulip.post(PERSON, ops, "ask", f"@**Notes Helper|{bot_id}** summarise please")
    zulip.post(PERSON, ops, "ask", "@**Notes Helper** and this")
    await until(lambda: len(heard.messages) == 2)
    await adapter.stop()
    assert [m.content for m in heard.messages] == [
        "@notes-helper summarise please",
        "@notes-helper and this",
    ]


async def test_an_agents_name_in_a_post_mentions_its_bot(
    zulip: FakeZulip, icons: list[str]
) -> None:
    ops = zulip.add_stream("ops")
    adapter, _ = await _holding(zulip)
    await adapter.sync_agent_identities([NOTES, DEPLOYER])
    ref = await adapter.send_message(
        str(ops), DEPLOYER.name, "@notes-helper and @Notes Helper, take this"
    )
    await adapter.stop()
    bot_id = zulip.agent_bot("Notes Helper")["user_id"]
    assert ref is not None
    assert zulip.messages[int(ref)]["content"] == (
        f"@**|{bot_id}** and @**|{bot_id}**, take this"
    )


# ── Polls and marks ──────────────────────────────────────────────────────────


async def test_an_agents_poll_is_its_bots_and_retitled_by_it(
    zulip: FakeZulip, icons: list[str]
) -> None:
    ops = zulip.add_stream("ops")
    adapter, heard = await _holding(zulip)
    await adapter.sync_agent_identities([NOTES])
    bot_id = zulip.agent_bot("Notes Helper")["user_id"]
    root = zulip.post(PERSON, ops, "deploys", "please run the tests")
    reference = RequestReference(token="tok-1", handle="R7")
    request = open_request()
    ref = await adapter.post_rich(
        str(ops), NOTES.name, RequestCard(request, reference), str(root)
    )
    closed = request.model_copy(update={"state": "closed"})
    await adapter.update_rich(
        str(ops), NOTES.name, ref, RequestCard(closed, reference), str(root)
    )
    await adapter.stop()
    poll = zulip.messages[int(ref)]
    assert poll["sender_id"] == bot_id
    assert poll["content"].startswith("/poll Run project tests\n")
    assert _by(zulip, "POST", "/api/v1/submessage") == [bot_id]
    stored = heard.saved[-1]["polls"]
    assert isinstance(stored, dict) and stored[ref]["by"] == bot_id


async def test_an_agent_marks_a_message_as_its_own_bot_and_its_limit_is_its_own(
    zulip: FakeZulip, icons: list[str]
) -> None:
    ops = zulip.add_stream("ops")
    adapter, _ = await _holding(zulip)
    await adapter.sync_agent_identities([NOTES, DEPLOYER])
    notes_id = zulip.agent_bot("Notes Helper")["user_id"]
    deployer_id = zulip.agent_bot("deployer")["user_id"]
    first = zulip.post(PERSON, ops, "t", "one")
    second = zulip.post(PERSON, ops, "t", "two")
    zulip.fail(
        "POST",
        f"/api/v1/messages/{first}/reactions",
        lambda: rate_limited(30),
        when=lambda request: zulip.caller_of(request) == notes_id,
    )
    with pytest.raises(ZulipReactionsRateLimited):
        await adapter.mark_activity(
            str(ops), str(first), agent_name=NOTES.name, mark="working", on=True
        )
    with pytest.raises(ZulipReactionsRateLimited):
        await adapter.mark_activity(
            str(ops), str(second), agent_name=NOTES.name, mark="working", on=True
        )
    await adapter.mark_activity(
        str(ops), str(second), agent_name=DEPLOYER.name, mark="working", on=True
    )
    await adapter.stop()
    assert zulip.reactions[second] == {(deployer_id, "eyes")}


# ── Setting the owner up ─────────────────────────────────────────────────────


async def test_the_setup_check_names_the_agent_bots_owner(zulip: FakeZulip) -> None:
    check = await ZulipAdapter.check_setup(
        OWNER_CONFIG, outbound_policy=OutboundPolicy.parse("")
    )
    assert check.agent_bots_owner_name == "Bot Owner"


async def test_a_guest_or_a_bot_is_refused_as_the_agent_bots_owner(
    zulip: FakeZulip,
) -> None:
    zulip.users[OWNER_ID]["role"] = 600
    with pytest.raises(BridgeCredentialError) as guest:
        await ZulipAdapter.verify_credentials(
            OWNER_CONFIG, outbound_policy=OutboundPolicy.parse("")
        )
    assert str(guest.value) == setup.OWNER_IS_A_GUEST

    zulip.add_user(13, "Some Bot", email="some-bot@zulip.example.com", is_bot=True)
    zulip.keys[13] = "some-bot-key"
    with pytest.raises(BridgeCredentialError) as bot:
        await ZulipAdapter.verify_credentials(
            {
                **OWNER_CONFIG,
                "owner_email": "some-bot@zulip.example.com",
                "owner_api_key": "some-bot-key",
            },
            outbound_policy=OutboundPolicy.parse(""),
        )
    assert str(bot.value) == setup.OWNER_IS_A_BOT


async def test_the_agent_bots_owner_owns_the_switch_bot_or_is_an_admin(
    zulip: FakeZulip,
) -> None:
    someone = zulip.add_user(14, "Someone Else", email="someone@zulip.example.com")
    zulip.keys[someone] = "someone-key"
    config = {
        **OWNER_CONFIG,
        "owner_email": "someone@zulip.example.com",
        "owner_api_key": "someone-key",
    }
    with pytest.raises(BridgeCredentialError) as member:
        await ZulipAdapter.verify_credentials(
            config, outbound_policy=OutboundPolicy.parse("")
        )
    assert str(member.value) == setup.OWNER_NOT_ALLOWED
    with pytest.raises(BridgeCredentialError):
        await ZulipAdapter.check_setup(config, outbound_policy=OutboundPolicy.parse(""))

    zulip.users[someone]["role"] = 200
    check = await ZulipAdapter.check_setup(
        config, outbound_policy=OutboundPolicy.parse("")
    )
    assert check.agent_bots_owner_name == "Someone Else"
    zulip.users[someone]["role"] = 100
    await ZulipAdapter.verify_credentials(
        config, outbound_policy=OutboundPolicy.parse("")
    )


async def test_a_wrong_owner_key_is_refused_in_a_sentence(zulip: FakeZulip) -> None:
    with pytest.raises(BridgeCredentialError) as refused:
        await ZulipAdapter.verify_credentials(
            {**OWNER_CONFIG, "owner_api_key": "wrong"},
            outbound_policy=OutboundPolicy.parse(""),
        )
    assert str(refused.value) == setup.OWNER_WRONG_KEY


def test_another_owner_needs_its_key_again() -> None:
    current = dict(OWNER_CONFIG)
    assert (
        ZulipAdapter.edit_needs_credentials(
            current, {"owner_email": "someone@zulip.example.com"}
        )
        == OWNER_KEY_NEEDED
    )
    assert (
        ZulipAdapter.edit_needs_credentials(
            current,
            {"owner_email": "someone@zulip.example.com", "owner_api_key": "key"},
        )
        is None
    )
    assert (
        ZulipAdapter.edit_needs_credentials(
            current, {"owner_email": None, "owner_api_key": None}
        )
        is None
    )
    assert ZulipAdapter.edit_needs_credentials(CONFIG, {"owner_email": None}) is None


async def test_no_request_carries_a_bots_key_in_its_form(
    zulip: FakeZulip, icons: list[str]
) -> None:
    ops = zulip.add_stream("ops")
    adapter, _ = await _holding(zulip)
    await adapter.sync_agent_identities([NOTES])
    await adapter.send_message(str(ops), NOTES.name, "hello")
    await adapter.stop()
    keys = set(zulip.keys.values())
    assert not any(
        key in value
        for r in zulip.requests
        for value in form(r).values()
        for key in keys
    )


async def test_an_owner_who_may_not_make_bots_is_the_connections_attention(
    zulip: FakeZulip, icons: list[str]
) -> None:
    zulip.users[OWNER_ID]["role"] = 600
    adapter, _ = await _holding(zulip)
    failures = await adapter.sync_agent_identities([NOTES])
    attention = await adapter.attention()
    await adapter.stop()
    assert [name for name, _ in failures] == ["notes-helper"]
    assert attention is not None and "Insufficient permission" in attention


async def test_a_dm_to_an_agents_bot_is_answered_with_where_it_listens(
    zulip: FakeZulip, icons: list[str]
) -> None:
    """Switch hears through its own bot alone, so a DM to an agent's bot
    would go unanswered: it is pointed elsewhere, once in a while for each
    sender, and marked read either way."""
    adapter, heard = await _holding(zulip)
    await adapter.sync_agent_identities([NOTES])
    bot_id = zulip.agent_bot("Notes Helper")["user_id"]
    zulip.dm_to(PERSON, (bot_id,), "are you there?")
    adapter.agent_dm_seconds = 0.01
    adapter.set_listening(False)
    adapter.set_listening(True)
    await until(lambda: not zulip.dm_unread.get(bot_id))
    zulip.dm_to(PERSON, (bot_id,), "hello?")
    await until(lambda: not zulip.dm_unread.get(bot_id))
    await adapter.stop()
    pointers = [
        m
        for m in zulip.messages.values()
        if m["sender_id"] == bot_id and m["type"] == "private"
    ]
    assert len(pointers) == 1
    assert "Mention me in a channel" in pointers[0]["content"]
    assert {r["id"] for r in pointers[0]["display_recipient"]} == {bot_id, PERSON}
    assert heard.messages == []
