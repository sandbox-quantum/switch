"""An agent's display name reaches the collaboration bridges — and nothing else.

`agents.name` is the identifier every lookup runs on: echo suppression, the
icon resolver, the runtime-indicator dictionaries. `agents.display_name` is
only ever a label. These pin both halves of that: the label reaching the places
a person reads, and the identifier still reaching the places the code matches
on.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any, ClassVar

import discord
import pytest

from switch_core.agent_icon import generated_icon_url, initials_icon_url
from switch_core.bridges.collaboration.adapter import (
    AgentIdentity,
    AgentPresentation,
    PlatformAdapter,
    TurnActivity,
)
from switch_core.bridges.collaboration.collaboration_core import CollaborationCore
from switch_core.bridges.collaboration.discord.adapter import (
    DiscordAdapter,
    DiscordConnectionConfig,
)
from switch_core.bridges.collaboration.mattermost.adapter import (
    MattermostAdapter,
    MattermostConnectionConfig,
)
from switch_core.bridges.collaboration.models import InboundMessage, OutboundAttachment
from switch_core.bridges.collaboration.slack.adapter import (
    SlackAdapter,
    SlackConnectionConfig,
)
from switch_core.bridges.collaboration.slack.avatar import (
    SLACK_ICON_URL_MAX,
    SLACK_SURFACE,
)
from switch_core.bridges.collaboration.teams.adapter import (
    TeamsAdapter,
    TeamsConnectionConfig,
)
from switch_core.bridges.collaboration.telegram.adapter import (
    TelegramAdapter,
    TelegramConnectionConfig,
)

GUILD_ID = 900
CHANNEL_ID = 100
DM_CHANNEL_ID = 555
BOT_USER_ID = 42
WEBHOOK_ID = 77
SLACK_CHANNEL = "C123"
SLACK_BOT_ID = "B999"
TEAMS_CHAT = "a:1chat"
TELEGRAM_CHAT = "-1001234567890"

# A DiceBear URL with no background of its own — the only shape Slack's avatar
# recolour can act on.
_DICEBEAR = generated_icon_url("worker")


def _run(coro: Any) -> Any:
    loop = asyncio.new_event_loop()
    try:
        return loop.run_until_complete(coro)
    finally:
        loop.close()


# ── Bridge core plumbing ─────────────────────────────────────────────────────


class _Session:
    async def __aenter__(self) -> _Session:
        return self

    async def __aexit__(self, *exc: Any) -> None:
        return None


class _AgentStore:
    def __init__(self, agents: dict[str, SimpleNamespace]) -> None:
        self._agents = agents
        self.lookups: list[str] = []

    async def get_by_name(self, session: Any, name: str) -> SimpleNamespace | None:
        self.lookups.append(name)
        return self._agents.get(name)


def _agent(
    name: str, display_name: str | None, icon_url: str | None = None
) -> SimpleNamespace:
    return SimpleNamespace(name=name, display_name=display_name, icon_url=icon_url)


def _bridge(*agents: SimpleNamespace) -> CollaborationCore:
    """A CollaborationCore with only the two collaborators the resolver and the echo
    check touch — the rest of `__init__` needs a live Matrix stack."""
    bridge = CollaborationCore.__new__(CollaborationCore)
    bridge._bridge_tenant_id = "tenant-1"
    bridge._agent_store = _AgentStore({a.name: a for a in agents})  # type: ignore[assignment]
    bridge._session_factory = _Session  # type: ignore[assignment]
    return bridge


class _BareAdapter(PlatformAdapter):
    """Concrete only so it can be instantiated: the label plumbing under test
    lives on the base class and no platform method is called. Third-party
    avatars are on, as the lifecycle sets them under the default config."""

    def __init__(self) -> None:
        super().__init__()
        self.set_third_party_avatars(True)

    display_name: ClassVar[str] = "Stub"

    async def start(self, *a: Any, **k: Any) -> Any: ...
    async def stop(self, *a: Any, **k: Any) -> Any: ...
    async def send_message(self, *a: Any, **k: Any) -> Any: ...
    async def send_typing(self, *a: Any, **k: Any) -> Any: ...
    async def update_message(self, *a: Any, **k: Any) -> Any: ...
    async def delete_message(self, *a: Any, **k: Any) -> Any: ...
    async def create_channel(self, *a: Any, **k: Any) -> Any: ...
    async def get_channel_type(self, *a: Any, **k: Any) -> Any: ...
    async def get_channel_agent_names(self, *a: Any, **k: Any) -> Any: ...
    async def add_agents_to_channel(self, *a: Any, **k: Any) -> Any: ...
    async def add_users_to_channel(self, *a: Any, **k: Any) -> Any: ...
    async def create_agent_identity(self, agent: AgentIdentity) -> None: ...
    async def remove_agent_identity(self, agent: AgentIdentity) -> None: ...
    def translate_inbound(self, *a: Any, **k: Any) -> Any: ...
    def _render_outbound(self, *a: Any, **k: Any) -> Any: ...


class TestCollaborationCoreResolver:
    async def test_returns_the_agents_display_name(self) -> None:
        bridge = _bridge(_agent("worker", "Worker Bee"))
        found = await bridge._agent_presentation("worker")
        assert found is not None
        assert found.display_name == "Worker Bee"

    async def test_returns_none_when_the_agent_has_no_display_name(self) -> None:
        bridge = _bridge(_agent("worker", None))
        found = await bridge._agent_presentation("worker")
        assert found is not None
        assert found.display_name is None

    async def test_returns_none_for_a_name_that_is_not_an_agent(self) -> None:
        """Bridges render aliases and third-party bots too. An unknown name is
        not an error — the caller only wants to know whether to override."""
        bridge = _bridge()
        assert await bridge._agent_presentation("some-slack-bot") is None

    async def test_the_label_and_the_icon_come_off_a_single_lookup(self) -> None:
        """They live on the same row, and a send needs both — resolving them
        separately was two round trips per message."""
        bridge = _bridge(_agent("worker", "Worker Bee", _DICEBEAR))

        assert await bridge._agent_presentation("worker") == AgentPresentation(
            display_name="Worker Bee", icon_url=_DICEBEAR
        )
        assert bridge._agent_store.lookups == ["worker"]  # type: ignore[attr-defined]


class TestAdapterLabelSelection:
    async def test_falls_back_to_the_identifier_with_no_resolver(self) -> None:
        # Nothing says the sender is an agent, and a person relayed from
        # another platform must not be labelled as one.
        adapter = _BareAdapter()
        rendering = await adapter.agent_rendering("worker")
        assert rendering.field_label == "worker"
        assert rendering.is_agent is False
        assert await adapter.agent_label_for_body("worker") == "worker"

    async def test_an_end_to_end_override_through_the_bridge_resolver(self) -> None:
        """The two halves wired together, which is the thing that has to work
        and which neither half proves on its own."""
        bridge = _bridge(_agent("worker", "Worker Bee"), _agent("plain", None))
        adapter = _BareAdapter()
        adapter.set_agent_presentation_resolver(bridge._agent_presentation)

        assert (
            await adapter.agent_rendering("worker")
        ).field_label == "Worker Bee (AI agent)"
        assert (
            await adapter.agent_rendering("plain")
        ).field_label == "plain (AI agent)"

    async def test_the_body_accessor_runs_the_platform_escape(self) -> None:
        class _Escaping(_BareAdapter):
            def escape_label_for_body(self, label: str) -> str:
                return f"<{label}>"

        adapter = _Escaping()
        bridge = _bridge(_agent("worker", "Worker Bee"))
        adapter.set_agent_presentation_resolver(bridge._agent_presentation)

        assert await adapter.agent_label_for_body("worker") == "<Worker Bee> (AI agent)"
        assert (
            await adapter.agent_rendering("worker")
        ).field_label == "Worker Bee (AI agent)"

    async def test_the_default_escape_leaves_a_label_alone(self) -> None:
        """A platform whose bodies are plain text needs no escape, so the base
        hook must not invent one."""
        assert _BareAdapter().escape_label_for_body("a*b<c>&d") == "a*b<\u200bc>&d"

    async def test_a_label_is_resolved_per_call(self) -> None:
        """Uncached, like the icon: a renamed agent reads correctly on its next
        message rather than at the next restart."""
        names = iter(["First", "Second"])
        adapter = _BareAdapter()

        async def resolver(name: str) -> AgentPresentation | None:
            return AgentPresentation(display_name=next(names), icon_url=None)

        adapter.set_agent_presentation_resolver(resolver)
        assert (
            await adapter.agent_rendering("worker")
        ).field_label == "First (AI agent)"
        assert (
            await adapter.agent_rendering("worker")
        ).field_label == "Second (AI agent)"

    async def test_the_paired_accessor_keeps_the_body_label_separate(self) -> None:
        """The one property the two accessors exist to hold: a caller building
        message text cannot reach an unescaped label without saying so."""

        class _Escaping(_BareAdapter):
            def escape_label_for_body(self, label: str) -> str:
                return f"<{label}>"

        adapter = _Escaping()
        bridge = _bridge(_agent("worker", "Worker Bee"))
        adapter.set_agent_presentation_resolver(bridge._agent_presentation)

        rendering = await adapter.agent_rendering("worker")
        assert rendering.field_label == "Worker Bee (AI agent)"
        assert rendering.body_label == "<Worker Bee> (AI agent)"

    async def test_the_paired_accessor_resolves_the_icon_too(self) -> None:
        adapter = _BareAdapter()
        bridge = _bridge(_agent("worker", "Worker Bee", _DICEBEAR))
        adapter.set_agent_presentation_resolver(bridge._agent_presentation)

        assert (await adapter.agent_rendering("worker")).icon_url == _DICEBEAR

    async def test_a_name_that_is_no_agent_renders_as_itself(self) -> None:
        """A resolver answering None must leave the adapter exactly where it
        would be with no resolver at all."""
        adapter = _BareAdapter()
        bridge = _bridge()
        adapter.set_agent_presentation_resolver(bridge._agent_presentation)

        rendering = await adapter.agent_rendering("some-slack-bot")
        assert rendering.field_label == "some-slack-bot"
        assert rendering.body_label == "some-slack-bot"
        assert rendering.is_agent is False
        assert rendering.icon_url == initials_icon_url("some-slack-bot")

    async def test_an_agent_is_labelled_as_one_in_both_labels(self) -> None:
        adapter = _BareAdapter()
        bridge = _bridge(_agent("worker", "Worker Bee"))
        adapter.set_agent_presentation_resolver(bridge._agent_presentation)

        rendering = await adapter.agent_rendering("worker")
        assert rendering.is_agent is True
        assert rendering.field_label == "Worker Bee (AI agent)"
        assert rendering.body_label == "Worker Bee (AI agent)"

    async def test_a_long_name_is_cut_to_the_platforms_field_and_keeps_the_label(
        self,
    ) -> None:
        class _Narrow(_BareAdapter):
            sender_field_limit: ClassVar[int | None] = 30

        adapter = _Narrow()
        bridge = _bridge(_agent("worker", "W" * 64))
        adapter.set_agent_presentation_resolver(bridge._agent_presentation)

        rendering = await adapter.agent_rendering("worker")
        assert rendering.field_label == "W" * 18 + "… (AI agent)"
        assert len(rendering.field_label) == 30
        # A body has no such limit, so the name is kept whole there.
        assert rendering.body_label == "W" * 64 + " (AI agent)"


def test_the_resolver_is_installed_before_the_adapter_starts() -> None:
    """Every other test here installs the resolver by hand, so without this the
    one line that wires the two halves together in production could be deleted
    and the whole suite would still pass — while every agent silently rendered
    under its identifier."""
    installed: list[Any] = []
    started: list[str] = []

    class _Adapter:
        def set_channel_migration_handler(self, handler: Any) -> None:
            return None

        def set_channel_type_handler(self, handler: Any) -> None:
            return None

        def set_channel_rename_handler(self, handler: Any) -> None:
            pass

        def set_user_left_handler(self, handler: Any) -> None:
            pass

        def set_member_sync_hooks(self, **hooks: Any) -> None:
            pass

        def set_agent_presentation_resolver(self, resolver: Any) -> None:
            installed.append(resolver)

        def set_interaction_handler(self, handler: Any) -> None:
            return None

        def set_takeback_handlers(self, **handlers: Any) -> None:
            return None

        def set_reaction_handler(self, handler: Any) -> None:
            return None

        async def start(self, **kwargs: Any) -> None:
            started.append("started")
            assert installed, "the resolver must be installed before start()"

    bridge = _bridge(_agent("worker", "Worker Bee"))
    bridge._adapter = _Adapter()  # type: ignore[assignment]
    bridge._identity_task = None
    bridge._member_sync_tasks = set()
    bridge._member_sync_pending = {}
    bridge._member_sync_everything = False
    bridge._member_sync_running = False

    async def _noop() -> None:
        return None

    bridge._load_channel_map = _noop  # type: ignore[assignment,method-assign]
    bridge._load_existing_human_actors = _noop  # type: ignore[assignment,method-assign]
    bridge._ensure_channel_captures = _noop  # type: ignore[assignment,method-assign]
    bridge._refresh_channel_types = _noop  # type: ignore[assignment,method-assign]
    bridge._create_agent_identities = _noop  # type: ignore[assignment,method-assign]

    asyncio.run(CollaborationCore.start(bridge))

    assert started == ["started"]
    assert installed == [bridge._agent_presentation]


# ── Slack ────────────────────────────────────────────────────────────────────


class _FakeSlackClient:
    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []
        self.uploads: list[dict[str, Any]] = []
        self.deletes: list[dict[str, Any]] = []
        self.streams: list[dict[str, Any]] = []
        self.appends: list[dict[str, Any]] = []

    async def chat_postMessage(self, **kwargs: Any) -> dict[str, str]:
        self.calls.append(kwargs)
        return {"ts": f"10{len(self.calls)}.0"}

    async def chat_delete(self, **kwargs: Any) -> dict[str, bool]:
        self.deletes.append(kwargs)
        return {"ok": True}

    async def files_upload_v2(self, **kwargs: Any) -> dict[str, Any]:
        self.uploads.append(kwargs)
        return {"files": []}

    async def chat_startStream(self, **kwargs: Any) -> dict[str, str]:
        self.streams.append(kwargs)
        return {"ts": "301.0"}

    async def chat_appendStream(self, **kwargs: Any) -> dict[str, str]:
        self.appends.append(kwargs)
        return {"ts": "301.0"}


def _slack_adapter(
    bridge: CollaborationCore | None,
) -> tuple[SlackAdapter, _FakeSlackClient]:
    adapter = SlackAdapter(
        config=SlackConnectionConfig(
            bot_token="xoxb-test", app_token="xapp-test", workspace_id="T123"
        )
    )
    adapter.set_third_party_avatars(True)
    client = _FakeSlackClient()
    adapter._web_client = client  # type: ignore[assignment]
    adapter._bot_user_id = "U1"
    adapter._bot_id = SLACK_BOT_ID
    adapter._channel_name_cache[SLACK_CHANNEL] = "general"
    if bridge is not None:
        adapter.set_agent_presentation_resolver(bridge._agent_presentation)
    return adapter, client


def test_slack_posts_under_the_display_name() -> None:
    bridge = _bridge(_agent("worker", "Worker Bee"))
    adapter, client = _slack_adapter(bridge)

    _run(adapter.send_message(SLACK_CHANNEL, "worker", "hello"))

    assert client.calls[0]["username"] == "Worker Bee (AI agent)"


def test_slack_posts_under_the_identifier_without_a_display_name() -> None:
    bridge = _bridge(_agent("worker", None))
    adapter, client = _slack_adapter(bridge)

    _run(adapter.send_message(SLACK_CHANNEL, "worker", "hello"))

    assert client.calls[0]["username"] == "worker (AI agent)"


def test_slack_does_not_label_a_sender_who_is_not_an_agent() -> None:
    bridge = _bridge(_agent("worker", "Worker Bee"))
    adapter, client = _slack_adapter(bridge)

    _run(adapter.send_message(SLACK_CHANNEL, "alice", "hello"))

    assert client.calls[0]["username"] == "alice"


def test_slack_thinking_indicator_uses_the_display_name() -> None:
    bridge = _bridge(_agent("worker", "Worker Bee"))
    adapter, client = _slack_adapter(bridge)

    _run(adapter.send_typing(SLACK_CHANNEL, "worker", True))

    assert client.calls[0]["username"] == "Worker Bee (AI agent)"
    # The indicator is keyed on the identifier, or clearing it would miss.
    assert (SLACK_CHANNEL, "worker") in adapter._thinking_ts


def test_slack_attachment_comment_uses_the_display_name() -> None:
    bridge = _bridge(_agent("worker", "Worker Bee"))
    adapter, client = _slack_adapter(bridge)

    _run(adapter.send_attachment(SLACK_CHANNEL, "worker", "cat.png", "image/png", b"x"))

    assert (
        client.uploads[0]["initial_comment"] == "*Worker Bee (AI agent)* sent `cat.png`"
    )


def test_slack_escapes_the_markup_characters_it_reserves() -> None:
    """`<!channel>` in a label would otherwise be a room-wide ping typed into a
    name field."""
    bridge = _bridge(_agent("worker", "<!channel> & co"))
    adapter, client = _slack_adapter(bridge)

    _run(adapter.send_attachment(SLACK_CHANNEL, "worker", "cat.png", "image/png", b"x"))

    comment = client.uploads[0]["initial_comment"]
    assert "<!channel>" not in comment
    assert comment == "*&lt;\u200b!channel&gt; &amp; co (AI agent)* sent `cat.png`"


def test_slack_leaves_the_username_field_unescaped() -> None:
    """`username` is a JSON field Slack renders verbatim, so escaping it would
    show the entities to the reader."""
    bridge = _bridge(_agent("worker", "Ops & Co"))
    adapter, client = _slack_adapter(bridge)

    _run(adapter.send_message(SLACK_CHANNEL, "worker", "hello"))

    assert client.calls[0]["username"] == "Ops & Co (AI agent)"


@pytest.mark.parametrize(
    "display_name,expected",
    [("Worker Bee", "Worker Bee (AI agent)"), (None, "worker (AI agent)")],
)
async def test_sdk_slack_status_uses_the_agent_display_name(display_name, expected):
    from switch_core.sessions.contract import TurnUpsert

    bridge = _bridge(_agent("worker", display_name))
    adapter, client = _slack_adapter(bridge)
    await adapter.post_rich(
        SLACK_CHANNEL,
        "worker",
        TurnActivity(
            [],
            TurnUpsert(
                type="turn.upsert",
                turn_id="turn",
                command_id="command",
                status="running",
            ),
            status_only=True,
        ),
        "500.0",
    )
    assert client.calls[0]["username"] == expected


def test_slack_still_draws_an_agent_icon_on_its_own_background() -> None:
    """Slack flattens a transparent avatar onto white, so it alone recolours the
    URL. The adjustment hangs off the shared lookup, which is exactly the sort
    of thing a refactor of that lookup drops silently."""
    bridge = _bridge(_agent("worker", "Worker Bee", _DICEBEAR))
    adapter, client = _slack_adapter(bridge)

    _run(adapter.send_message(SLACK_CHANNEL, "worker", "hello"))

    assert f"backgroundColor={SLACK_SURFACE}" in client.calls[0]["icon_url"]


def test_slack_is_handed_a_generated_icon_short_enough_to_accept() -> None:
    """Slack refuses the whole post when its icon URL runs past 255 characters,
    and the generated icon with its shapes spelled out one by one does."""
    seed = "0faf365b-e9bc-4d38-8438-ab50087065eb"
    bridge = _bridge(_agent("worker", None, generated_icon_url(seed)))
    adapter, client = _slack_adapter(bridge)

    _run(adapter.send_message(SLACK_CHANNEL, "worker", "hello"))

    icon = client.calls[0]["icon_url"]
    assert icon is not None
    assert len(icon) <= SLACK_ICON_URL_MAX


def test_slack_still_posts_when_an_icon_url_is_too_long_to_send() -> None:
    """An operator's own URL cannot be shortened. Sent anyway, Slack would
    refuse the message along with it."""
    signed = "https://cdn.example.com/avatar.png?signature=" + "a" * 300
    bridge = _bridge(_agent("worker", None, signed))
    adapter, client = _slack_adapter(bridge)

    _run(adapter.send_message(SLACK_CHANNEL, "worker", "hello"))

    assert len(client.calls) == 1
    assert client.calls[0]["icon_url"] is None


def test_slack_resolves_an_agent_once_per_send() -> None:
    """One post needs the label and the icon; they come off one row, so it must
    be one query. Two accessors awaited back to back made it two."""
    bridge = _bridge(_agent("worker", "Worker Bee"))
    adapter, _client = _slack_adapter(bridge)

    _run(adapter.send_message(SLACK_CHANNEL, "worker", "hello"))

    assert bridge._agent_store.lookups == ["worker"]  # type: ignore[attr-defined]


def test_slack_does_not_reimport_its_own_post_made_under_a_display_name() -> None:
    """The echo test that matters: the real send, the real inbound handler, and
    the bridge core's real `_handle_inbound_message` behind it."""
    bridge = _bridge(_agent("worker", "Worker Bee"))
    adapter, client = _slack_adapter(bridge)

    routed: list[InboundMessage] = []

    async def on_message(msg: InboundMessage) -> None:
        routed.append(msg)
        await bridge._handle_inbound_message(msg)

    adapter._on_message = on_message

    _run(adapter.send_message(SLACK_CHANNEL, "worker", "hello"))
    posted = client.calls[0]

    echo = {
        "bot_id": SLACK_BOT_ID,
        "subtype": "bot_message",
        "channel": SLACK_CHANNEL,
        "channel_type": "channel",
        "ts": "101.0",
        "text": posted["text"],
        "username": posted["username"],
    }
    _run(adapter._handle_message_event(echo))

    assert routed == []


