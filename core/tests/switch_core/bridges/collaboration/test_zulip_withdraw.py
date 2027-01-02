"""Removing a Zulip connection (`ZulipAdapter.withdraw`), against `FakeZulip`:
the bots it holds are deactivated (the Switch bot where Switch made it, and
each agent's bot unless another connection to the same organization posts as
them), within the owner account's rate limit, from a copy that never started
too, and what is left active is said."""

from __future__ import annotations

import asyncio
import logging

import pytest

from switch_core.bridges.collaboration.models import BridgeOperationError
from switch_core.bridges.collaboration.zulip import adapter as zulip_adapter
from switch_core.bridges.collaboration.zulip import agent_bots as zulip_agent_bots
from switch_core.bridges.collaboration.zulip.adapter import ZulipAdapter
from switch_core.bridges.collaboration.zulip.client import Pace
from switch_core.bridges.collaboration.zulip.config import ZulipConnectionConfig

from .test_zulip_agent_bots import (  # noqa: F401
    DEPLOYER,
    NOTES,
    _agents,
    _holding,
    icons,
)
from .zulip_fakes import (
    BOT_EMAIL,
    BOT_ID,
    BOT_NAME,
    OWNER_CONFIG,
    OWNER_ID,
    SERVER,
    FakeZulip,
    error,
    listened_before,
    make_adapter,
    start,
)

#: The connection as Switch's one-step setup stores it: the bot made with the
#: owner's account, and its id kept to deactivate it by.
MADE_CONFIG: dict[str, object] = {**OWNER_CONFIG, "made_bot_id": BOT_ID}
OTHER_BOT_EMAIL = "other-switch-bot@zulip.example.com"

pytestmark = pytest.mark.usefixtures("icons")


@pytest.fixture
def zulip(monkeypatch: pytest.MonkeyPatch) -> FakeZulip:
    fake = FakeZulip()
    fake.install(monkeypatch)
    return fake


def _active(zulip: FakeZulip) -> dict[str, bool]:
    """Every bot the agent bots owner made, the Switch bot too, by name:
    whether it is active."""
    return {
        str(u["full_name"]): bool(u["is_active"])
        for u in zulip.users.values()
        if u.get("bot_owner_id") == OWNER_ID
    }


def _another_connection(server_url: str) -> ZulipAdapter:
    return ZulipAdapter(
        config=ZulipConnectionConfig.model_validate(
            {
                "server_url": server_url,
                "bot_email": OTHER_BOT_EMAIL,
                "api_key": "placeholder-other-key",
            }
        )
    )


async def test_removing_the_connection_deactivates_the_bot_switch_made_and_the_agents_bots(
    zulip: FakeZulip,
) -> None:
    adapter, _ = await _holding(zulip, config=MADE_CONFIG)
    assert await adapter.sync_agent_identities([NOTES, DEPLOYER]) == []
    by_hand = zulip.add_user(
        700, "Made By Hand", is_bot=True, bot_type=1, owner=OWNER_ID
    )

    await adapter.withdraw([])
    await adapter.stop()

    assert _active(zulip) == {
        BOT_NAME: False,
        "Notes Helper": False,
        "deployer": False,
        "Made By Hand": True,
    }
    assert zulip.users[by_hand]["is_active"]
    # The organization doesn't require unique names, so the bot keeps its own
    # and its posts read as before.
    assert zulip.sent("PATCH", f"/api/v1/bots/{BOT_ID}") == []


async def test_where_names_must_be_unique_the_switch_bot_gives_up_its_name(
    zulip: FakeZulip,
) -> None:
    """So the next bot made for a connection there may take it."""
    zulip.realm["require_unique_names"] = True
    adapter, _ = await _holding(zulip, config=MADE_CONFIG)

    await adapter.withdraw([])
    await adapter.stop()

    bot = zulip.users[BOT_ID]
    assert not bot["is_active"]
    assert bot["full_name"] == f"{BOT_NAME} (unused {BOT_ID})"


async def test_a_copy_that_doesnt_hold_the_bridge_asks_whether_names_must_be_unique(
    zulip: FakeZulip,
) -> None:
    """It hears no change to the organization's settings, so it asks."""
    zulip.realm["require_unique_names"] = True
    adapter, heard = make_adapter(
        listened_before(), listening=False, config=MADE_CONFIG
    )
    await start(adapter, heard)

    await adapter.withdraw([])
    await adapter.stop()

    bot = zulip.users[BOT_ID]
    assert not bot["is_active"]
    assert bot["full_name"] == f"{BOT_NAME} (unused {BOT_ID})"


async def test_a_bot_made_in_zulip_is_left_to_whoever_made_it(
    zulip: FakeZulip,
) -> None:
    adapter, _ = await _holding(zulip, config=OWNER_CONFIG)
    await adapter.sync_agent_identities([NOTES])

    await adapter.withdraw([])
    await adapter.stop()

    assert _active(zulip) == {BOT_NAME: True, "Notes Helper": False}
    assert zulip.sent("DELETE", f"/api/v1/bots/{BOT_ID}") == []


