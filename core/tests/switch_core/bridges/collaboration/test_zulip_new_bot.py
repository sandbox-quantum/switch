"""Switch making a connection's Zulip bot with the person's own account
(`ZulipAdapter.provision`, `ZulipAdapter.check_account`), against `FakeZulip`."""

from __future__ import annotations

import asyncio
import socket
from typing import Any

import pytest

from switch_core.bridges.collaboration.models import BridgeCredentialError
from switch_core.bridges.collaboration.zulip.adapter import (
    MADE_BOT_ON_EDIT,
    NEW_BOT_ON_EDIT,
    ZulipAdapter,
    ZulipConnectionConfig,
)
from switch_core.bridges.collaboration.zulip.agent_bots import is_agent_bot_email
from switch_core.bridges.collaboration.zulip.config import (
    MADE_BOT_ID,
    NEW_BOT_NAME,
    ZulipAccountCheck,
    ZulipServerInfo,
)
from switch_core.bridges.collaboration.zulip.setup import (
    ACCOUNT_IS_A_BOT,
    ACCOUNT_IS_A_GUEST,
    ACCOUNT_WRONG_KEY,
    ADDRESS_TRIES,
    BOT_AND_NEW_BOT,
    MADE_BOT_SET,
    NEW_BOT_NEEDS_ACCOUNT,
    bot_short_name,
)
from switch_core.outbound import OutboundPolicy
from tests.switch_core.bridges.collaboration.zulip_fakes import (
    ADMIN,
    API_KEY,
    BOT_EMAIL,
    BOT_ID,
    OWNER_ID,
    SERVER,
    FakeZulip,
    error,
)

POLICY = OutboundPolicy.parse("")
PERSON = 31
PERSON_EMAIL = "grace@zulip.example.com"
PERSON_KEY = "placeholder-person-key"

#: What the guided setup posts when Switch is to make the bot.
NEW_BOT: dict[str, object] = {
    "server_url": SERVER,
    "owner_email": PERSON_EMAIL,
    "owner_api_key": PERSON_KEY,
    NEW_BOT_NAME: "Switch Agents",
}


@pytest.fixture
def zulip(monkeypatch: pytest.MonkeyPatch) -> FakeZulip:
    fake = FakeZulip()
    fake.install(monkeypatch)
    fake.add_user(PERSON, "Grace Hopper", email=PERSON_EMAIL)
    fake.keys[PERSON] = PERSON_KEY
    return fake


def made_by_person(zulip: FakeZulip) -> list[dict[str, Any]]:
    return [
        user
        for user in zulip.users.values()
        if user.get("is_bot") and user.get("bot_owner_id") == PERSON
    ]


async def provision(config: dict[str, object]) -> Any:
    return await ZulipAdapter.provision(dict(config), outbound_policy=POLICY)


async def test_switch_makes_a_generic_bot_the_person_owns_and_connects_as_it(
    zulip: FakeZulip,
) -> None:
    provisioned = await provision(NEW_BOT)

    [bot] = made_by_person(zulip)
    assert bot["full_name"] == "Switch Agents"
    assert bot["bot_type"] == 1
    assert bot["email"] == "switch-agents-bot@zulip.example.com"
    assert provisioned.config == {
        "server_url": SERVER,
        "bot_email": "switch-agents-bot@zulip.example.com",
        "api_key": zulip.keys[bot["user_id"]],
        "owner_email": PERSON_EMAIL,
        "owner_api_key": PERSON_KEY,
        "made_bot_id": bot["user_id"],
    }
    # What is stored is a whole connection, the person staying the agent bots
    # owner, and it passes the check before anything is stored.
    ZulipConnectionConfig.model_validate(provisioned.config)
    await ZulipAdapter.verify_credentials(provisioned.config, outbound_policy=POLICY)
    assert zulip.avatars == {bot["user_id"]: 1}
    assert provisioned.undo is not None


async def test_settings_that_name_a_bot_made_in_zulip_are_left_as_they_are(
    zulip: FakeZulip,
) -> None:
    config = {"server_url": SERVER, "bot_email": BOT_EMAIL, "api_key": API_KEY}

    provisioned = await provision(config)

    assert provisioned.config == config
    assert provisioned.undo is None
    assert zulip.requests == []