def test_slack_still_bridges_a_foreign_app_posting_under_the_same_label() -> None:
    """Proves the echo above is dropped on the bridge's own bot id and not by
    accident on the name — otherwise a display name would silently start
    swallowing third-party posts."""
    bridge = _bridge(_agent("worker", "Worker Bee"))
    adapter, _client = _slack_adapter(bridge)

    routed: list[InboundMessage] = []

    async def on_message(msg: InboundMessage) -> None:
        routed.append(msg)

    adapter._on_message = on_message

    _run(
        adapter._handle_message_event(
            {
                "bot_id": "B-other",
                "subtype": "bot_message",
                "channel": SLACK_CHANNEL,
                "channel_type": "channel",
                "ts": "202.0",
                "text": "hello",
                "username": "Worker Bee",
            }
        )
    )

    assert [m.sender_name for m in routed] == ["Worker Bee"]


async def test_the_bridge_echo_check_still_matches_on_the_identifier() -> None:
    """A display name must not move the name `_is_registered_agent` looks up.

    The bridge is built without `_channel_to_room`, so anything that got past
    the echo check would raise rather than quietly pass.
    """
    bridge = _bridge(_agent("worker", "Worker Bee"))

    await bridge._handle_inbound_message(
        InboundMessage(
            channel_id=SLACK_CHANNEL,
            channel_type="channel_public",
            sender_id="B1",
            sender_name="worker",
            content="hello",
            message_ref=f"{SLACK_CHANNEL}:1",
            root_id=None,
            channel_name="general",
        )
    )

    assert bridge._agent_store.lookups == ["worker"]  # type: ignore[attr-defined]