async def test_agents_bots_another_connection_to_the_organization_posts_as_stay(
    zulip: FakeZulip,
) -> None:
    adapter, _ = await _holding(zulip, config=MADE_CONFIG)
    await adapter.sync_agent_identities([NOTES])

    with pytest.raises(BridgeOperationError, match="another connection"):
        await adapter.withdraw(
            [
                _another_connection("https://elsewhere.example.com"),
                _another_connection(SERVER),
            ]
        )
    await adapter.stop()

    assert _active(zulip) == {BOT_NAME: False, "Notes Helper": True}


async def test_a_connection_elsewhere_doesnt_keep_the_agents_bots(
    zulip: FakeZulip,
) -> None:
    adapter, _ = await _holding(zulip, config=MADE_CONFIG)
    await adapter.sync_agent_identities([NOTES])

    await adapter.withdraw([_another_connection("https://elsewhere.example.com")])
    await adapter.stop()

    assert _active(zulip) == {BOT_NAME: False, "Notes Helper": False}


async def test_an_agent_known_only_from_the_stored_state_loses_its_bot_too(
    zulip: FakeZulip,
) -> None:
    """A copy that doesn't hold the bridge knows only the bots of the agents
    it was told of; the bots the connection kept are in its stored state, a
    deleted agent's among them until the next sync."""
    adapter, heard = await _holding(zulip, config=MADE_CONFIG)
    await adapter.sync_agent_identities([NOTES, DEPLOYER])
    await adapter.stop()
    kept = heard.saved[-1]

    copy, _ = await _holding(zulip, kept, config=MADE_CONFIG)
    await copy.learn_agent_identities([NOTES])
    await copy.withdraw([])
    await copy.stop()

    assert _active(zulip) == {BOT_NAME: False, "Notes Helper": False, "deployer": False}


async def test_a_connection_moved_to_another_bot_leaves_the_one_made_before(
    zulip: FakeZulip,
) -> None:
    """Edited since to connect a bot made in Zulip: the one Switch made is no
    longer this connection's, and neither is deactivated."""
    made_before = zulip.add_user(
        11,
        "Made Before",
        email=OTHER_BOT_EMAIL,
        is_bot=True,
        bot_type=1,
        owner=OWNER_ID,
    )
    adapter, _ = await _holding(
        zulip, config={**OWNER_CONFIG, "made_bot_id": made_before}
    )

    await adapter.withdraw([])
    await adapter.stop()

    assert zulip.users[made_before]["is_active"]
    assert zulip.users[BOT_ID]["is_active"]


async def test_a_bot_zulip_wont_deactivate_is_said_and_the_rest_still_go(
    zulip: FakeZulip,
) -> None:
    adapter, _ = await _holding(zulip, config=MADE_CONFIG)
    await adapter.sync_agent_identities([NOTES])
    notes = zulip.agent_bots()[next(iter(zulip.agent_bots()))]["user_id"]
    zulip.fail(
        "DELETE",
        f"/api/v1/bots/{notes}",
        lambda: error("BAD_REQUEST", "Insufficient permission"),
    )

    with pytest.raises(BridgeOperationError, match=f"agent {NOTES.agent_id}"):
        await adapter.withdraw([])
    await adapter.stop()

    assert _active(zulip) == {BOT_NAME: False, "Notes Helper": True}


async def test_without_the_account_that_made_it_the_switch_bot_is_said_to_stay(
    zulip: FakeZulip,
) -> None:
    """The owner's account was taken out of the connection since: nothing
    else may deactivate the bot."""
    config = {
        key: value
        for key, value in MADE_CONFIG.items()
        if key not in ("owner_email", "owner_api_key")
    }
    adapter, _ = await _holding(zulip, config=config)

    with pytest.raises(BridgeOperationError, match="no longer has the account"):
        await adapter.withdraw([])
    await adapter.stop()

    assert zulip.users[BOT_ID]["is_active"]


async def test_without_the_account_that_made_them_the_agents_bots_are_said_to_stay(
    zulip: FakeZulip,
) -> None:
    adapter, heard = await _holding(zulip, config=OWNER_CONFIG)
    await adapter.sync_agent_identities([NOTES])
    await adapter.stop()
    config = {
        key: value
        for key, value in OWNER_CONFIG.items()
        if key not in ("owner_email", "owner_api_key")
    }
    copy, _ = await _holding(zulip, heard.saved[-1], config=config)

    with pytest.raises(BridgeOperationError, match="agents' bots, as the connection"):
        await copy.withdraw([])
    await copy.stop()

    assert _active(zulip)["Notes Helper"]