async def test_an_address_a_deactivated_bot_keeps_is_passed_over(
    zulip: FakeZulip,
) -> None:
    # The person's earlier "Switch", deactivated: its name is free again,
    # and its address is not.
    zulip.users[BOT_ID]["is_active"] = False

    provisioned = await provision({**NEW_BOT, NEW_BOT_NAME: "Switch"})

    assert provisioned.config["bot_email"] == "switch-2-bot@zulip.example.com"
    assert [r.url.path for r in zulip.sent("POST", "/api/v1/bots")] == [
        "/api/v1/bots"
    ] * 2


async def test_it_gives_up_once_every_address_it_tries_is_taken(
    zulip: FakeZulip,
) -> None:
    for attempt in range(ADDRESS_TRIES):
        zulip.add_user(
            900 + attempt,
            f"Old {attempt}",
            email=f"{bot_short_name('Helper', attempt)}-bot@zulip.example.com",
            is_bot=True,
            bot_type=1,
        )
        zulip.users[900 + attempt]["is_active"] = False

    with pytest.raises(BridgeCredentialError) as refused:
        await provision({**NEW_BOT, NEW_BOT_NAME: "Helper"})

    assert "every address Switch tried" in str(refused.value)
    assert len(zulip.sent("POST", "/api/v1/bots")) == ADDRESS_TRIES
    assert made_by_person(zulip) == []


async def test_a_name_an_active_account_holds_is_refused_in_a_sentence(
    zulip: FakeZulip,
) -> None:
    with pytest.raises(BridgeCredentialError) as refused:
        await provision({**NEW_BOT, NEW_BOT_NAME: "Grace Hopper"})

    assert str(refused.value) == (
        'Zulip already has an account named "Grace Hopper". Give the bot another name.'
    )
    assert made_by_person(zulip) == []


async def test_a_name_held_where_names_must_be_unique_says_so(
    zulip: FakeZulip,
) -> None:
    zulip.set_realm(require_unique_names=True)
    zulip.users[BOT_ID]["is_active"] = False

    with pytest.raises(BridgeCredentialError) as refused:
        await provision({**NEW_BOT, NEW_BOT_NAME: "switch"})

    assert str(refused.value) == (
        "Example Org needs every name to be unique, and an account there, "
        'perhaps a deactivated one, is already named "switch". Give the bot '
        "another name."
    )
    assert made_by_person(zulip) == []


async def test_an_account_zulip_wont_let_make_bots_is_told_who_decides(
    zulip: FakeZulip,
) -> None:
    zulip.members_make_bots = False

    with pytest.raises(BridgeCredentialError) as refused:
        await provision(NEW_BOT)

    assert str(refused.value).startswith(
        "Zulip doesn't let your account make bots in Example Org: an admin "
        "decides who can, under Organization settings, Permissions."
    )
    assert made_by_person(zulip) == []


@pytest.mark.parametrize(
    ("change", "refusal"),
    [
        (
            lambda z: z.add_user(
                PERSON,
                "A Bot",
                email=PERSON_EMAIL,
                is_bot=True,
                bot_type=1,
                owner=OWNER_ID,
            ),
            ACCOUNT_IS_A_BOT,
        ),
        (lambda z: z.users[PERSON].update(role=600), ACCOUNT_IS_A_GUEST),
        (lambda z: z.keys.update({PERSON: "another-key"}), ACCOUNT_WRONG_KEY),
    ],
    ids=["a bot", "a guest", "a key Zulip doesn't take"],
)
async def test_an_account_that_cannot_make_the_bot_is_refused_before_any_is_made(
    zulip: FakeZulip, change: Any, refusal: str
) -> None:
    change(zulip)
    zulip.keys.setdefault(PERSON, PERSON_KEY)

    with pytest.raises(BridgeCredentialError) as refused:
        await provision(NEW_BOT)

    assert str(refused.value) == refusal
    assert zulip.sent("POST", "/api/v1/bots") == []