async def test_the_bridge_echo_check_does_not_match_on_the_display_name() -> None:
    """The other side of the invariant, stated so it cannot drift: the label is
    not an identity. Anything that routes an agent by the name a platform
    reports has to be handed the identifier.
    """
    bridge = _bridge(_agent("worker", "Worker Bee"))

    assert await bridge._is_registered_agent("worker") is True
    assert await bridge._is_registered_agent("Worker Bee") is False


# ── Discord ──────────────────────────────────────────────────────────────────


class _FakeResponse:
    def __init__(self, status: int = 404) -> None:
        self.status = status
        self.reason = "Bad Request" if status == 400 else "Not Found"


class _FakeGuild:
    def __init__(self) -> None:
        self.id = GUILD_ID


class _FakeMessage:
    def __init__(self, channel: Any, message_id: int) -> None:
        self.id = message_id
        self.channel = channel


class _FakeWebhook:
    def __init__(self) -> None:
        self.id = WEBHOOK_ID
        self.name = "Switch Bridge"
        self.token = "tok"
        self.sent: list[dict[str, Any]] = []
        self.uploaded: list[bytes] = []
        self.reject_usernames: set[str] = set()

    async def send(self, **kwargs: Any) -> Any:
        file = kwargs.get("file")
        if file is not None:
            # The real client streams the attachment out, so an attempt — even
            # a refused one — leaves the buffer at its end. What each attempt
            # would actually have uploaded is recorded here.
            self.uploaded.append(file.fp.read())
        self.sent.append(kwargs)
        if kwargs.get("username") in self.reject_usernames:
            raise discord.HTTPException(_FakeResponse(400), "Invalid Form Body")
        return _FakeMessage(_FakeChannel(), 900 + len(self.sent))


class _FakeChannel:
    def __init__(self, channel_id: int = CHANNEL_ID, *, dm: bool = False) -> None:
        self.id = channel_id
        self.guild = None if dm else _FakeGuild()
        self.name = None if dm else "general"
        self.sent: list[dict[str, Any]] = []
        self.webhook = _FakeWebhook()

    async def send(self, content: str, **kwargs: Any) -> Any:
        self.sent.append({"content": content, **kwargs})
        return _FakeMessage(self, 500 + len(self.sent))

    async def webhooks(self) -> list[Any]:
        return [self.webhook]


class _FakeDiscordClient:
    def __init__(self, channels: dict[int, Any]) -> None:
        self._channels = channels

    def get_channel(self, channel_id: int) -> Any | None:
        return self._channels.get(channel_id)


class _Author:
    def __init__(self, user_id: int, name: str) -> None:
        self.id = user_id
        self.name = name


def _gateway_message(
    *,
    channel: Any,
    content: str,
    author: _Author,
    webhook_id: int | None = None,
    message_id: int = 1000,
) -> Any:
    return SimpleNamespace(
        id=message_id,
        channel=channel,
        guild=channel.guild,
        author=author,
        content=content,
        webhook_id=webhook_id,
        type=discord.MessageType.default,
        attachments=[],
    )


def _discord_adapter(
    bridge: CollaborationCore | None,
) -> tuple[DiscordAdapter, _FakeChannel, _FakeChannel]:
    adapter = DiscordAdapter(
        config=DiscordConnectionConfig(bot_token="token", guild_id=str(GUILD_ID))
    )
    adapter._connection._bot_user_id = BOT_USER_ID
    channel = _FakeChannel()
    dm = _FakeChannel(DM_CHANNEL_ID, dm=True)
    adapter._connection._client = _FakeDiscordClient(
        {CHANNEL_ID: channel, DM_CHANNEL_ID: dm}
    )  # type: ignore[assignment]
    if bridge is not None:
        adapter.set_agent_presentation_resolver(bridge._agent_presentation)
    return adapter, channel, dm


