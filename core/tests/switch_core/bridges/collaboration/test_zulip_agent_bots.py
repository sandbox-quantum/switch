"""One Zulip bot per agent, made with the connection's owner account, against
`FakeZulip`: each agent posts, edits, votes and reacts as its own bot, and
falls back to the Switch bot, named, wherever its bot can't."""

from __future__ import annotations

import asyncio
import logging
import time
import uuid
from dataclasses import replace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core.bridges.collaboration.adapter import (
    AgentIdentity,
    AgentIdentityConflict,
    AgentPresentation,
    RequestCard,
    RichContentFailed,
    RichContentWedged,
    TurnActivity,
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
from switch_core.bridges.collaboration.zulip.agent_bots import (
    AgentBotElsewhere,
    bot_name,
    named_as,
    numbered,
)
from switch_core.bridges.collaboration.zulip.client import Pace, ZulipError
from switch_core.bridges.collaboration.zulip.config import (
    NAME_LIMIT,
    ZulipConnectionConfig,
)
from switch_core.outbound import OutboundPolicy
from switch_core.tenant_context import tenant_scope

from .session_fixtures import _turn, open_request
from .test_bridge_workspace_claims import _tenant
from .test_platform_token_checks import _service
from .zulip_fakes import (
    ADMIN,
    BOT_ID,
    CONFIG,
    OWNER_CONFIG,
    OWNER_ID,
    SERVER,
    FakeZulip,
    Heard,
    error,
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
    already in line costs a look at the owner and one listing of its bots and
    no more; and a restart gives no bot its picture again."""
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
    assert again == [("GET", "/api/v1/users/me"), ("GET", "/api/v1/bots")]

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


async def test_a_name_another_account_holds_is_numbered_until_it_is_free(
    zulip: FakeZulip, icons: list[str]
) -> None:
    """Zulip gives a name to one active account only: the agent's bot is
    told apart by a number, posts as itself under it, and takes the name as
    it is once the account holding it lets it go."""
    ops = zulip.add_stream("ops")
    zulip.add_user(12, "Notes Helper")
    adapter, _ = await _holding(zulip)
    failures = await adapter.sync_agent_identities([NOTES])
    bot_id = zulip.agent_bot("Notes Helper (2)")["user_id"]
    told_apart = await adapter.send_message(str(ops), NOTES.name, "told apart")
    zulip.users[12]["is_active"] = False
    again = await adapter.sync_agent_identities([NOTES])
    plain = await adapter.send_message(str(ops), NOTES.name, "as it is")
    await adapter.stop()
    assert failures == [] and again == []
    for ref in (told_apart, plain):
        assert ref is not None and zulip.messages[int(ref)]["sender_id"] == bot_id
    assert zulip.messages[int(told_apart)]["content"] == "told apart"
    assert zulip.users[bot_id]["full_name"] == "Notes Helper"


async def test_a_numbered_bot_zulip_wont_give_its_name_back_stays_numbered(
    zulip: FakeZulip, icons: list[str]
) -> None:
    """The name looked free and Zulip still refused it: the bot keeps posting
    as itself, numbered, and nothing fails."""
    ops = zulip.add_stream("ops")
    zulip.add_user(12, "Notes Helper")
    adapter, _ = await _holding(zulip)
    await adapter.sync_agent_identities([NOTES])
    bot_id = zulip.agent_bot("Notes Helper (2)")["user_id"]
    zulip.users[12]["is_active"] = False
    zulip.fail(
        "PATCH",
        f"/api/v1/bots/{bot_id}",
        lambda: error("BAD_REQUEST", "Name is already in use."),
    )
    again = await adapter.sync_agent_identities([NOTES])
    ref = await adapter.send_message(str(ops), NOTES.name, "still me")
    await adapter.stop()
    assert again == []
    assert zulip.users[bot_id]["full_name"] == "Notes Helper (2)"
    assert ref is not None and zulip.messages[int(ref)]["sender_id"] == bot_id


async def test_the_lowest_free_number_is_taken(
    zulip: FakeZulip, icons: list[str]
) -> None:
    zulip.add_user(12, "Notes Helper")
    zulip.add_user(13, "Notes Helper (2)")
    adapter, _ = await _holding(zulip)
    failures = await adapter.sync_agent_identities([NOTES])
    await adapter.stop()
    assert failures == []
    assert zulip.agent_bot("Notes Helper (3)")["is_active"]


async def test_a_rename_to_a_name_another_account_holds_numbers_the_bot(
    zulip: FakeZulip, icons: list[str]
) -> None:
    """The rename goes ahead in Switch and the agent keeps posting as its
    own bot, numbered."""
    ops = zulip.add_stream("ops")
    adapter, _ = await _holding(zulip)
    await adapter.sync_agent_identities([NOTES])
    bot_id = zulip.agent_bot("Notes Helper")["user_id"]
    zulip.add_user(12, "Scribe")
    renamed = replace(NOTES, name="scribe", display_name="Scribe")
    await adapter.rename_agent_identity(NOTES.name, renamed)
    ref = await adapter.send_message(str(ops), "scribe", "who am I")
    await adapter.stop()
    assert zulip.users[bot_id]["full_name"] == "Scribe (2)"
    assert ref is not None and zulip.messages[int(ref)]["sender_id"] == bot_id


async def test_a_deactivated_bot_whose_name_was_taken_since_comes_back_numbered(
    zulip: FakeZulip, icons: list[str]
) -> None:
    """Zulip brings a bot back only under a name no active account holds,
    and lets its owner rename a deactivated one: renamed first, then
    brought back, the same account as before."""
    adapter, _ = await _holding(zulip)
    await adapter.sync_agent_identities([NOTES])
    bot_id = zulip.agent_bot("Notes Helper")["user_id"]
    await adapter.remove_agent_identity(NOTES)
    zulip.add_user(12, "Notes Helper")
    await adapter.create_agent_identity(NOTES)
    await adapter.stop()
    assert zulip.users[bot_id]["is_active"]
    assert zulip.users[bot_id]["full_name"] == "Notes Helper (2)"
    assert len(zulip.agent_bots()) == 1


async def test_every_numbered_name_held_leaves_the_agent_on_the_switch_bot(
    zulip: FakeZulip, icons: list[str]
) -> None:
    """Said as the agent's failure, and it posts through the Switch bot with
    its name at the head."""
    ops = zulip.add_stream("ops")
    zulip.add_user(12, "Notes Helper")
    for number in range(2, 51):
        zulip.add_user(100 + number, numbered("Notes Helper", number))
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


def test_a_numbered_name_fits_zulips_limit_and_reads_as_the_agents() -> None:
    long = replace(NOTES, display_name="N" * NAME_LIMIT)
    told_apart = numbered(bot_name(long), 12)
    assert len(told_apart) == NAME_LIMIT
    assert told_apart.endswith("N (12)")
    assert named_as(told_apart, long)
    assert named_as("Notes Helper (2)", NOTES)
    assert not named_as("Notes Helper (1)", NOTES)
    assert not named_as("Notes Helper (51)", NOTES)
    assert not named_as("Notes Helper (2) (2)", NOTES)
    assert not named_as("Scribe (2)", NOTES)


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


@pytest.mark.parametrize("syncing", ["retry", "sync"])
async def test_an_agent_removed_while_its_bots_are_synced_stays_removed(
    zulip: FakeZulip, icons: list[str], monkeypatch: pytest.MonkeyPatch, syncing: str
) -> None:
    """A sync, or the watch's retry, that read the agents before one was
    removed would otherwise bring its bot back."""
    adapter, _ = await _holding(zulip)
    await adapter.sync_agent_identities([NOTES])
    keeping = asyncio.Event()
    go_on = asyncio.Event()
    keep = adapter._keep_agent_bot

    async def held(agent: AgentIdentity, roster: Any) -> None:
        keeping.set()
        await go_on.wait()
        await keep(agent, roster)

    monkeypatch.setattr(adapter, "_keep_agent_bot", held)
    adapter._agent_bots_retry_at = time.monotonic() - 1
    retry = asyncio.create_task(
        adapter._retry_agent_bots()
        if syncing == "retry"
        else adapter.sync_agent_identities([NOTES])
    )
    await asyncio.wait_for(keeping.wait(), 5)
    removing = asyncio.create_task(adapter.remove_agent_identity(NOTES))
    await asyncio.sleep(0.01)
    go_on.set()
    await asyncio.wait_for(asyncio.gather(retry, removing), 5)
    await adapter.stop()
    assert zulip.agent_bot("Notes Helper")["is_active"] is False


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


async def test_bots_another_connection_keeps_are_left_alone(
    zulip: FakeZulip, icons: list[str]
) -> None:
    """Another Switch sharing the owner account may post as them."""
    other, _ = await _holding(zulip)
    await other.sync_agent_identities([DEPLOYER])
    await other.stop()
    adapter, _ = await _holding(zulip)
    await adapter.sync_agent_identities([NOTES])
    await adapter.stop()
    assert zulip.agent_bot("deployer")["is_active"] is True
    assert not zulip.sent(
        "DELETE", f"/api/v1/bots/{zulip.agent_bot('deployer')['user_id']}"
    )


async def test_the_bot_of_an_agent_deleted_unseen_is_deactivated_at_the_next_sync(
    zulip: FakeZulip, icons: list[str]
) -> None:
    """An agent deleted while no process held the bridge, or in another
    process, reaches this one only as an agent missing from the sync: the
    bot this connection kept for it is deactivated then, and only that one."""
    adapter, heard = await _holding(zulip)
    await adapter.sync_agent_identities([NOTES, DEPLOYER])
    await adapter.stop()
    restarted, again = await _holding(zulip, heard.saved[-1])
    assert await restarted.sync_agent_identities([NOTES]) == []
    await restarted.sync_agent_identities([NOTES])
    await restarted.stop()
    deployer_id = zulip.agent_bot("deployer")["user_id"]
    assert zulip.users[deployer_id]["is_active"] is False
    assert len(zulip.sent("DELETE", f"/api/v1/bots/{deployer_id}")) == 1
    assert zulip.agent_bot("Notes Helper")["is_active"] is True
    assert again.saved[-1]["agent_bots"] == [NOTES.agent_id]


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


async def test_agents_bots_join_a_channel_renamed_since_it_was_read(
    zulip: FakeZulip, icons: list[str]
) -> None:
    """Zulip subscribes by name, and makes a new channel of a name no
    channel has: so the bots join by the name Zulip has now."""
    ops = zulip.add_stream("ops")
    adapter, _ = await _holding(zulip)
    await adapter.sync_agent_identities([NOTES])
    await adapter._stream(ops)
    zulip.streams[ops]["name"] = "operations"
    await adapter.add_agents_to_channel(str(ops), [NOTES.name])
    await adapter.stop()
    assert (
        zulip.agent_bot("Notes Helper")["user_id"] in zulip.streams[ops]["subscribers"]
    )
    assert [s["name"] for s in zulip.streams.values()] == ["operations"]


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


async def test_a_mention_by_id_alone_reaches_switch_by_name(
    zulip: FakeZulip, icons: list[str]
) -> None:
    """Switch writes its mentions by id alone (`@**|id**`), so a person's
    post holds them where it quotes or copies an agent's: an agent's bot
    reads as the agent, silent or not, and a person by their name."""
    ops = zulip.add_stream("ops", members=(PERSON,))
    adapter, heard = await _holding(zulip)
    await adapter.sync_agent_identities([NOTES])
    bot_id = zulip.agent_bot("Notes Helper")["user_id"]
    zulip.post(PERSON, ops, "ask", f"@**|{bot_id}** answer @**|{PERSON}**")
    zulip.post(PERSON, ops, "ask", f"@_**|{bot_id}** said so")
    await until(lambda: len(heard.messages) == 2)
    await adapter.stop()
    assert [m.content for m in heard.messages] == [
        "@notes-helper answer @Test Person",
        "notes-helper said so",
    ]


async def test_a_quote_of_an_agents_post_doesnt_address_who_it_mentions(
    zulip: FakeZulip, icons: list[str]
) -> None:
    """A quote-reply copies the agent's post, its mentions by id included,
    and Zulip silences every mention in a quote: the agent it mentioned is
    named, not addressed."""
    ops = zulip.add_stream("ops", members=(PERSON,))
    adapter, heard = await _holding(zulip)
    await adapter.sync_agent_identities([NOTES, DEPLOYER])
    notes = zulip.agent_bot("Notes Helper")["user_id"]
    deployer = zulip.agent_bot("deployer")["user_id"]
    zulip.post(
        PERSON,
        ops,
        "ask",
        f"@**|{deployer}** about this:\n```quote\n@**|{notes}** can you review?\n```",
    )
    await until(lambda: len(heard.messages) == 1)
    await adapter.stop()
    assert heard.messages[0].content == (
        "@deployer about this:\n```quote\nnotes-helper can you review?\n```"
    )


async def test_a_topic_named_from_a_caption_reads_as_the_post_does(
    zulip: FakeZulip, icons: list[str]
) -> None:
    """A caption reaches the adapter as the agent wrote it: its topic is
    named from it as Zulip shows it, a person it mentions left out."""
    ops = zulip.add_stream("ops")
    adapter, _ = await _holding(zulip)
    adapter.prime_mention_targets({"Test Person": str(PERSON)})
    await adapter.send_message(
        str(ops), "deployer", "@Test Person here's the report", None
    )
    await adapter.stop()
    assert zulip.posted()[-1]["topic"] == "here's the report"


async def test_a_topic_an_agent_starts_names_the_agent_it_mentions(
    zulip: FakeZulip, icons: list[str]
) -> None:
    """A topic is plain text, so a mention by id in its first line would
    show there as `@|id`: it reads as the agent's `@name`, as written."""
    ops = zulip.add_stream("ops")
    adapter, _ = await _holding(zulip)
    await adapter.sync_agent_identities([NOTES, DEPLOYER])
    content = adapter.translate_outbound(
        "Hi! Mention @notes-helper to get my attention."
    )
    ref = await adapter.send_message(str(ops), DEPLOYER.name, content)
    await adapter.stop()
    bot_id = zulip.agent_bot("Notes Helper")["user_id"]
    assert ref is not None
    message = zulip.messages[int(ref)]
    assert message["content"] == f"Hi! Mention @**|{bot_id}** to get my attention."
    assert message["subject"] == "Hi! Mention @notes-helper to get my attention."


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


async def test_marks_are_the_switch_bots_whichever_bot_the_agent_posts_as(
    zulip: FakeZulip, icons: list[str]
) -> None:
    """Zulip lets only the account that added a reaction remove it, so one
    account marks for every agent: one agent's 👀 is gone when another's turn
    ends, and a limit on it holds every mark back."""
    ops = zulip.add_stream("ops")
    adapter, _ = await _holding(zulip)
    await adapter.sync_agent_identities([NOTES, DEPLOYER])
    first = zulip.post(PERSON, ops, "t", "one")
    second = zulip.post(PERSON, ops, "t", "two")
    await adapter.mark_activity(
        str(ops), str(first), agent_name=NOTES.name, mark="working", on=True
    )
    assert zulip.reactions[first] == {(BOT_ID, "eyes")}
    await adapter.mark_activity(
        str(ops), str(first), agent_name=DEPLOYER.name, mark="working", on=False
    )
    assert not zulip.reactions.get(first)
    zulip.fail("POST", f"/api/v1/messages/{second}/reactions", lambda: rate_limited(30))
    with pytest.raises(ZulipReactionsRateLimited):
        await adapter.mark_activity(
            str(ops), str(second), agent_name=NOTES.name, mark="working", on=True
        )
    with pytest.raises(ZulipReactionsRateLimited):
        await adapter.mark_activity(
            str(ops), str(first), agent_name=DEPLOYER.name, mark="working", on=True
        )
    await adapter.stop()
    assert _by(zulip, "POST", f"/api/v1/messages/{first}/reactions") == [BOT_ID]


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


def test_only_turning_agent_bots_off_needs_nothing_from_zulip() -> None:
    off = {**OWNER_CONFIG, "owner_email": None, "owner_api_key": None}
    assert not ZulipAdapter.edit_needs_platform_check(OWNER_CONFIG, off)
    assert ZulipAdapter.edit_needs_platform_check(OWNER_CONFIG, dict(OWNER_CONFIG))
    assert ZulipAdapter.edit_needs_platform_check(CONFIG, off)
    assert ZulipAdapter.edit_needs_platform_check(CONFIG, dict(OWNER_CONFIG))
    assert ZulipAdapter.edit_needs_platform_check(
        OWNER_CONFIG, {**off, "api_key": "another-key"}
    )
    assert ZulipAdapter.edit_needs_platform_check(
        OWNER_CONFIG, {**OWNER_CONFIG, "owner_api_key": "another-owner-key"}
    )


async def test_agent_bots_turn_off_while_zulip_refuses_the_switch_bot(
    zulip: FakeZulip,
    session_factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A Switch bot whose key was regenerated is the time someone wants the
    agents off their own bots; anything more is still checked."""
    zulip.keys[BOT_ID] = "regenerated-key"
    config = MagicMock()
    config.outbound_policy.check_url = AsyncMock()
    service = _service(session_factory, config)
    service.register_adapter("zulip", ZulipAdapter, ZulipConnectionConfig)
    off = {**OWNER_CONFIG, "owner_email": None, "owner_api_key": None}

    with tenant_scope(await _tenant(session_factory)):
        await service.check_edited_connection_config(
            bridge_id="the-edited-bridge",
            bridge_type="zulip",
            current=OWNER_CONFIG,
            connection_config=off,
        )
        assert zulip.requests == []

        with pytest.raises(BridgeCredentialError) as turned_on:
            await service.check_edited_connection_config(
                bridge_id="the-edited-bridge",
                bridge_type="zulip",
                current=CONFIG,
                connection_config=dict(OWNER_CONFIG),
            )
        assert str(turned_on.value) == setup.WRONG_KEY
        with pytest.raises(BridgeCredentialError) as another_key:
            await service.check_edited_connection_config(
                bridge_id="the-edited-bridge",
                bridge_type="zulip",
                current=OWNER_CONFIG,
                connection_config={**off, "api_key": "another-key"},
            )
        assert str(another_key.value) == setup.WRONG_KEY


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
    """The organization lets only some people make bots."""
    zulip.fail(
        "POST", "/api/v1/bots", lambda: error("BAD_REQUEST", "Insufficient permission")
    )
    adapter, _ = await _holding(zulip)
    failures = await adapter.sync_agent_identities([NOTES])
    attention = await adapter.attention()
    await adapter.stop()
    assert [name for name, _ in failures] == ["notes-helper"]
    assert attention is not None and "Insufficient permission" in attention


async def test_an_owner_no_longer_allowed_is_found_at_the_next_sync(
    zulip: FakeZulip, icons: list[str]
) -> None:
    """The owner rule the setup check applies holds at every sync: an admin
    who owned the agents' bots and is one no more, and owns not the Switch
    bot, leaves every agent on the Switch bot, said as the attention, until
    Zulip says otherwise again."""
    ops = zulip.add_stream("ops")
    zulip.users[BOT_ID]["bot_owner_id"] = PERSON
    zulip.users[OWNER_ID]["role"] = 200
    adapter, _ = await _holding(zulip)
    assert await adapter.sync_agent_identities([NOTES]) == []
    zulip.users[OWNER_ID]["role"] = 400
    adapter.agent_bots_retry_seconds = 0.0
    failures = await adapter.sync_agent_identities([NOTES])
    attention = await adapter.attention()
    demoted = await adapter.send_message(str(ops), NOTES.name, "through the bot")
    zulip.users[OWNER_ID]["role"] = 200
    adapter.agent_dm_seconds = 0.01
    adapter.set_listening(False)
    adapter.set_listening(True)
    await until(lambda: adapter._agent_bots_problem is None)
    restored = await adapter.send_message(str(ops), NOTES.name, "as myself")
    await adapter.stop()
    assert [name for name, _ in failures] == ["notes-helper"]
    assert attention is not None and attention.startswith(setup.OWNER_NOT_ALLOWED)
    assert demoted is not None and zulip.messages[int(demoted)]["sender_id"] == BOT_ID
    bot_id = zulip.agent_bot("Notes Helper")["user_id"]
    assert restored is not None
    assert zulip.messages[int(restored)]["sender_id"] == bot_id


async def test_an_owner_key_revoked_leaves_every_agent_on_the_switch_bot(
    zulip: FakeZulip, icons: list[str]
) -> None:
    """The owner's key regenerated in Zulip refuses the owner: as the
    attention says, every agent posts through the Switch bot, even where its
    own bot's key still works."""
    ops = zulip.add_stream("ops")
    adapter, _ = await _holding(zulip)
    await adapter.sync_agent_identities([NOTES])
    zulip.keys[OWNER_ID] = "regenerated"
    failures = await adapter.sync_agent_identities([NOTES])
    attention = await adapter.attention()
    ref = await adapter.send_message(str(ops), NOTES.name, "through the bot")
    await adapter.stop()
    assert [name for name, _ in failures] == ["notes-helper"]
    assert attention is not None and attention.startswith("Switch can't make")
    assert ref is not None and zulip.messages[int(ref)]["sender_id"] == BOT_ID


async def test_an_agent_whose_bot_zulip_failed_to_make_is_tried_again(
    zulip: FakeZulip, icons: list[str]
) -> None:
    """A bot Zulip failed to make for a moment is made at the next try,
    without waiting for the bridge to restart or an agent to change."""
    ops = zulip.add_stream("ops")
    zulip.fail(
        "POST",
        "/api/v1/bots",
        lambda: error("INTERNAL_SERVER_ERROR", "Server error", status=500),
    )
    adapter, _ = await _holding(zulip)
    adapter.agent_bots_retry_seconds = 0.0
    failures = await adapter.sync_agent_identities([NOTES])
    adapter.agent_dm_seconds = 0.01
    adapter.set_listening(False)
    adapter.set_listening(True)
    await until(lambda: NOTES.agent_id in adapter._kept_agent_bots)
    ref = await adapter.send_message(str(ops), NOTES.name, "made after all")
    await adapter.stop()
    assert [name for name, _ in failures] == ["notes-helper"]
    bot_id = zulip.agent_bot("Notes Helper")["user_id"]
    assert ref is not None and zulip.messages[int(ref)]["sender_id"] == bot_id


async def test_a_call_refused_for_the_rate_limit_is_made_again_after_the_wait(
    zulip: FakeZulip, icons: list[str]
) -> None:
    zulip.fail("POST", "/api/v1/bots", lambda: rate_limited(0.05), times=2)
    adapter, _ = await _holding(zulip)
    failures = await adapter.sync_agent_identities([NOTES])
    await adapter.stop()
    assert failures == []
    assert len(zulip.sent("POST", "/api/v1/bots")) == 3
    assert zulip.agent_bot("Notes Helper")["is_active"]


async def test_many_agents_bots_are_made_within_the_owners_rate_limit(
    zulip: FakeZulip, icons: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Every call the owner makes counts against its allowance, its person's
    own use of Zulip too: Switch leaves a tenth of it, waiting for it to be
    whole again, and is never refused, however many bots it makes."""
    monkeypatch.setattr(Pace, "margin_seconds", 0.01)
    zulip.limit(OWNER_ID, 20, 0.3)
    agents = _agents(30)
    adapter, _ = await _holding(zulip)
    failures = await adapter.sync_agent_identities(agents)
    await adapter.stop()
    assert failures == []
    assert sum(bot["is_active"] for bot in zulip.agent_bots().values()) == 30
    assert zulip.refused_for_rate == []


def _agents(count: int) -> list[AgentIdentity]:
    return [
        AgentIdentity(
            agent_id=str(uuid.UUID(int=number)),
            name=f"agent-{number}",
            description="",
            display_name=None,
        )
        for number in range(1, count + 1)
    ]


async def test_a_rate_limited_sync_is_tried_again_no_sooner_than_zulip_asked(
    zulip: FakeZulip, icons: list[str]
) -> None:
    """A wait longer than Zulip's window isn't waited out in the sync: the
    agent fails, and the sync is tried again once the wait is over."""
    zulip.fail("POST", "/api/v1/bots", lambda: rate_limited(120.0))
    adapter, _ = await _holding(zulip)
    adapter.agent_bots_retry_seconds = 0.0
    failures = await adapter.sync_agent_identities([NOTES])
    retry_at = adapter._agent_bots_retry_at
    await adapter.stop()
    assert [name for name, _ in failures] == ["notes-helper"]
    assert retry_at is not None and retry_at - time.monotonic() > 100


async def test_an_agent_made_while_a_sync_runs_keeps_its_bot(
    zulip: FakeZulip, icons: list[str]
) -> None:
    """The bots a sync deactivates are those kept for agents gone when it
    began: an agent made part way through is no agent gone."""
    adapter, _ = await _holding(zulip)
    gate = asyncio.Event()
    pictured = adapter.agent_icon_url

    async def slowly(name: str) -> str | None:
        if name == NOTES.name:
            await gate.wait()
        return await pictured(name)

    adapter.agent_icon_url = slowly  # type: ignore[method-assign]
    syncing = asyncio.create_task(adapter.sync_agent_identities([NOTES]))
    await until(lambda: NOTES.agent_id in adapter._kept_agent_bots)
    await adapter.create_agent_identity(DEPLOYER)
    gate.set()
    failures = await syncing
    await adapter.stop()
    assert failures == []
    assert zulip.agent_bot("deployer")["is_active"]
    assert DEPLOYER.agent_id in adapter._kept_agent_bots


async def test_an_agents_bot_another_account_owns_is_not_taken_over(
    zulip: FakeZulip, icons: list[str]
) -> None:
    """A bot at the agent's address that a former owner made, say, stays
    theirs even where the owner, an admin, could read its key: the agent
    posts through the Switch bot, and the attention names whose it is."""
    zulip.users[OWNER_ID]["role"] = 200
    zulip.users[PERSON]["role"] = 200
    zulip.add_user(
        30, "Notes Helper", email=NOTES_EMAIL, is_bot=True, bot_type=1, owner=PERSON
    )
    ops = zulip.add_stream("ops")
    adapter, _ = await _holding(zulip)
    failures = await adapter.sync_agent_identities([NOTES])
    attention = await adapter.attention()
    ref = await adapter.send_message(str(ops), NOTES.name, "through the bot")
    await adapter.stop()
    assert [(name, type(exc)) for name, exc in failures] == [
        ("notes-helper", AgentBotElsewhere)
    ]
    assert attention is not None and "belong to Test Person" in attention
    assert not zulip.sent("GET", "/api/v1/bots/30/api_key")
    assert ref is not None and zulip.messages[int(ref)]["sender_id"] == BOT_ID


async def test_an_admin_set_as_owner_is_given_the_earlier_owners_bots(
    zulip: FakeZulip, icons: list[str]
) -> None:
    """The agents' bots the connection made with an earlier owner move to an
    owner set later who is an organization admin: each agent goes on posting
    as its own bot, and the owners it made bots with are kept."""
    zulip.users[OWNER_ID]["role"] = ADMIN
    zulip.add_user(
        30, "Notes Helper", email=NOTES_EMAIL, is_bot=True, bot_type=1, owner=PERSON
    )
    zulip.keys[30] = "notes-helper-key"
    ops = zulip.add_stream("ops")
    state = {**listened_before(), "agent_bots_owners": [PERSON]}
    adapter, heard = await _holding(zulip, state)
    failures = await adapter.sync_agent_identities([NOTES])
    attention = await adapter.attention()
    ref = await adapter.send_message(str(ops), NOTES.name, "still me")
    await adapter.stop()
    assert failures == []
    assert attention is None
    assert zulip.users[30]["bot_owner_id"] == OWNER_ID
    assert ref is not None and zulip.messages[int(ref)]["sender_id"] == 30
    assert heard.saved[-1]["agent_bots_owners"] == [PERSON, OWNER_ID]


async def test_an_owner_set_later_who_isnt_an_admin_is_told_how_to_get_the_bots(
    zulip: FakeZulip, icons: list[str]
) -> None:
    """Only an organization admin may give a bot to another owner: an owner
    who isn't one leaves the earlier owner's bots where they are, and the
    attention says how to move them."""
    zulip.add_user(
        30, "Notes Helper", email=NOTES_EMAIL, is_bot=True, bot_type=1, owner=PERSON
    )
    state = {**listened_before(), "agent_bots_owners": [PERSON]}
    adapter, _ = await _holding(zulip, state)
    failures = await adapter.sync_agent_identities([NOTES])
    attention = await adapter.attention()
    await adapter.stop()
    assert [(name, type(exc)) for name, exc in failures] == [
        ("notes-helper", AgentBotElsewhere)
    ]
    assert attention is not None and "Set an organization admin" in attention
    assert zulip.users[30]["bot_owner_id"] == PERSON
    assert zulip.sent("PATCH", "/api/v1/bots/30") == []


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


async def test_new_groups_with_an_agents_bot_are_pointed_once_for_their_sender(
    zulip: FakeZulip, icons: list[str]
) -> None:
    """Every pointer is a post of the agent's bot to everyone in the group,
    which a person opening new groups with it must not be able to spend."""
    for user_id in (13, 14, 15):
        zulip.add_user(user_id, f"Person {user_id}")
    adapter, _ = await _holding(zulip)
    await adapter.sync_agent_identities([NOTES])
    bot_id = zulip.agent_bot("Notes Helper")["user_id"]
    for other in (13, 14, 15):
        zulip.dm_to(PERSON, (bot_id, other), "look at this")
    adapter.agent_dm_seconds = 0.01
    adapter.set_listening(False)
    adapter.set_listening(True)
    await until(lambda: not zulip.dm_unread.get(bot_id))
    await adapter.stop()
    pointers = [
        m
        for m in zulip.messages.values()
        if m["sender_id"] == bot_id and m["type"] == "private"
    ]
    assert len(pointers) == 1


async def test_a_process_that_lost_the_bridge_leaves_dms_to_agents_bots_alone(
    zulip: FakeZulip, icons: list[str]
) -> None:
    adapter, heard = await _holding(zulip)
    await adapter.sync_agent_identities([NOTES])
    bot_id = zulip.agent_bot("Notes Helper")["user_id"]
    zulip.dm_to(PERSON, (bot_id,), "are you there?")
    heard.holds = False
    adapter.agent_dm_seconds = 0.01
    adapter.set_listening(False)
    adapter.set_listening(True)
    await asyncio.sleep(0.1)
    await adapter.stop()
    assert zulip.dm_unread.get(bot_id)
    assert not [
        m
        for m in zulip.messages.values()
        if m["sender_id"] == bot_id and m["type"] == "private"
    ]


async def test_a_process_that_lost_the_bridge_tries_no_agent_bot_again(
    zulip: FakeZulip, icons: list[str]
) -> None:
    zulip.fail(
        "POST",
        "/api/v1/bots",
        lambda: error("INTERNAL_SERVER_ERROR", "Server error", status=500),
    )
    adapter, heard = await _holding(zulip)
    adapter.agent_bots_retry_seconds = 0.0
    await adapter.sync_agent_identities([NOTES])
    heard.holds = False
    adapter.agent_dm_seconds = 0.01
    adapter.set_listening(False)
    adapter.set_listening(True)
    await asyncio.sleep(0.1)
    await adapter.stop()
    assert NOTES.agent_id not in adapter._kept_agent_bots
    assert len(zulip.sent("POST", "/api/v1/bots")) == 1


async def test_a_process_that_loses_the_bridge_mid_round_answers_no_more_dms(
    zulip: FakeZulip, icons: list[str]
) -> None:
    adapter, heard = await _holding(zulip)
    await adapter.sync_agent_identities([NOTES])
    bot_id = zulip.agent_bot("Notes Helper")["user_id"]
    zulip.dm_to(PERSON, (bot_id,), "are you there?")

    def lost_while_retrying() -> httpx.Response:
        heard.holds = False
        return error("INTERNAL_SERVER_ERROR", "Server error", status=500)

    zulip.fail(
        "POST", "/api/v1/bots", lambda: error("INTERNAL_SERVER_ERROR", "", status=500)
    )
    adapter.agent_bots_retry_seconds = 0.0
    await adapter.sync_agent_identities([NOTES, DEPLOYER])
    zulip.fail("POST", "/api/v1/bots", lost_while_retrying)
    adapter.agent_dm_seconds = 0.01
    adapter.set_listening(False)
    adapter.set_listening(True)
    await until(lambda: not heard.holds)
    await asyncio.sleep(0.1)
    await adapter.stop()
    assert zulip.dm_unread.get(bot_id)


async def test_a_bot_deactivated_in_zulip_is_let_go_of_by_the_dm_watch(
    zulip: FakeZulip, caplog: pytest.LogCaptureFixture
) -> None:
    """The watch over direct messages is often the first to find an agent's
    bot deactivated: it lets go of it, as a post would, rather than warning
    every minute."""
    adapter, _ = await _holding(zulip)
    await adapter.sync_agent_identities([NOTES])
    bot_id = zulip.agent_bot("Notes Helper")["user_id"]
    zulip.users[bot_id]["is_active"] = False
    assert adapter._agent_bots is not None
    adapter.agent_dm_seconds = 0.01
    adapter.set_listening(False)
    adapter.set_listening(True)
    await until(lambda: adapter._agent_bots.of_agent(NOTES.name) is None)
    await asyncio.sleep(0.05)
    await adapter.stop()
    dead = [r for r in caplog.records if "no longer takes the bot" in r.getMessage()]
    assert len(dead) == 1
    assert not [
        r for r in caplog.records if "Could not answer the direct" in r.getMessage()
    ]


# ── The agents' bots refused, and the Switch bot instead ─────────────────────


async def test_a_channel_whose_posting_rules_leave_the_bot_out_gets_the_post_through_the_switch_bot(
    zulip: FakeZulip, icons: list[str]
) -> None:
    """A channel may let only some post in it; where that leaves the agent's
    bot out, the post goes through the Switch bot rather than being lost,
    and keeps going there for a while."""
    ops = zulip.add_stream("ops")
    adapter, _ = await _holding(zulip)
    await adapter.sync_agent_identities([NOTES])
    bot_id = zulip.agent_bot("Notes Helper")["user_id"]
    zulip.fail(
        "POST",
        "/api/v1/messages",
        lambda: error(
            "BAD_REQUEST", "You do not have permission to post in this channel."
        ),
        times=10,
        when=lambda request: zulip.caller_of(request) == bot_id,
    )
    first = await adapter.send_message(str(ops), NOTES.name, "first")
    second = await adapter.send_message(str(ops), NOTES.name, "second")
    await adapter.stop()
    assert first is not None and second is not None
    assert zulip.messages[int(first)]["sender_id"] == BOT_ID
    assert zulip.messages[int(first)]["content"] == "**Notes Helper:** first"
    assert zulip.messages[int(second)]["sender_id"] == BOT_ID
    assert _by(zulip, "POST", "/api/v1/messages").count(bot_id) == 1


async def test_the_switch_bot_refused_is_not_blamed_on_the_agents_bot(
    zulip: FakeZulip, icons: list[str]
) -> None:
    """A post as the agent's bot asks the Switch bot things too, such as
    whether a topic is taken: what Zulip refuses the Switch bot says nothing
    of the agent's bot, which posts again once the Switch bot can."""
    ops = zulip.add_stream("ops")
    adapter, _ = await _holding(zulip)
    await adapter.sync_agent_identities([NOTES])
    bot_id = zulip.agent_bot("Notes Helper")["user_id"]
    zulip.fail(
        "GET",
        "/api/v1/messages",
        lambda: error("USER_DEACTIVATED", "Account is deactivated", status=401),
        when=lambda request: (
            zulip.caller_of(request) == BOT_ID
            and "topic" in request.url.params.get("narrow", "")
        ),
    )
    with pytest.raises(ZulipError):
        await adapter.send_message(str(ops), NOTES.name, "a new topic")
    again = await adapter.send_message(str(ops), NOTES.name, "another topic")
    await adapter.stop()
    assert again is not None and zulip.messages[int(again)]["sender_id"] == bot_id


async def test_a_pointer_zulip_refuses_doesnt_keep_the_other_dms_unanswered(
    zulip: FakeZulip, icons: list[str]
) -> None:
    """Each DM to an agent's bot is answered on its own: one whose pointer
    Zulip refuses is marked read all the same, and one it couldn't send for
    now is left unread, to be answered at the next look."""
    zulip.add_user(13, "Other Person")
    zulip.add_user(14, "Third Person")
    adapter, _ = await _holding(zulip)
    await adapter.sync_agent_identities([NOTES])
    bot_id = zulip.agent_bot("Notes Helper")["user_id"]
    zulip.dm_to(PERSON, (bot_id,), "are you there?")
    zulip.dm_to(13, (bot_id,), "hello?")
    zulip.dm_to(14, (bot_id,), "anyone?")

    def pointer_to(user_id: int) -> object:
        return lambda request: (
            zulip.caller_of(request) == bot_id
            and form(request).get("to") == f"[{user_id}]"
        )

    zulip.fail(
        "POST",
        "/api/v1/messages",
        lambda: error("BAD_REQUEST", "You can't send direct messages to this user."),
        times=100,
        when=pointer_to(PERSON),  # type: ignore[arg-type]
    )
    zulip.fail(
        "POST",
        "/api/v1/messages",
        lambda: error("INTERNAL_SERVER_ERROR", "Internal server error", status=500),
        when=pointer_to(13),  # type: ignore[arg-type]
    )
    adapter.agent_dm_seconds = 0.01
    adapter.set_listening(False)
    adapter.set_listening(True)
    await until(lambda: not zulip.dm_unread.get(bot_id))
    await adapter.stop()
    pointed = sorted(
        next(r["id"] for r in m["display_recipient"] if r["id"] != bot_id)
        for m in zulip.messages.values()
        if m["sender_id"] == bot_id and m["type"] == "private"
    )
    assert pointed == [13, 14]


# ── Copies that don't hold the bridge ────────────────────────────────────────


async def _quiet_copy(zulip: FakeZulip) -> tuple[ZulipAdapter, Heard]:
    quiet, heard = make_adapter(None, listening=False, config=OWNER_CONFIG)
    _presented(quiet)
    await start(quiet, heard)
    return quiet, heard


async def test_a_quiet_copy_posts_as_a_bot_the_holder_made_after_it_last_looked(
    zulip: FakeZulip, icons: list[str]
) -> None:
    """A quiet copy learns of the agents' bots when the agents change; a bot
    the holder makes after that is looked for when a post for its agent
    finds none, and a post for an agent with no bot doesn't look again
    within a minute."""
    ops = zulip.add_stream("ops")
    quiet, _ = await _quiet_copy(zulip)
    await quiet.learn_agent_identities([NOTES, DEPLOYER])
    holder, _ = await _holding(zulip)
    await holder.sync_agent_identities([NOTES])
    await holder.stop()
    looked = len(zulip.sent("GET", "/api/v1/bots"))
    ref = await quiet.send_message(str(ops), NOTES.name, "from the quiet copy")
    await quiet.send_message(str(ops), DEPLOYER.name, "no bot of its own")
    relooked = len(zulip.sent("GET", "/api/v1/bots"))
    await quiet.stop()
    bot_id = zulip.agent_bot("Notes Helper")["user_id"]
    assert ref is not None and zulip.messages[int(ref)]["sender_id"] == bot_id
    assert relooked == looked + 1


async def test_a_quiet_copy_edits_as_a_bot_the_holder_made_after_it_last_looked(
    zulip: FakeZulip, icons: list[str]
) -> None:
    """Only a message's author may edit it, so a quiet copy finding an
    author it doesn't know looks for the agents' bots again first."""
    ops = zulip.add_stream("ops")
    quiet, _ = await _quiet_copy(zulip)
    await quiet.learn_agent_identities([NOTES])
    holder, _ = await _holding(zulip)
    await holder.sync_agent_identities([NOTES])
    ref = await holder.send_message(str(ops), NOTES.name, "from the holder")
    await holder.stop()
    assert ref is not None
    await quiet.update_message(str(ops), ref, "edited by the quiet copy")
    await quiet.stop()
    assert zulip.messages[int(ref)]["content"] == "edited by the quiet copy"


async def test_a_quiet_copy_makes_changes_and_deactivates_no_bot(
    zulip: FakeZulip, icons: list[str]
) -> None:
    """Each process is told of a new, renamed or deleted agent: only the
    holder makes, renames and deactivates bots, and a quiet copy looks for
    what it did."""
    holder, _ = await _holding(zulip)
    await holder.sync_agent_identities([NOTES])
    await holder.stop()
    asked = len(zulip.requests)
    quiet, _ = await _quiet_copy(zulip)
    await quiet.learn_agent_identities([NOTES])
    await quiet.create_agent_identity(DEPLOYER)
    await quiet.rename_agent_identity(NOTES.name, replace(NOTES, display_name="Scribe"))
    await quiet.remove_agent_identity(NOTES)
    await quiet.stop()
    changes = [
        (r.method, r.url.path)
        for r in zulip.requests[asked:]
        if r.method != "GET" and zulip.caller_of(r) == OWNER_ID
    ]
    assert changes == []
    assert zulip.agent_bot("Notes Helper")["is_active"] is True


# ── Mentions ─────────────────────────────────────────────────────────────────


async def test_a_quote_of_an_agents_post_doesnt_address_the_agent(
    zulip: FakeZulip, icons: list[str]
) -> None:
    """Zulip starts a quote with a silent mention of whoever is quoted, which
    notifies nobody: an agent's bot quoted so is named, not addressed, while
    a mention of it addresses the agent."""
    ops = zulip.add_stream("ops")
    adapter, heard = await _holding(zulip)
    await adapter.sync_agent_identities([NOTES])
    bot_id = zulip.agent_bot("Notes Helper")["user_id"]
    answer = await adapter.send_message(str(ops), NOTES.name, "which branch?")
    zulip.post(
        PERSON,
        ops,
        "which branch?",
        f"@_**Notes Helper|{bot_id}** [said]({SERVER}/#narrow/channel/{ops}-ops/"
        f"topic/which.20branch.3F/near/{answer}):\n```quote\nwhich branch?\n```\n"
        "main",
    )
    zulip.post(PERSON, ops, "which branch?", f"@**Notes Helper|{bot_id}** thanks")
    await until(lambda: len(heard.messages) == 2)
    await adapter.stop()
    assert heard.messages[0].content.startswith("notes-helper [said](")
    assert "@notes-helper" not in heard.messages[0].content
    assert heard.messages[1].content == "@notes-helper thanks"


# ── Names and pictures ───────────────────────────────────────────────────────


def test_a_bots_name_is_one_zulip_takes() -> None:
    """Zulip refuses control characters, half a surrogate pair and Unicode
    noncharacters, nothing else unprintable, and a name of at most 100
    characters ending like a mention's user id."""
    coder = "Coder \U0001f9d1\u200d\U0001f4bb"
    assert bot_name(replace(NOTES, display_name=coder)) == coder
    assert bot_name(replace(NOTES, display_name="build|1|22")) == "build"
    assert bot_name(replace(NOTES, display_name="a" * 97 + "|12abc")) == "a" * 97
    assert bot_name(replace(NOTES, display_name="\x07\ufffe*")) == "notes-helper"


async def test_a_name_differing_only_in_case_is_free_unless_names_must_be_unique(
    zulip: FakeZulip, icons: list[str]
) -> None:
    zulip.add_user(12, "notes helper")
    adapter, _ = await _holding(zulip)
    assert await adapter.sync_agent_identities([NOTES]) == []
    await adapter.stop()
    assert zulip.agent_bot("Notes Helper")["is_active"] is True


async def test_where_names_must_be_unique_even_a_deactivated_accounts_name_is_held(
    zulip: FakeZulip, icons: list[str]
) -> None:
    """With unique names required, Zulip compares a name with every
    account's, deactivated too, once normalized and casefolded: the bot is
    numbered without asking Zulip for the name first, and takes the name as
    it is once the organization stops requiring them."""
    zulip.realm["require_unique_names"] = True
    zulip.add_user(12, "NOTES HELPER")
    zulip.users[12]["is_active"] = False
    adapter, _ = await _holding(zulip)
    failures = await adapter.sync_agent_identities([NOTES])
    asked = [form(r)["full_name"] for r in zulip.sent("POST", "/api/v1/bots")]
    bot_id = zulip.agent_bot("Notes Helper (2)")["user_id"]
    zulip.set_realm(require_unique_names=False)
    await until(lambda: not adapter._unique_names)
    again = await adapter.sync_agent_identities([NOTES])
    await adapter.stop()
    assert failures == [] and again == []
    assert asked == ["Notes Helper (2)"]
    assert zulip.users[bot_id]["full_name"] == "Notes Helper"


async def test_a_name_zulip_refuses_as_held_is_the_agents_conflict(
    zulip: FakeZulip, icons: list[str]
) -> None:
    """Where Switch's own check misses one, Zulip's refusal of a name in use
    is the agent's conflict, not a failure of the owner."""
    adapter, _ = await _holding(zulip)
    zulip.realm["require_unique_names"] = True
    zulip.add_user(12, "Notes helper")
    zulip.users[12]["is_active"] = False
    failures = await adapter.sync_agent_identities([NOTES])
    attention = await adapter.attention()
    await adapter.stop()
    assert [(name, type(exc)) for name, exc in failures] == [
        ("notes-helper", AgentIdentityConflict)
    ]
    assert attention is None


async def test_a_rename_zulip_refuses_stops_the_bot_posting_under_the_old_name(
    zulip: FakeZulip, icons: list[str]
) -> None:
    ops = zulip.add_stream("ops")
    adapter, _ = await _holding(zulip)
    await adapter.sync_agent_identities([NOTES])
    bot_id = zulip.agent_bot("Notes Helper")["user_id"]
    zulip.fail(
        "PATCH",
        f"/api/v1/bots/{bot_id}",
        lambda: error("BAD_REQUEST", "Name too long!"),
    )
    renamed = replace(NOTES, name="scribe", display_name="Scribe")
    with pytest.raises(ZulipError):
        await adapter.rename_agent_identity(NOTES.name, renamed)
    ref = await adapter.send_message(str(ops), "scribe", "who am I")
    await adapter.stop()
    assert ref is not None and zulip.messages[int(ref)]["sender_id"] == BOT_ID


async def test_an_icon_zulip_wont_take_leaves_the_bot_as_it_is(
    zulip: FakeZulip, icons: list[str], caplog: pytest.LogCaptureFixture
) -> None:
    """The bot works without its picture: the agent posts as it, nothing is
    the owner's attention, and the icon isn't offered again until it
    changes."""
    zulip.fail(
        "PATCH",
        "/api/v1/bots/",
        lambda: error("BAD_REQUEST", "Uploaded file is larger than allowed."),
        when=lambda request: request.headers.get("content-type", "").startswith(
            "multipart/"
        ),
    )
    adapter, _ = await _holding(zulip)
    with caplog.at_level(logging.WARNING):
        first = await adapter.sync_agent_identities([NOTES])
    attention = await adapter.attention()
    again = await adapter.sync_agent_identities([NOTES])
    await adapter.stop()
    pictures = [
        r
        for r in zulip.requests
        if r.method == "PATCH"
        and r.headers.get("content-type", "").startswith("multipart/")
    ]
    assert first == [] and again == []
    assert attention is None
    assert len(pictures) == 1
    assert "would not take the icon" in caplog.text


async def test_a_bot_deactivated_in_zulip_is_brought_back_at_the_next_sync(
    zulip: FakeZulip, icons: list[str]
) -> None:
    """A bot Switch knows but the owner no longer has active is let go of
    and taken up again, not posted as while Zulip refuses it."""
    ops = zulip.add_stream("ops")
    adapter, _ = await _holding(zulip)
    await adapter.sync_agent_identities([NOTES])
    bot_id = zulip.agent_bot("Notes Helper")["user_id"]
    zulip.users[bot_id]["is_active"] = False
    failures = await adapter.sync_agent_identities([NOTES])
    ref = await adapter.send_message(str(ops), NOTES.name, "back again")
    await adapter.stop()
    assert failures == []
    assert zulip.users[bot_id]["is_active"]
    assert ref is not None and zulip.messages[int(ref)]["sender_id"] == bot_id


async def test_a_bot_handed_to_someone_else_is_no_longer_posted_as(
    zulip: FakeZulip, icons: list[str], caplog: pytest.LogCaptureFixture
) -> None:
    """A Zulip admin giving the agent's bot to another owner takes it from
    Switch: the agent posts through the Switch bot, and the sync says
    whose the bot is now, in the log once however often it tries again."""
    ops = zulip.add_stream("ops")
    zulip.add_user(12, "Someone Else")
    adapter, _ = await _holding(zulip)
    await adapter.sync_agent_identities([NOTES])
    bot_id = zulip.agent_bot("Notes Helper")["user_id"]
    zulip.users[bot_id]["bot_owner_id"] = 12
    with caplog.at_level(logging.ERROR):
        failures = await adapter.sync_agent_identities([NOTES])
        await adapter.sync_agent_identities([NOTES])
    ref = await adapter.send_message(str(ops), NOTES.name, "whose now")
    await adapter.stop()
    assert [(name, type(exc)) for name, exc in failures] == [
        ("notes-helper", AgentBotElsewhere)
    ]
    assert ref is not None and zulip.messages[int(ref)]["sender_id"] == BOT_ID
    said = [r for r in caplog.records if "belong to Someone Else" in r.getMessage()]
    assert len(said) == 1


async def test_deleting_an_agent_leaves_a_bot_someone_else_owns_active(
    zulip: FakeZulip, icons: list[str]
) -> None:
    """An owner who is an organization admin may deactivate any bot, so
    Switch holds itself to the bots the owner owns: one a Zulip admin gave to
    someone else stays theirs when its agent is deleted."""
    zulip.add_user(12, "Someone Else")
    zulip.users[OWNER_ID]["role"] = ADMIN
    adapter, _ = await _holding(zulip)
    await adapter.sync_agent_identities([NOTES])
    bot_id = zulip.agent_bot("Notes Helper")["user_id"]
    zulip.users[bot_id]["bot_owner_id"] = 12
    await adapter.sync_agent_identities([NOTES])
    await adapter.remove_agent_identity(NOTES)
    await adapter.stop()
    assert zulip.users[bot_id]["is_active"]
    assert zulip.sent("DELETE", f"/api/v1/bots/{bot_id}") == []


async def test_deleting_an_agent_asks_again_who_owns_the_bot_switch_took_up(
    zulip: FakeZulip, icons: list[str]
) -> None:
    """A bot a Zulip admin gave to someone else after Switch took it up is
    theirs: deleting its agent stops Switch posting as it, and leaves it
    active."""
    ops = zulip.add_stream("ops")
    zulip.add_user(12, "Someone Else")
    zulip.users[OWNER_ID]["role"] = ADMIN
    adapter, _ = await _holding(zulip)
    await adapter.sync_agent_identities([NOTES])
    bot_id = zulip.agent_bot("Notes Helper")["user_id"]
    zulip.users[bot_id]["bot_owner_id"] = 12
    await adapter.remove_agent_identity(NOTES)
    ref = await adapter.send_message(str(ops), NOTES.name, "gone")
    await adapter.stop()
    assert zulip.users[bot_id]["is_active"]
    assert zulip.sent("DELETE", f"/api/v1/bots/{bot_id}") == []
    assert ref is not None and zulip.messages[int(ref)]["sender_id"] == BOT_ID


async def test_deleting_an_agent_whose_bot_zulip_deactivated_only_lets_go_of_it(
    zulip: FakeZulip, icons: list[str]
) -> None:
    ops = zulip.add_stream("ops")
    adapter, _ = await _holding(zulip)
    await adapter.sync_agent_identities([NOTES])
    bot_id = zulip.agent_bot("Notes Helper")["user_id"]
    zulip.users[bot_id]["is_active"] = False
    await adapter.remove_agent_identity(NOTES)
    ref = await adapter.send_message(str(ops), NOTES.name, "gone")
    await adapter.stop()
    assert zulip.sent("DELETE", f"/api/v1/bots/{bot_id}") == []
    assert ref is not None and zulip.messages[int(ref)]["sender_id"] == BOT_ID


async def test_a_turn_whose_bot_zulip_no_longer_takes_is_said_to_be_stuck_once(
    zulip: FakeZulip, icons: list[str]
) -> None:
    """Only a message's author may edit it: a turn posted by a bot Zulip no
    longer takes is tried again once Switch looked for the agents' bots, and
    is said to be stuck once that finds the bot gone. Later redraws ask
    nothing more of Zulip."""
    ops = zulip.add_stream("ops")
    adapter, _ = await _holding(zulip)
    await adapter.sync_agent_identities([NOTES])
    bot_id = zulip.agent_bot("Notes Helper")["user_id"]
    ref = await adapter.post_rich(
        str(ops), NOTES.name, TurnActivity([], _turn("running")), None
    )
    assert ref is not None
    zulip.users[bot_id]["is_active"] = False
    with pytest.raises(RichContentFailed) as first:
        await adapter.update_rich(
            str(ops), NOTES.name, ref, TurnActivity([], _turn("completed")), None
        )
    assert not isinstance(first.value, RichContentWedged)
    with pytest.raises(RichContentWedged):
        await adapter.update_rich(
            str(ops), NOTES.name, ref, TurnActivity([], _turn("completed")), None
        )
    asked = len(zulip.requests)
    await adapter.update_rich(
        str(ops), NOTES.name, ref, TurnActivity([], _turn("completed")), None
    )
    await adapter.stop()
    assert [
        r for r in zulip.requests[asked:] if r.url.path == f"/api/v1/messages/{ref}"
    ] == []


async def test_a_turn_a_restarted_copy_cant_place_yet_is_tried_again_not_stuck(
    zulip: FakeZulip, icons: list[str]
) -> None:
    """A copy that hasn't looked for the agents' bots yet, or may not look
    again so soon, can't tell an agent's bot it doesn't know from one gone:
    the redraw is refused to be tried again, and goes through as the bot once
    the copy has looked."""
    ops = zulip.add_stream("ops")
    holder, _ = await _holding(zulip)
    await holder.sync_agent_identities([NOTES])
    ref = await holder.post_rich(
        str(ops), NOTES.name, TurnActivity([], _turn("running")), None
    )
    await holder.stop()
    assert ref is not None
    bot_id = zulip.agent_bot("Notes Helper")["user_id"]
    quiet, _ = await _quiet_copy(zulip)
    with pytest.raises(RichContentFailed) as unknown:
        await quiet.update_rich(
            str(ops), NOTES.name, ref, TurnActivity([], _turn("running")), None
        )
    assert not isinstance(unknown.value, RichContentWedged)
    quiet._relearned_at = time.monotonic()
    quiet._known_agents = [NOTES]
    with pytest.raises(RichContentFailed) as throttled:
        await quiet.update_rich(
            str(ops), NOTES.name, ref, TurnActivity([], _turn("running")), None
        )
    assert not isinstance(throttled.value, RichContentWedged)
    await quiet.learn_agent_identities([NOTES])
    await quiet.update_rich(
        str(ops), NOTES.name, ref, TurnActivity([], _turn("completed")), None
    )
    await quiet.stop()
    edits = [r for r in zulip.sent("PATCH", f"/api/v1/messages/{ref}")]
    assert [zulip.caller_of(r) for r in edits] == [bot_id]


# ── An agent's bot added to a channel in Zulip ───────────────────────────────


async def test_an_agents_bot_added_in_zulip_joins_as_added_by_someone_unnamed(
    zulip: FakeZulip, icons: list[str]
) -> None:
    ops = zulip.add_stream("ops", private=True)
    adapter, heard = await _holding(zulip)
    await adapter.sync_agent_identities([NOTES])
    zulip.subscribe(zulip.agent_bot("Notes Helper")["user_id"], ops)
    await until(lambda: len(heard.agent_joins) == 1)
    await adapter.stop()
    join = heard.agent_joins[0]
    assert (join.channel_id, join.channel_type, join.channel_name) == (
        str(ops),
        "channel_private",
        "ops",
    )
    assert join.agent_name == NOTES.name
    assert join.adder_unknown is True
    assert join.added_by_external_user_id is None
    assert heard.user_joins == []


async def test_other_bots_and_an_agents_bot_leaving_join_nothing(
    zulip: FakeZulip, icons: list[str]
) -> None:
    ops = zulip.add_stream("ops")
    elsewhere = zulip.add_stream("elsewhere", bot_in=False)
    zulip.add_user(70, "Some Integration", is_bot=True, bot_type=1, owner=PERSON)
    adapter, heard = await _holding(zulip)
    await adapter.sync_agent_identities([NOTES])
    notes = zulip.agent_bot("Notes Helper")["user_id"]
    zulip.subscribe(70, ops)
    zulip.subscribe(notes, elsewhere)
    zulip.subscribe(notes, ops)
    zulip.unsubscribe(notes, ops)
    zulip.subscribe(PERSON, ops)
    await until(lambda: len(heard.user_joins) == 1)
    await adapter.stop()
    assert [(j.channel_id, j.agent_name) for j in heard.agent_joins] == [
        (str(ops), NOTES.name)
    ]
    assert heard.leaves == []


async def test_switch_adding_an_agents_bot_is_heard_as_a_join_too(
    zulip: FakeZulip, icons: list[str]
) -> None:
    """The room tells the two apart: the agent is in it already."""
    ops = zulip.add_stream("ops")
    adapter, heard = await _holding(zulip)
    await adapter.sync_agent_identities([NOTES])
    await adapter.add_agents_to_channel(str(ops), [NOTES.name])
    await until(lambda: len(heard.agent_joins) == 1)
    await adapter.stop()
    assert heard.agent_joins[0].agent_name == NOTES.name