@pytest.mark.parametrize(
    ("config", "refusal"),
    [
        ({**NEW_BOT, "bot_email": BOT_EMAIL, "api_key": API_KEY}, BOT_AND_NEW_BOT),
        ({**NEW_BOT, "owner_api_key": ""}, NEW_BOT_NEEDS_ACCOUNT),
        (
            {k: v for k, v in NEW_BOT.items() if k != "owner_email"},
            NEW_BOT_NEEDS_ACCOUNT,
        ),
        (
            {**NEW_BOT, NEW_BOT_NAME: "  "},
            "Give the bot a name: it's the name people tag to reach your agents.",
        ),
        (
            {**NEW_BOT, NEW_BOT_NAME: "Switch @ work"},
            "Zulip doesn't allow @ in a name.",
        ),
        (
            {**NEW_BOT, NEW_BOT_NAME: "Switch|12"},
            "Zulip doesn't allow a name that ends in | and a number.",
        ),
        (
            {**NEW_BOT, NEW_BOT_NAME: "x" * 101},
            "The bot's name can be at most 100 characters.",
        ),
        (
            {**NEW_BOT, "server_url": "https://zulip.example.com/login"},
            "The server URL is the organization's address alone, with no path.",
        ),
    ],
    ids=[
        "a bot made in Zulip too",
        "no account key",
        "no account email",
        "no name",
        "a character Zulip refuses",
        "an ending like a mention",
        "too long",
        "an address with a path",
    ],
)
async def test_settings_that_cant_make_a_bot_are_refused_without_asking_zulip(
    zulip: FakeZulip, config: dict[str, object], refusal: str
) -> None:
    with pytest.raises(BridgeCredentialError) as refused:
        await provision(config)

    assert str(refused.value) == refusal
    assert zulip.requests == []


def test_an_edit_that_names_a_bot_to_make_is_refused_rather_than_stored() -> None:
    """A bot is made only when a connection is registered: an edit sending a
    name would otherwise be stored and ignored."""
    current = {
        "server_url": SERVER,
        "bot_email": BOT_EMAIL,
        "api_key": API_KEY,
    }

    assert (
        ZulipAdapter.edit_needs_credentials(current, {NEW_BOT_NAME: "Helper"})
        == NEW_BOT_ON_EDIT
    )


async def test_taking_back_a_bot_frees_its_name_and_deactivates_it(
    zulip: FakeZulip,
) -> None:
    zulip.set_realm(require_unique_names=True)
    provisioned = await provision({**NEW_BOT, NEW_BOT_NAME: "Helper"})
    [bot] = made_by_person(zulip)

    await provisioned.undo()

    assert not bot["is_active"]
    assert bot["full_name"] == f"Helper (unused {bot['user_id']})"
    # The next try can have the name.
    again = await provision({**NEW_BOT, NEW_BOT_NAME: "Helper"})
    assert again.config["bot_email"] == "helper-2-bot@zulip.example.com"


async def test_a_bot_made_and_not_read_back_is_taken_back(zulip: FakeZulip) -> None:
    zulip.fail(
        "GET",
        "/api/v1/users/",
        lambda: error("BAD_REQUEST", "Something went wrong"),
        when=lambda request: not request.url.path.endswith("/me"),
    )

    with pytest.raises(BridgeCredentialError):
        await provision(NEW_BOT)

    [bot] = made_by_person(zulip)
    assert not bot["is_active"]


async def test_a_picture_zulip_refuses_leaves_the_bot_working(
    zulip: FakeZulip, caplog: pytest.LogCaptureFixture
) -> None:
    zulip.fail(
        "PATCH",
        "/api/v1/bots/",
        lambda: error("BAD_REQUEST", "Uploaded file is larger than allowed"),
        when=lambda request: request.headers.get("content-type", "").startswith(
            "multipart/"
        ),
    )

    provisioned = await provision(NEW_BOT)

    [bot] = made_by_person(zulip)
    assert bot["is_active"]
    assert provisioned.config["bot_email"] == bot["email"]
    assert "didn't take Switch's picture" in caplog.text