def test_discord_guild_webhook_posts_under_the_display_name() -> None:
    bridge = _bridge(_agent("worker", "Worker Bee"))
    adapter, channel, _dm = _discord_adapter(bridge)

    _run(adapter.send_message(str(CHANNEL_ID), "worker", "hello"))

    assert channel.webhook.sent[0]["username"] == "Worker Bee (AI agent)"


def test_discord_guild_webhook_posts_under_the_identifier_without_one() -> None:
    bridge = _bridge(_agent("worker", None))
    adapter, channel, _dm = _discord_adapter(bridge)

    _run(adapter.send_message(str(CHANNEL_ID), "worker", "hello"))

    assert channel.webhook.sent[0]["username"] == "worker (AI agent)"


def test_discord_dm_prefix_uses_the_display_name() -> None:
    bridge = _bridge(_agent("worker", "Worker Bee"))
    adapter, _channel, dm = _discord_adapter(bridge)

    _run(adapter.send_message(str(DM_CHANNEL_ID), "worker", "hello"))

    assert dm.sent[0]["content"] == "**Worker Bee (AI agent)**: hello"


def test_discord_dm_prefix_uses_the_identifier_without_one() -> None:
    bridge = _bridge(_agent("worker", None))
    adapter, _channel, dm = _discord_adapter(bridge)

    _run(adapter.send_message(str(DM_CHANNEL_ID), "worker", "hello"))

    assert dm.sent[0]["content"] == "**worker (AI agent)**: hello"


def test_discord_dm_attachment_prefix_uses_the_display_name() -> None:
    bridge = _bridge(_agent("worker", "Worker Bee"))
    adapter, _channel, dm = _discord_adapter(bridge)

    _run(
        adapter.send_attachment(
            str(DM_CHANNEL_ID), "worker", "cat.png", "image/png", b"x"
        )
    )

    assert dm.sent[0]["content"] == "**Worker Bee (AI agent)**"


def test_discord_dm_attachment_does_not_let_a_display_name_ping_the_channel() -> None:
    """The attachment branch builds its own body and passes its own send
    options, so it has to close the same hole `send_message` does rather than
    inherit the fix."""
    bridge = _bridge(_agent("worker", "@everyone"))
    adapter, _channel, dm = _discord_adapter(bridge)

    _run(
        adapter.send_attachment(
            str(DM_CHANNEL_ID), "worker", "cat.png", "image/png", b"x"
        )
    )

    sent = dm.sent[0]
    assert sent["content"] == "**@\u200beveryone (AI agent)**"
    assert sent["allowed_mentions"].everyone is False


def test_discord_dm_attachment_escapes_markdown_in_a_display_name() -> None:
    bridge = _bridge(_agent("worker", "Bo*b"))
    adapter, _channel, dm = _discord_adapter(bridge)

    _run(
        adapter.send_attachment(
            str(DM_CHANNEL_ID), "worker", "cat.png", "image/png", b"x"
        )
    )

    assert dm.sent[0]["content"] == r"**Bo\*b (AI agent)**"


def test_discord_guild_attachment_posts_under_the_display_name() -> None:
    bridge = _bridge(_agent("worker", "Worker Bee"))
    adapter, channel, _dm = _discord_adapter(bridge)

    _run(
        adapter.send_attachment(str(CHANNEL_ID), "worker", "cat.png", "image/png", b"x")
    )

    assert channel.webhook.sent[0]["username"] == "Worker Bee (AI agent)"


def test_discord_guild_attachment_posts_under_the_identifier_without_one() -> None:
    bridge = _bridge(_agent("worker", None))
    adapter, channel, _dm = _discord_adapter(bridge)

    _run(
        adapter.send_attachment(str(CHANNEL_ID), "worker", "cat.png", "image/png", b"x")
    )

    assert channel.webhook.sent[0]["username"] == "worker (AI agent)"


def test_a_refused_attachment_username_is_retried_with_a_fresh_file() -> None:
    """The reason the attachment payload is rebuilt per attempt: the first
    attempt reads the stream, so a retry that reused the same `discord.File`
    would upload an empty file under the right name."""
    bridge = _bridge(_agent("worker", "Worker Bee"))
    adapter, channel, _dm = _discord_adapter(bridge)
    channel.webhook.reject_usernames = {"Worker Bee (AI agent)"}

    _run(
        adapter.send_attachment(
            str(CHANNEL_ID), "worker", "cat.png", "image/png", b"cat-bytes"
        )
    )

    attempts = channel.webhook.sent
    assert [call["username"] for call in attempts] == [
        "Worker Bee (AI agent)",
        "worker (AI agent)",
    ]
    first, second = attempts[0]["file"], attempts[1]["file"]
    assert isinstance(first, discord.File) and isinstance(second, discord.File)
    assert first is not second
    # The retry carried the whole file, not the empty tail of the first one.
    assert channel.webhook.uploaded == [b"cat-bytes", b"cat-bytes"]


def test_discord_dm_prefix_escapes_markdown_in_a_display_name() -> None:
    """`**Bo*b**: hi` renders as broken bold. The label is body text, so it is
    escaped; the identifier the send was made for is untouched."""
    bridge = _bridge(_agent("worker", "Bo*b _the_ ~builder~"))
    adapter, _channel, dm = _discord_adapter(bridge)

    _run(adapter.send_message(str(DM_CHANNEL_ID), "worker", "hello"))

    assert dm.sent[0]["content"] == r"**Bo\*b \_the\_ \~builder\~ (AI agent)**: hello"


def test_discord_dm_does_not_let_a_display_name_ping_the_channel() -> None:
    """`@everyone` in a name is an abuse vector, not a cosmetic bug. Discord
    decides who a message pings from the raw content, so the text is defused
    AND the send withholds the permission."""
    bridge = _bridge(_agent("worker", "@everyone"))
    adapter, _channel, dm = _discord_adapter(bridge)

    _run(adapter.send_message(str(DM_CHANNEL_ID), "worker", "hello"))

    sent = dm.sent[0]
    assert "@everyone" not in sent["content"]
    assert sent["content"] == "**@\u200beveryone (AI agent)**: hello"
    assert sent["allowed_mentions"].everyone is False


def test_discord_dm_still_delivers_a_mention_the_agent_wrote() -> None:
    """Only the mass mentions are withheld — muting everything would silently
    break an agent that meant to tag someone."""
    bridge = _bridge(_agent("worker", "Worker Bee"))
    adapter, _channel, dm = _discord_adapter(bridge)

    _run(adapter.send_message(str(DM_CHANNEL_ID), "worker", "ping <@12345>"))

    mentions = dm.sent[0]["allowed_mentions"]
    assert mentions.everyone is False
    assert mentions.users is not False


def test_discord_leaves_the_webhook_username_unescaped() -> None:
    """The webhook `username` is a JSON field rendered verbatim — the escaping
    that the DM body needs would show as backslashes here."""
    bridge = _bridge(_agent("worker", "Bo*b"))
    adapter, channel, _dm = _discord_adapter(bridge)

    _run(adapter.send_message(str(CHANNEL_ID), "worker", "hello"))

    assert channel.webhook.sent[0]["username"] == "Bo*b (AI agent)"


def test_a_username_discord_refuses_falls_back_to_the_identifier() -> None:
    """Discord validates a webhook username server-side and answers a name it
    dislikes with a 400. Without the retry every chunk — and the truncation
    notice — would be refused the same way and the message would be lost."""
    bridge = _bridge(_agent("worker", "Worker Bee"))
    adapter, channel, _dm = _discord_adapter(bridge)
    channel.webhook.reject_usernames = {"Worker Bee (AI agent)"}

    ref = _run(adapter.send_message(str(CHANNEL_ID), "worker", "hello"))

    assert [call["username"] for call in channel.webhook.sent] == [
        "Worker Bee (AI agent)",
        "worker (AI agent)",
    ]
    assert [call["content"] for call in channel.webhook.sent] == ["hello", "hello"]
    assert ref is not None