async def test_nothing_asks_zulip_as_the_bot_once_it_is_going(
    zulip: FakeZulip, caplog: pytest.LogCaptureFixture
) -> None:
    """The listener stops first, and the stop that follows has nothing to
    mark read: a deactivated bot's calls would only be refused."""
    adapter, _ = await _holding(zulip, config=MADE_CONFIG)
    # A message relayed and not yet marked read.
    adapter._unmarked.append(123)

    with caplog.at_level(logging.WARNING):
        await adapter.withdraw([])
        # The removal's own bookkeeping, before the bridge is stopped.
        await asyncio.sleep(0.1)
        await adapter.stop()

    [deactivated] = zulip.sent("DELETE", f"/api/v1/bots/{BOT_ID}")
    after = zulip.requests.index(deactivated)
    assert [r for r in zulip.requests[after:] if zulip.caller_of(r) == BOT_ID] == []
    assert "did not stop cleanly" not in caplog.text
    assert not zulip.users[BOT_ID]["is_active"]
    assert zulip.users[BOT_ID]["email"] == BOT_EMAIL


async def test_every_agents_bot_goes_within_the_owners_rate_limit(
    zulip: FakeZulip, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The removal makes a call for each bot with the owner's account, whose
    allowance a connection with hundreds of agents spends many times over:
    it waits for the allowance rather than giving up on the bots after it."""
    monkeypatch.setattr(Pace, "margin_seconds", 0.01)
    adapter, _ = await _holding(zulip, config=MADE_CONFIG)
    assert await adapter.sync_agent_identities(_agents(30)) == []
    zulip.limit(OWNER_ID, 10, 0.3)
    zulip.deactivation_seconds = 0.01

    await adapter.withdraw([])
    await adapter.stop()

    active = _active(zulip)
    assert len(active) == 31
    assert not any(active.values())
    assert zulip.refused_for_rate == []
    assert zulip.most_deactivating > 1


async def test_the_agents_bots_go_several_at_once(zulip: FakeZulip) -> None:
    """Zulip takes seconds over each deactivation, so one at a time keeps a
    connection with hundreds of agents an hour, long enough for a restart to
    cut it short: several go at once, never more than `_RETIRING_AT_ONCE`."""
    adapter, _ = await _holding(zulip, config=MADE_CONFIG)
    assert await adapter.sync_agent_identities(_agents(20)) == []
    zulip.deactivation_seconds = 0.05

    await adapter.withdraw([])
    await adapter.stop()

    assert not any(_active(zulip).values())
    assert 1 < zulip.most_deactivating <= zulip_agent_bots._RETIRING_AT_ONCE


async def test_the_switch_bot_goes_first(zulip: FakeZulip) -> None:
    """It is what hears the organization: deactivated before the agents'
    bots spend the owner's allowance."""
    adapter, _ = await _holding(zulip, config=MADE_CONFIG)
    await adapter.sync_agent_identities([NOTES, DEPLOYER])

    await adapter.withdraw([])
    await adapter.stop()

    deletes = [r.url.path for r in zulip.requests if r.method == "DELETE"]
    assert deletes[0] == f"/api/v1/bots/{BOT_ID}"
    assert len([d for d in deletes if d.startswith("/api/v1/bots/")]) == 3


async def test_what_isnt_done_in_time_goes_on_in_the_background(
    zulip: FakeZulip, monkeypatch: pytest.MonkeyPatch
) -> None:
    """So removing a connection with hundreds of agents doesn't keep its
    caller waiting minutes; the bots still all go, after the adapter is
    stopped."""
    monkeypatch.setattr(Pace, "margin_seconds", 0.01)
    adapter, _ = await _holding(zulip, config=MADE_CONFIG)
    assert await adapter.sync_agent_identities(_agents(30)) == []
    zulip.limit(OWNER_ID, 10, 0.3)
    adapter.withdraw_wait_seconds = 0.0

    await adapter.withdraw([])
    await adapter.stop()
    left_then = sum(_active(zulip).values())
    await asyncio.wait_for(asyncio.gather(*zulip_adapter._RETIRING), 10)

    assert left_then > 0
    assert not any(_active(zulip).values())


async def test_a_copy_that_never_started_withdraws_what_its_state_kept(
    zulip: FakeZulip,
) -> None:
    """A connection removed while it runs nowhere in the process removing it
    is withdrawn through a copy built from its stored record: the bots its
    state kept go, and the Switch bot Switch made."""
    adapter, heard = await _holding(zulip, config=MADE_CONFIG)
    await adapter.sync_agent_identities([NOTES, DEPLOYER])
    await adapter.stop()
    copy, _ = make_adapter(heard.saved[-1], listening=False, config=MADE_CONFIG)

    await copy.withdraw([])

    assert _active(zulip) == {BOT_NAME: False, "Notes Helper": False, "deployer": False}
    assert copy._http is None


async def test_a_copy_that_never_started_asks_whether_names_must_be_unique(
    zulip: FakeZulip,
) -> None:
    zulip.realm["require_unique_names"] = True
    adapter, heard = await _holding(zulip, config=MADE_CONFIG)
    await adapter.stop()
    copy, _ = make_adapter(heard.saved[-1], listening=False, config=MADE_CONFIG)

    await copy.withdraw([])

    assert zulip.users[BOT_ID]["full_name"] == f"{BOT_NAME} (unused {BOT_ID})"