async def test_the_key_never_reaches_a_log(
    zulip: FakeZulip, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level("DEBUG")
    provisioned = await provision(NEW_BOT)
    await provisioned.undo()

    assert PERSON_KEY not in caplog.text
    assert str(provisioned.config["api_key"]) not in caplog.text


async def test_the_account_check_names_the_person_and_the_turn_mode(
    zulip: FakeZulip,
) -> None:
    zulip.set_realm(message_content_edit_limit_seconds=600)

    checked = await ZulipAdapter.check_account(
        f"{SERVER}/", PERSON_EMAIL, f"key={PERSON_KEY}", outbound_policy=POLICY
    )

    assert checked == ZulipAccountCheck(
        server=ZulipServerInfo(SERVER, "Example Org", "12.0", 530, True),
        full_name="Grace Hopper",
        turn_mode="reactions",
    )
    # It leaves no event queue behind, and makes nothing.
    assert len(zulip.sent("DELETE", "/api/v1/events")) == 1
    assert zulip.sent("POST", "/api/v1/bots") == []


async def test_the_account_check_refuses_a_bots_zuliprc(zulip: FakeZulip) -> None:
    with pytest.raises(BridgeCredentialError) as refused:
        await ZulipAdapter.check_account(
            SERVER,
            BOT_EMAIL,
            API_KEY,
            outbound_policy=POLICY,
        )

    assert str(refused.value) == ACCOUNT_IS_A_BOT


async def test_the_account_check_refuses_an_organization_on_an_old_zulip(
    zulip: FakeZulip,
) -> None:
    zulip.feature_level = 300
    zulip.version = "10.4"

    with pytest.raises(BridgeCredentialError) as refused:
        await ZulipAdapter.check_account(
            SERVER,
            PERSON_EMAIL,
            PERSON_KEY,
            outbound_policy=POLICY,
        )

    assert "Switch needs Zulip 11.0 or newer" in str(refused.value)


async def test_an_admin_whose_members_cant_make_bots_still_can(
    zulip: FakeZulip,
) -> None:
    zulip.members_make_bots = False
    zulip.users[PERSON]["role"] = ADMIN

    provisioned = await provision(NEW_BOT)

    assert provisioned.config["owner_email"] == PERSON_EMAIL


@pytest.mark.parametrize(
    ("name", "attempt", "short"),
    [
        ("Switch", 0, "switch"),
        ("Switch", 1, "switch-2"),
        ("  Switch Agents!  ", 0, "switch-agents"),
        ("Ассистент", 0, "switch"),
        ("🤖", 2, "switch-3"),
        ("x" * 60, 0, "x" * 40),
        (f"switch {'a' * 32}", 0, "switch"),
    ],
)
def test_the_short_name_reads_as_the_name_and_never_as_an_agents_bot(
    name: str, attempt: int, short: str
) -> None:
    made = bot_short_name(name, attempt)

    assert made == short
    assert not is_agent_bot_email(f"{made}-bot@zulip.example.com")


@pytest.mark.parametrize("new_bot", [False, True])
async def test_settings_that_say_which_bot_switch_made_are_refused(
    zulip: FakeZulip, new_bot: bool
) -> None:
    """Removing the connection deactivates the bot Switch made, so only
    Switch says which one that is."""
    config = (
        NEW_BOT
        if new_bot
        else {"server_url": SERVER, "bot_email": BOT_EMAIL, "api_key": API_KEY}
    )

    with pytest.raises(BridgeCredentialError, match=MADE_BOT_SET):
        await provision({**config, MADE_BOT_ID: 42})
    assert zulip.requests == []


def test_an_edit_that_changes_which_bot_switch_made_is_refused() -> None:
    current = {
        "server_url": SERVER,
        "bot_email": BOT_EMAIL,
        "api_key": API_KEY,
        MADE_BOT_ID: 7,
    }

    assert (
        ZulipAdapter.edit_needs_credentials(current, {MADE_BOT_ID: 42})
        == MADE_BOT_ON_EDIT
    )
    assert (
        ZulipAdapter.edit_needs_credentials(
            {k: v for k, v in current.items() if k != MADE_BOT_ID}, {MADE_BOT_ID: 7}
        )
        == MADE_BOT_ON_EDIT
    )
    assert ZulipAdapter.edit_needs_credentials(current, dict(current)) is None


@pytest.mark.parametrize("private", [True, False])
async def test_a_server_switch_may_not_reach_is_refused_without_its_address(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, private: bool
) -> None:
    """The address a name resolves to is the operator's to read: told to
    the person, it would map the network Switch runs in."""
    loop = asyncio.get_running_loop()

    async def getaddrinfo(host: str, port: int, **_: object) -> list[Any]:
        if not private:
            raise socket.gaierror(socket.EAI_NONAME, "nodename nor servname known")
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("10.1.2.3", port))]

    monkeypatch.setattr(loop, "getaddrinfo", getaddrinfo)

    with pytest.raises(BridgeCredentialError) as refused:
        await ZulipAdapter.server_info(
            "https://zulip.internal.example", outbound_policy=POLICY
        )

    said = str(refused.value)
    assert "zulip.internal.example" in said
    assert "10.1.2.3" not in said and "nodename" not in said
    assert ("10.1.2.3" if private else "nodename") in caplog.text