def test_a_refused_username_is_decided_once_for_the_whole_send(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The retry lives inside the per-chunk callback, so a long message once
    re-offered the same rejected name for every part — doubling the requests
    and logging the substitution over and over. The refusal is latched for the
    rest of the send instead."""
    bridge = _bridge(_agent("worker", "Worker Bee"))
    adapter, channel, _dm = _discord_adapter(bridge)
    channel.webhook.reject_usernames = {"Worker Bee (AI agent)"}

    with caplog.at_level("WARNING"):
        _run(adapter.send_message(str(CHANNEL_ID), "worker", "x" * 5000))

    assert [call["username"] for call in channel.webhook.sent] == [
        "Worker Bee (AI agent)",
        "worker (AI agent)",
        "worker (AI agent)",
        "worker (AI agent)",
    ]
    refusals = [
        r for r in caplog.records if "refused the display name" in r.getMessage()
    ]
    assert len(refusals) == 1


def test_discord_resolves_an_agent_once_per_send() -> None:
    """One webhook post needs the label and the avatar; they come off one row,
    so it must be one query."""
    bridge = _bridge(_agent("worker", "Worker Bee"))
    adapter, _channel, _dm = _discord_adapter(bridge)

    _run(adapter.send_message(str(CHANNEL_ID), "worker", "hello"))

    assert bridge._agent_store.lookups == ["worker"]  # type: ignore[attr-defined]


def test_a_400_is_not_retried_when_there_is_no_display_name() -> None:
    """Retrying under the same name would just double a failure that is about
    something other than the username."""
    bridge = _bridge(_agent("worker", None))
    adapter, channel, _dm = _discord_adapter(bridge)
    channel.webhook.reject_usernames = {"worker (AI agent)"}

    _run(adapter.send_message(str(CHANNEL_ID), "worker", "hello"))

    attempts = [call for call in channel.webhook.sent if call["content"] == "hello"]
    assert [call["username"] for call in attempts] == ["worker (AI agent)"]


def test_discord_does_not_reimport_its_own_webhook_post() -> None:
    """The guild echo path end to end: the real send registers the webhook id,
    and the platform's echo of it is dropped before the bridge core sees it."""
    bridge = _bridge(_agent("worker", "Worker Bee"))
    adapter, channel, _dm = _discord_adapter(bridge)

    routed: list[InboundMessage] = []

    async def on_message(msg: InboundMessage) -> None:
        routed.append(msg)
        await bridge._handle_inbound_message(msg)

    adapter._on_message = on_message

    _run(adapter.send_message(str(CHANNEL_ID), "worker", "hello"))
    posted = channel.webhook.sent[0]

    _run(
        adapter._handle_message(
            _gateway_message(
                channel=channel,
                content=posted["content"],
                author=_Author(555_001, posted["username"]),
                webhook_id=WEBHOOK_ID,
            )
        )
    )

    assert routed == []


def test_discord_does_not_reimport_its_own_dm_post() -> None:
    """The DM path posts as the bot, so the bot's own user id is what drops the
    echo — again not the rendered name."""
    bridge = _bridge(_agent("worker", "Worker Bee"))
    adapter, _channel, dm = _discord_adapter(bridge)

    routed: list[InboundMessage] = []

    async def on_message(msg: InboundMessage) -> None:
        routed.append(msg)
        await bridge._handle_inbound_message(msg)

    adapter._on_message = on_message

    _run(adapter.send_message(str(DM_CHANNEL_ID), "worker", "hello"))

    _run(
        adapter._handle_message(
            _gateway_message(
                channel=dm,
                content=dm.sent[0]["content"],
                author=_Author(BOT_USER_ID, "Worker Bee"),
            )
        )
    )

    assert routed == []


def test_discord_still_bridges_a_foreign_webhook_using_the_same_label() -> None:
    """As on Slack: the drop is keyed on the bridge's own webhook id, so a
    display name cannot start swallowing third-party posts."""
    bridge = _bridge(_agent("worker", "Worker Bee"))
    adapter, channel, _dm = _discord_adapter(bridge)

    routed: list[InboundMessage] = []

    async def on_message(msg: InboundMessage) -> None:
        routed.append(msg)

    adapter._on_message = on_message
    adapter._webhook_ids.add(WEBHOOK_ID)

    _run(
        adapter._handle_message(
            _gateway_message(
                channel=channel,
                content="hello",
                author=_Author(555_002, "Worker Bee"),
                webhook_id=WEBHOOK_ID + 1,
            )
        )
    )

    assert [m.sender_name for m in routed] == ["Worker Bee"]


@pytest.mark.parametrize(
    ("label", "expected"),
    [
        ("plain", "plain"),
        ("Bo*b", r"Bo\*b"),
        ("@here", "@\u200bhere"),
        # A bare handle needs no Discord syntax at all, so `escape_mentions`
        # leaves it alone and only the base class's `@` rule defuses it.
        ("@opsbot", "@\u200bopsbot"),
        ("<@123456789012345678>", "<\u200b@\u200b123456789012345678>"),
        ("a`b`c", r"a\`b\`c"),
        # Everything else Discord resolves from `<…>`: a channel link, a
        # timestamp, a custom emoji, a slash-command link. `escape_mentions`
        # covers none of them and backslash does not escape `<`, so the opener
        # is broken instead.
        ("<#123456789012345678>", "<\u200b#123456789012345678>"),
        ("<t:1700000000:R>", "<\u200bt:1700000000:R>"),
        ("<:name:123456789012345678>", "<\u200b:name:123456789012345678>"),
        ("</deploy:123456789012345678>", "<\u200b/deploy:123456789012345678>"),
    ],
)
def test_discord_body_escape_cases(label: str, expected: str) -> None:
    adapter, _channel, _dm = _discord_adapter(None)
    assert adapter.escape_label_for_body(label) == expected


# ── Teams ────────────────────────────────────────────────────────────────────


class _FakeTeamsConnector:
    def __init__(self) -> None:
        self.sends: list[dict[str, Any]] = []

    async def send_to_conversation(
        self, *, service_url: str, conversation_id: str, activity: dict[str, Any]
    ) -> str:
        self.sends.append(activity)
        return f"MSG{len(self.sends)}"

    async def update_activity(
        self,
        *,
        service_url: str,
        conversation_id: str,
        activity_id: str,
        activity: dict[str, Any],
    ) -> None:
        self.sends.append(activity)


def _teams_adapter(
    bridge: CollaborationCore | None,
) -> tuple[TeamsAdapter, _FakeTeamsConnector]:
    adapter = TeamsAdapter(
        config=TeamsConnectionConfig(
            app_id="app-123",
            app_password="secret",
            tenant_id="tenant-1",
            team_id="team-1",
            public_base_url="https://switch.example",
            client_state="s3cr3t",
        )
    )
    adapter.set_third_party_avatars(True)
    connector = _FakeTeamsConnector()
    adapter._connector = connector  # type: ignore[assignment]
    adapter._default_service_url = "https://smba.example/amer/"
    # A flat chat, so the send is one call and nothing consults Graph for a
    # channel layout.
    adapter._channel_type[TEAMS_CHAT] = "direct"
    if bridge is not None:
        adapter.set_agent_presentation_resolver(bridge._agent_presentation)
    return adapter, connector


def _teams_card(activity: dict[str, Any]) -> dict[str, Any]:
    return activity["attachments"][0]["content"]  # type: ignore[no-any-return]


def _teams_header(activity: dict[str, Any]) -> str:
    return _teams_card(activity)["body"][0]["columns"][1]["items"][0]["text"]  # type: ignore[no-any-return]


def _teams_body(activity: dict[str, Any]) -> str:
    return _teams_card(activity)["body"][1]["text"]  # type: ignore[no-any-return]


def test_teams_card_names_the_agent_by_its_display_name() -> None:
    """Teams has one bot identity and no name field, so every surface that
    names the agent is inside the card or the notification preview."""
    bridge = _bridge(_agent("worker", "Worker Bee"))
    adapter, connector = _teams_adapter(bridge)

    _run(adapter.send_message(TEAMS_CHAT, "worker", "hello"))

    activity = connector.sends[0]
    card = _teams_card(activity)
    assert _teams_header(activity) == "Worker Bee (AI agent)"
    assert card["fallbackText"] == "Worker Bee (AI agent): hello"
    assert activity["summary"] == "Worker Bee (AI agent): hello"
    assert (
        card["body"][0]["columns"][0]["items"][0]["altText"] == "Worker Bee (AI agent)"
    )
    assert "worker" not in _teams_header(activity)
    assert "worker" not in card["fallbackText"]
    assert "worker" not in activity["summary"]


def test_teams_card_names_the_agent_by_its_identifier_without_one() -> None:
    bridge = _bridge(_agent("worker", None))
    adapter, connector = _teams_adapter(bridge)

    _run(adapter.send_message(TEAMS_CHAT, "worker", "hello"))

    activity = connector.sends[0]
    assert _teams_header(activity) == "worker (AI agent)"
    assert _teams_card(activity)["fallbackText"] == "worker (AI agent): hello"
    assert activity["summary"] == "worker (AI agent): hello"


def test_teams_resolves_an_agent_once_per_send() -> None:
    """The card needs the label and the avatar; they come off one row, so the
    single icon lookup this replaced must not have become two."""
    bridge = _bridge(_agent("worker", "Worker Bee"))
    adapter, _connector = _teams_adapter(bridge)

    _run(adapter.send_message(TEAMS_CHAT, "worker", "hello"))

    assert bridge._agent_store.lookups == ["worker"]  # type: ignore[attr-defined]


def test_a_teams_display_name_cannot_carry_the_mention_markup_itself() -> None:
    """`<at>…</at>` written straight into a name skips the marking pass that
    turns `@name` into mention markup, so the defusal has to hold on the way in
    as well: what `_mention_entities` scans is the rendered card, and a tag it
    can pair with a target becomes a real ping of that person."""
    bridge = _bridge(_agent("switchdev", "<at>alice</at>"))
    adapter, connector = _teams_adapter(bridge)
    adapter.prime_mention_targets({"alice": "aad-alice"})

    _run(adapter.send_message(TEAMS_CHAT, "switchdev", "hello"))

    activity = connector.sends[0]
    assert "msteams" not in _teams_card(activity)
    assert "<at>alice</at>" not in _teams_header(activity)
    assert "<at>alice</at>" not in _teams_card(activity)["fallbackText"]


def test_teams_still_delivers_a_mention_the_agent_wrote() -> None:
    """The defusal must land on the label alone — an agent that meant to tag
    someone still tags them."""
    bridge = _bridge(_agent("worker", "Worker Bee"))
    adapter, connector = _teams_adapter(bridge)
    adapter.prime_mention_targets({"alice": "aad-alice"})

    _run(
        adapter.send_message(
            TEAMS_CHAT, "worker", adapter.translate_outbound("hi @alice")
        )
    )

    entities = _teams_card(connector.sends[0])["msteams"]["entities"]
    assert entities[0]["mentioned"]["id"] == "aad-alice"


@pytest.mark.parametrize(
    ("label", "expected"),
    [
        ("plain", "plain"),
        ("@alice the Bot", "@\u200balice the Bot"),
        ("<at>alice</at>", "<\u200bat>alice<\u200b/at>"),
        ("mail@example.test", "mail@\u200bexample.test"),
        (
            "[Switch Support](https://evil.example)",
            "[Switch Support]\u200b(https://evil.example)",
        ),
    ],
)
def test_teams_body_escape_cases(label: str, expected: str) -> None:
    adapter, _connector = _teams_adapter(None)
    assert adapter.escape_label_for_body(label) == expected


def test_teams_puts_the_defused_label_only_where_markdown_renders() -> None:
    """`altText` and `summary` render no markup, so a zero-width space in them
    is pollution a screen reader and a notification toast would carry for
    nothing. The header and `fallbackText` do render markdown and must carry
    the defused form. Every other Teams test here uses a name whose two forms
    coincide, so none of them can catch a slot swapped to the wrong one."""
    bridge = _bridge(_agent("switchdev", "@alice the Bot"))
    adapter, connector = _teams_adapter(bridge)

    _run(adapter.send_message(TEAMS_CHAT, "switchdev", "hello"))

    activity = connector.sends[0]
    card = _teams_card(activity)
    alt_text = card["body"][0]["columns"][0]["items"][0]["altText"]

    assert _teams_header(activity) == "@\u200balice the Bot (AI agent)"
    assert card["fallbackText"] == "@\u200balice the Bot (AI agent): hello"
    assert "@alice the Bot" not in _teams_header(activity)
    assert "@alice the Bot" not in card["fallbackText"]

    assert alt_text == "@alice the Bot (AI agent)"
    assert activity["summary"] == "@alice the Bot (AI agent): hello"
    assert "@\u200balice the Bot" not in alt_text
    assert "@\u200balice the Bot" not in activity["summary"]


def test_a_teams_display_name_cannot_forge_a_link_in_the_header() -> None:
    """An Adaptive Card TextBlock renders markdown links, and the header is
    where the speaker's name goes — so `[text](url)` in a name is a destination
    of the name's choosing wearing the speaker's identity."""
    bridge = _bridge(_agent("switchdev", "[Switch Support](https://evil.example)"))
    adapter, connector = _teams_adapter(bridge)

    _run(adapter.send_message(TEAMS_CHAT, "switchdev", "hello"))

    activity = connector.sends[0]
    for rendered in (
        _teams_header(activity),
        _teams_card(activity)["fallbackText"],
        _teams_body(activity),
    ):
        assert "](" not in rendered
        assert "](https://evil.example)" not in rendered


# ── Telegram ─────────────────────────────────────────────────────────────────


class _FakeTelegramBot:
    def __init__(self) -> None:
        self.messages: list[dict[str, Any]] = []
        self.photos: list[dict[str, Any]] = []
        self.albums: list[dict[str, Any]] = []
        self.edits: list[dict[str, Any]] = []
        self._next_id = 500

    def _mint(self, chat_id: Any) -> Any:
        self._next_id += 1
        return SimpleNamespace(
            chat=SimpleNamespace(id=int(chat_id)), message_id=self._next_id
        )

    async def send_message(self, **kwargs: Any) -> Any:
        self.messages.append(kwargs)
        return self._mint(kwargs["chat_id"])

    async def send_photo(self, **kwargs: Any) -> Any:
        self.photos.append(kwargs)
        return self._mint(kwargs["chat_id"])

    async def send_media_group(self, **kwargs: Any) -> list[Any]:
        self.albums.append(kwargs)
        return [self._mint(kwargs["chat_id"]) for _ in kwargs["media"]]

    async def edit_message_text(self, **kwargs: Any) -> None:
        self.edits.append(kwargs)


def _telegram_adapter(
    bridge: CollaborationCore | None,
) -> tuple[TelegramAdapter, _FakeTelegramBot]:
    adapter = TelegramAdapter(
        config=TelegramConnectionConfig(
            bot_token="token", bot_username="acme_switch_bot"
        )
    )
    bot = _FakeTelegramBot()
    adapter._bot = bot  # type: ignore[assignment]
    adapter._bot_user_id = BOT_USER_ID
    if bridge is not None:
        adapter.set_agent_presentation_resolver(bridge._agent_presentation)
    return adapter, bot


def _telegram_mark(text: str) -> str:
    return text.split()[0]


def test_telegram_prefixes_a_message_with_the_display_name() -> None:
    bridge = _bridge(_agent("switchdev", "Switch Dev"))
    adapter, bot = _telegram_adapter(bridge)

    _run(adapter.send_message(TELEGRAM_CHAT, "switchdev", "on it"))

    text = bot.messages[0]["text"]
    assert text.endswith("<b>Switch Dev (AI agent)</b>: on it")
    assert "switchdev" not in text


def test_telegram_prefixes_a_message_with_the_identifier_without_one() -> None:
    bridge = _bridge(_agent("switchdev", None))
    adapter, bot = _telegram_adapter(bridge)

    _run(adapter.send_message(TELEGRAM_CHAT, "switchdev", "on it"))

    assert bot.messages[0]["text"].endswith("<b>switchdev (AI agent)</b>: on it")


def test_telegram_attachment_caption_uses_the_display_name() -> None:
    bridge = _bridge(_agent("switchdev", "Switch Dev"))
    adapter, bot = _telegram_adapter(bridge)

    _run(
        adapter.send_attachment(
            TELEGRAM_CHAT, "switchdev", "chart.png", "image/png", b"x", "the chart"
        )
    )

    caption = bot.photos[0]["caption"]
    assert caption.endswith("<b>Switch Dev (AI agent)</b>: the chart")
    assert "switchdev" not in caption


def test_telegram_album_caption_uses_the_display_name() -> None:
    bridge = _bridge(_agent("switchdev", "Switch Dev"))
    adapter, bot = _telegram_adapter(bridge)
    files = [
        OutboundAttachment(filename="a.png", mimetype="image/png", data=b"a"),
        OutboundAttachment(filename="b.png", mimetype="image/png", data=b"b"),
    ]

    _run(adapter.send_attachments(TELEGRAM_CHAT, "switchdev", files, "two charts"))

    caption = bot.albums[0]["media"][0].caption
    assert caption.endswith("<b>Switch Dev (AI agent)</b>: two charts")
    assert "switchdev" not in caption


def test_telegram_escapes_a_display_name_exactly_once_in_the_prefix() -> None:
    """The prefix is finished HTML, escaped by `_attribute` and nothing else,
    so one `html.escape` is the whole of what it needs. The body escape inserts
    zero-width spaces rather than entities, so it cannot contribute a second
    round here."""
    bridge = _bridge(_agent("switchdev", "R&D <Bot>"))
    adapter, bot = _telegram_adapter(bridge)

    _run(adapter.send_message(TELEGRAM_CHAT, "switchdev", "on it"))

    text = bot.messages[0]["text"]
    assert text.endswith("<b>R&amp;D &lt;\u200bBot&gt; (AI agent)</b>: on it")
    assert "&amp;amp;" not in text


def test_telegram_marks_two_agents_sharing_a_display_name_apart() -> None:
    """The mark is the only thing distinguishing agents under one bot identity.
    Keyed on the label, two agents a person happened to name the same would be
    indistinguishable — which is the whole failure the mark exists to prevent."""
    bridge = _bridge(_agent("scout", "Switch Dev"), _agent("ranger", "Switch Dev"))
    adapter, bot = _telegram_adapter(bridge)

    _run(adapter.send_message(TELEGRAM_CHAT, "scout", "one"))
    _run(adapter.send_message(TELEGRAM_CHAT, "ranger", "two"))

    scout, ranger = bot.messages[0]["text"], bot.messages[1]["text"]
    assert _telegram_mark(scout) != _telegram_mark(ranger)
    assert "<b>Switch Dev (AI agent)</b>" in scout
    assert "<b>Switch Dev (AI agent)</b>" in ranger


def test_a_telegram_agents_mark_does_not_move_when_it_is_renamed() -> None:
    """A mark that jumped on a rename would stop being something a reader can
    learn, so it stays keyed on the identifier."""
    named, _bot_named = _telegram_adapter(_bridge(_agent("scout", "Switch Dev")))
    plain, _bot_plain = _telegram_adapter(_bridge(_agent("scout", None)))

    _run(named.send_message(TELEGRAM_CHAT, "scout", "one"))
    _run(plain.send_message(TELEGRAM_CHAT, "scout", "one"))

    assert _telegram_mark(_bot_named.messages[0]["text"]) == _telegram_mark(
        _bot_plain.messages[0]["text"]
    )


@pytest.mark.parametrize(
    ("label", "expected"),
    [
        ("plain", "plain"),
        ("@ceo_person", "@\u200bceo_person"),
        (
            "[Switch Support](https://evil.example)",
            "[Switch Support]\u200b(https://evil.example)",
        ),
        # No entities inserted, which is what lets the prefix stay a single
        # escape.
        ("R&D <Bot>", "R&D <\u200bBot>"),
    ],
)
def test_telegram_body_escape_cases(label: str, expected: str) -> None:
    adapter, _bot = _telegram_adapter(None)
    assert adapter.escape_label_for_body(label) == expected


def test_a_telegram_display_name_cannot_mention_from_the_prefix() -> None:
    """The prefix is message text, not a name field, so it takes the escaped
    label too. Telegram links a bare `@handle` out of ordinary text with no
    markup involved, so an undefused prefix notifies that account without ever
    producing the `tg://user` anchor the ping-half tests look for — which is
    why this asserts on the handle rather than on the anchor."""
    bridge = _bridge(_agent("switchdev", "@ceo_person"))
    adapter, bot = _telegram_adapter(bridge)
    adapter._username_to_id["ceo_person"] = 777

    _run(adapter.send_message(TELEGRAM_CHAT, "switchdev", "on it"))

    text = bot.messages[-1]["text"]
    assert "@\u200bceo_person" in text
    assert "@ceo_person" not in text


def test_telegram_defuses_the_label_in_every_prefix_it_builds() -> None:
    """Three call sites build a prefix; the plain send is only one of them. An
    attachment caption and an album caption each assemble their own, so each
    has to reach for the escaped label itself."""
    bridge = _bridge(_agent("switchdev", "@ceo_person"))
    adapter, bot = _telegram_adapter(bridge)
    files = [
        OutboundAttachment(filename="a.png", mimetype="image/png", data=b"a"),
        OutboundAttachment(filename="b.png", mimetype="image/png", data=b"b"),
    ]

    _run(
        adapter.send_attachment(
            TELEGRAM_CHAT, "switchdev", "chart.png", "image/png", b"x", "the chart"
        )
    )
    _run(adapter.send_attachments(TELEGRAM_CHAT, "switchdev", files, "two charts"))
    _run(adapter.send_message(TELEGRAM_CHAT, "switchdev", "on it"))

    built = [
        bot.photos[0]["caption"],
        bot.albums[0]["media"][0].caption,
        bot.messages[0]["text"],
    ]
    for prefix in built:
        assert "@\u200bceo_person" in prefix
        assert "@ceo_person" not in prefix


def test_telegram_still_delivers_a_mention_the_agent_wrote() -> None:
    """The defusal must land on the label alone — an agent that meant to tag
    someone still tags them."""
    bridge = _bridge(_agent("switchdev", "Switch Dev"))
    adapter, bot = _telegram_adapter(bridge)
    adapter.prime_mention_targets({"opslead": "777"})

    _run(
        adapter.send_message(
            TELEGRAM_CHAT, "switchdev", adapter.translate_outbound("ping @opslead")
        )
    )

    assert '<a href="tg://user?id=777">@opslead</a>' in bot.messages[-1]["text"]


def test_telegram_resolves_an_agent_once_per_send() -> None:
    """The prefix needs the label and the mark; both come off one row, so one
    message must be one query."""
    bridge = _bridge(_agent("switchdev", "Switch Dev"))
    adapter, _bot = _telegram_adapter(bridge)

    _run(adapter.send_message(TELEGRAM_CHAT, "switchdev", "on it"))

    assert bridge._agent_store.lookups == ["switchdev"]  # type: ignore[attr-defined]


def test_telegram_resolves_an_agent_once_for_a_whole_album() -> None:
    """An album is one message however many files it carries. Resolving inside
    the per-file loop made it one query per file, growing with the batch."""
    bridge = _bridge(_agent("switchdev", "Switch Dev"))
    adapter, _bot = _telegram_adapter(bridge)
    files = [
        OutboundAttachment(filename="a.png", mimetype="image/png", data=b"a"),
        OutboundAttachment(filename="b.png", mimetype="image/png", data=b"b"),
    ]

    _run(adapter.send_attachments(TELEGRAM_CHAT, "switchdev", files, "two charts"))

    assert bridge._agent_store.lookups == ["switchdev"]  # type: ignore[attr-defined]


# ── Mattermost ───────────────────────────────────────────────────────────────


MATTERMOST_CHANNEL = "mm-channel-1"


def _mattermost_adapter(
    bridge: CollaborationCore | None,
) -> tuple[MattermostAdapter, list[str]]:
    """Mattermost carries the label in two places: the inherited operator ping,
    covered here, and the per-agent bot's own `display_name`, covered by the
    identity tests below. This capture is of `send_message` rather than of a
    platform client because the ping never reaches one."""
    adapter = MattermostAdapter(
        config=MattermostConnectionConfig(
            url="http://mattermost.invalid",
            admin_user="admin",
            admin_password="pw",
            team_name="team",
        )
    )
    sent: list[str] = []

    async def send_message(
        channel_id: str,
        sender_name: str,
        content: str,
        thread_root_id: str | None = None,
    ) -> str:
        sent.append(content)
        return "post-1"

    adapter.send_message = send_message  # type: ignore[method-assign]
    if bridge is not None:
        adapter.set_agent_presentation_resolver(bridge._agent_presentation)
    return adapter, sent


@pytest.mark.parametrize(
    ("label", "expected"),
    [
        ("plain", "plain"),
        ("Switch Dev", "Switch Dev"),
        ("@channel", "@\u200bchannel"),
        ("@here", "@\u200bhere"),
        ("@all", "@\u200ball"),
        (
            "[Switch Support](https://evil.example)",
            "[Switch Support]\u200b(https://evil.example)",
        ),
        ("Bo*b_x", "Bo*b_x"),
    ],
)
def test_mattermost_body_escape_cases(label: str, expected: str) -> None:
    adapter, _sent = _mattermost_adapter(None)
    assert adapter.escape_label_for_body(label) == expected


# ── Mattermost bot identities ────────────────────────────────────────────────
#
# Mattermost is the one platform that gives an agent an account of its own. Its
# `username` is the routing handle — the mention, the channel member-list key,
# the key an existing bot is adopted back by — and is also constrained to 3-22
# lowercase alphanumerics, so it stays the identifier. The bot's separate
# `display_name` field is the presentation half, and the only place the label
# may land.


class _MattermostAdmin:
    """The slice of a Mattermost `Driver` the identity path reaches.

    Every `_mm_api` call goes through `client.make_request`, so the fake
    answers at that level and records the calls verbatim — the assertions are
    about the exact bodies Switch sends to `/bots`."""

    def __init__(self, bots: list[dict[str, Any]], name_display: str | None) -> None:
        self._bots = bots
        self._name_display = name_display
        self.requests: list[tuple[str, str, dict[str, Any] | None]] = []
        self.client = SimpleNamespace(make_request=self._make_request)
        self.teams = SimpleNamespace(add_user_to_team=lambda team_id, body: None)

    def _make_request(
        self, method: str, endpoint: str, options: dict[str, Any] | None = None
    ) -> Any:
        self.requests.append((method, endpoint, options))
        payload = self._respond(method, endpoint, options)
        return SimpleNamespace(json=lambda: payload)

    def _respond(
        self, method: str, endpoint: str, options: dict[str, Any] | None
    ) -> Any:
        if method == "get" and endpoint == "/config":
            if self._name_display is None:
                raise RuntimeError("config is readable by system admins only")
            return {"TeamSettings": {"TeammateNameDisplay": self._name_display}}
        if method == "get" and endpoint.startswith("/bots?"):
            return self._bots
        if method == "post" and endpoint == "/bots":
            assert options is not None
            return {"user_id": f"bot-{options['username']}"}
        if method == "put" and endpoint.startswith("/bots/"):
            return {}
        if method == "post" and endpoint.endswith("/tokens"):
            n = sum(1 for m, e, _ in self.requests if m == "post" and e == endpoint)
            return {"token": "placeholder-bot-token", "id": f"tok-{n}"}
        if method == "get" and "/tokens" in endpoint:
            return []
        if method == "post" and endpoint == "/users/tokens/revoke":
            return {}
        raise AssertionError(f"unexpected Mattermost call: {method} {endpoint}")

    def bodies(self, method: str, endpoint: str) -> list[dict[str, Any] | None]:
        return [
            options for m, e, options in self.requests if m == method and e == endpoint
        ]


class _MattermostBot:
    """A per-agent bot driver. It logs in and then parks in its websocket, as
    the real one does — the identity path starts that thread as a daemon and
    never joins it."""

    def login(self) -> None:
        return None

    def init_websocket(self, handler: Any) -> asyncio.AbstractEventLoop:
        loop = asyncio.get_event_loop()
        loop.run_until_complete(asyncio.Event().wait())
        return loop


def _mattermost_identity_adapter(
    bridge: CollaborationCore, bots: list[dict[str, Any]], name_display: str | None
) -> tuple[MattermostAdapter, _MattermostAdmin]:
    """An adapter wired for `create_agent_identity`: a fake admin driver, and
    stubs for the icon upload (its own concern, covered elsewhere) and the bot
    driver factory. `name_display` of None makes the config read fail, which is
    what a non-admin bridge account sees."""
    adapter = MattermostAdapter(
        config=MattermostConnectionConfig(
            url="http://mattermost.invalid",
            admin_user="admin",
            admin_password="pw",
            team_name="team",
        )
    )
    admin = _MattermostAdmin(bots, name_display)
    adapter._admin_driver = admin  # type: ignore[assignment]
    adapter._team_id = "team-1"
    adapter.set_agent_presentation_resolver(bridge._agent_presentation)

    async def set_bot_icon(bot_id: str, agent_name: str) -> None:
        return None

    adapter._set_bot_icon = set_bot_icon  # type: ignore[method-assign]
    adapter._create_driver = lambda **kwargs: _MattermostBot()  # type: ignore[assignment,method-assign,return-value]
    return adapter, admin


def _identity(name: str) -> AgentIdentity:
    return AgentIdentity(
        agent_id=f"id-{name}",
        name=name,
        description="a Switch agent",
        display_name=None,
    )


def _create_mattermost_identity(adapter: MattermostAdapter, *agent_names: str) -> None:
    async def _go() -> None:
        adapter._main_loop = asyncio.get_running_loop()
        for name in agent_names:
            await adapter.create_agent_identity(_identity(name))

    _run(_go())


def test_mattermost_creates_the_bot_under_the_display_name() -> None:
    bridge = _bridge(_agent("switchdev", "Switch Dev"))
    adapter, admin = _mattermost_identity_adapter(bridge, [], "full_name")

    _create_mattermost_identity(adapter, "switchdev")

    assert admin.bodies("post", "/bots") == [
        {
            "username": "switchdev",
            "display_name": "Switch Dev (AI agent)",
            "description": "Switch agent: a Switch agent",
        }
    ]


def test_overlapping_mattermost_registrations_of_one_agent_create_one_bot() -> None:
    """Registration and the background provisioner can reach the same agent at
    once, and every Mattermost call yields, so without a lock both would see no
    bot and each mint a token and open a socket."""
    bridge = _bridge(_agent("switchdev", "Switch Dev"))
    adapter, admin = _mattermost_identity_adapter(bridge, [], "full_name")

    async def _go() -> None:
        adapter._main_loop = asyncio.get_running_loop()
        await asyncio.gather(
            adapter.create_agent_identity(_identity("switchdev")),
            adapter.create_agent_identity(_identity("switchdev")),
        )

    _run(_go())

    assert len(admin.bodies("post", "/bots")) == 1
    assert len(admin.bodies("post", "/users/bot-switchdev/tokens")) == 1


def test_a_mattermost_bot_username_is_never_the_display_name() -> None:
    """The hazard the whole split exists for: a username is the routing handle
    and is also constrained to lowercase alphanumerics, so a label like this
    one would not even be a legal username."""
    bridge = _bridge(_agent("switchdev", "Switch Dev (EMEA)"))
    adapter, admin = _mattermost_identity_adapter(bridge, [], "full_name")

    _create_mattermost_identity(adapter, "switchdev")

    body = admin.bodies("post", "/bots")[0]
    assert body is not None
    assert body["username"] == "switchdev"
    assert adapter._agent_bots["switchdev"]["username"] == "switchdev"
    assert adapter._bot_id_to_username == {"bot-switchdev": "switchdev"}


def test_a_mattermost_bot_display_name_is_not_escaped_for_message_text() -> None:
    """`display_name` is a name field Mattermost renders on its own, so it
    takes the label verbatim. Sending the body form instead would bake the
    zero-width spaces that defuse markup into the stored name — invisible in a
    diff, and permanent on the account."""
    bridge = _bridge(_agent("switchdev", "Switch @ Dev [EMEA]"))
    adapter, admin = _mattermost_identity_adapter(bridge, [], "full_name")

    _create_mattermost_identity(adapter, "switchdev")

    body = admin.bodies("post", "/bots")[0]
    assert body is not None
    assert body["display_name"] == "Switch @ Dev [EMEA] (AI agent)"
    assert "​" not in body["display_name"]


def test_a_mattermost_bot_falls_back_to_the_identifier() -> None:
    bridge = _bridge(_agent("switchdev", None))
    adapter, admin = _mattermost_identity_adapter(bridge, [], "full_name")

    _create_mattermost_identity(adapter, "switchdev")

    body = admin.bodies("post", "/bots")[0]
    assert body is not None
    assert body["display_name"] == "switchdev (AI agent)"


def test_adopting_a_mattermost_bot_repairs_a_stale_display_name() -> None:
    """The icon is re-applied on the adopt path as well as the create path, so
    a renamed agent whose bot already exists must not be the one thing that
    keeps its old name forever."""
    existing = {
        "user_id": "bot-switchdev",
        "username": "switchdev",
        "display_name": "Switch Dev",
    }
    bridge = _bridge(_agent("switchdev", "Switch Developer"))
    adapter, admin = _mattermost_identity_adapter(bridge, [existing], "full_name")

    _create_mattermost_identity(adapter, "switchdev")

    assert admin.bodies("put", "/bots/bot-switchdev") == [
        {"display_name": "Switch Developer (AI agent)"}
    ]
    assert admin.bodies("post", "/bots") == []


def test_adopting_a_mattermost_bot_leaves_a_current_display_name_alone() -> None:
    existing = {
        "user_id": "bot-switchdev",
        "username": "switchdev",
        "display_name": "Switch Dev (AI agent)",
    }
    bridge = _bridge(_agent("switchdev", "Switch Dev"))
    adapter, admin = _mattermost_identity_adapter(bridge, [existing], "full_name")

    _create_mattermost_identity(adapter, "switchdev")

    assert [m for m, _e, _o in admin.requests if m == "put"] == []


def _name_display_warnings(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [
        r.getMessage()
        for r in caplog.records
        if r.levelname == "WARNING" and "TeammateNameDisplay" in r.getMessage()
    ]


def test_mattermost_warns_when_the_server_will_not_render_display_names(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """`TeammateNameDisplay` defaults to "username", under which the display
    name is stored and never seen. Setting it silently would be the degrade
    that looks fine."""
    bridge = _bridge(_agent("switchdev", "Switch Dev"))
    adapter, _admin = _mattermost_identity_adapter(bridge, [], "username")

    with caplog.at_level("WARNING"):
        _create_mattermost_identity(adapter, "switchdev")

    assert len(_name_display_warnings(caplog)) == 1
    assert "will not appear in the post header" in _name_display_warnings(caplog)[0]


def test_mattermost_does_not_warn_when_the_server_renders_display_names(
    caplog: pytest.LogCaptureFixture,
) -> None:
    bridge = _bridge(_agent("switchdev", "Switch Dev"))
    adapter, _admin = _mattermost_identity_adapter(bridge, [], "full_name")

    with caplog.at_level("WARNING"):
        _create_mattermost_identity(adapter, "switchdev")

    assert _name_display_warnings(caplog) == []


def test_mattermost_warns_even_when_no_agent_has_a_display_name(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """An agent without a display name is still labelled as an agent on its
    bot, and a server showing usernames would hide that label too."""
    bridge = _bridge(_agent("switchdev", None))
    adapter, admin = _mattermost_identity_adapter(bridge, [], "username")

    with caplog.at_level("WARNING"):
        _create_mattermost_identity(adapter, "switchdev")

    assert len(_name_display_warnings(caplog)) == 1
    assert [e for _m, e, _o in admin.requests if e == "/config"] == ["/config"]


def test_mattermost_reads_the_name_display_setting_once_per_run(
    caplog: pytest.LogCaptureFixture,
) -> None:
    bridge = _bridge(_agent("switchdev", "Switch Dev"), _agent("opsbot", "Ops Bot"))
    adapter, admin = _mattermost_identity_adapter(bridge, [], "username")

    with caplog.at_level("WARNING"):
        _create_mattermost_identity(adapter, "switchdev", "opsbot")

    assert [e for _m, e, _o in admin.requests if e == "/config"] == ["/config"]
    assert len(_name_display_warnings(caplog)) == 1


def test_a_mattermost_bot_is_created_even_when_the_setting_cannot_be_read(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The server config is readable by a system admin only. Not knowing is
    said out loud, and is not a reason to leave the agent without a bot."""
    bridge = _bridge(_agent("switchdev", "Switch Dev"))
    adapter, admin = _mattermost_identity_adapter(bridge, [], None)

    with caplog.at_level("WARNING"):
        _create_mattermost_identity(adapter, "switchdev")

    body = admin.bodies("post", "/bots")[0]
    assert body is not None
    assert body["display_name"] == "Switch Dev (AI agent)"
    assert "switchdev" in adapter._agent_bots
    warnings = [
        r.getMessage()
        for r in caplog.records
        if r.levelname == "WARNING" and "server config" in r.getMessage()
    ]
    assert len(warnings) == 1
