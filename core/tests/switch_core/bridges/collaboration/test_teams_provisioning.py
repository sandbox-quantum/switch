from __future__ import annotations

import asyncio
from typing import Any

from switch_core.bridges.collaboration.teams.adapter import (
    TeamsAdapter,
    TeamsConnectionConfig,
)


def _config() -> TeamsConnectionConfig:
    return TeamsConnectionConfig(
        app_id="app-123",
        app_password="secret",
        tenant_id="tenant-9",
        team_id="team-7",
        public_base_url="https://switch.example",
        client_state="s3cr3t",
    )


def _adapter() -> TeamsAdapter:
    return TeamsAdapter(config=_config())


def _run(coro: Any) -> Any:
    loop = asyncio.new_event_loop()
    try:
        return loop.run_until_complete(coro)
    finally:
        loop.close()


class _FakeGraph:
    def __init__(self, *, membership_type: str = "standard") -> None:
        self.created_channels: list[dict[str, Any]] = []
        self.channel_members: list[dict[str, Any]] = []
        self.team_members: list[dict[str, Any]] = []
        self._membership_type = membership_type

    async def create_channel(
        self,
        *,
        team_id: str,
        display_name: str,
        description: str,
        membership_type: str,
        owner_aad_id: str | None = None,
    ) -> dict[str, Any]:
        self.created_channels.append(
            {
                "team_id": team_id,
                "display_name": display_name,
                "description": description,
                "membership_type": membership_type,
                "owner_aad_id": owner_aad_id,
            }
        )
        return {"id": "19:new@thread.tacv2", "membershipType": membership_type}

    async def get_channel(self, *, team_id: str, channel_id: str) -> dict[str, Any]:
        return {"membershipType": self._membership_type}

    async def add_channel_member(
        self, *, team_id: str, channel_id: str, user_aad_id: str
    ) -> None:
        self.channel_members.append({"channel_id": channel_id, "user": user_aad_id})

    async def add_team_member(self, *, team_id: str, user_aad_id: str) -> None:
        self.team_members.append({"team_id": team_id, "user": user_aad_id})

    async def create_subscription(self, **kwargs: Any) -> dict[str, Any]:
        return {"id": "SUB-X"}


# ── create_channel ───────────────────────────────────────────────────────────


def test_create_standard_channel() -> None:
    adapter = _adapter()
    fake = _FakeGraph()
    adapter._graph = fake  # type: ignore[assignment]

    created = _run(adapter.create_channel("My Room", "the topic"))

    assert (created.id, created.name) == ("19:new@thread.tacv2", "My Room")
    assert len(fake.created_channels) == 1
    created = fake.created_channels[0]
    assert created["team_id"] == "team-7"
    assert created["membership_type"] == "standard"
    # Type + team are recorded so outbound + subscription know how to reach it.
    assert adapter._channel_type["19:new@thread.tacv2"] == "channel_public"
    assert adapter._team_of_channel["19:new@thread.tacv2"] == "team-7"


OWNER = "0f1e2d3c-4b5a-6978-8796-a5b4c3d2e1f0"


def test_create_private_channel_names_its_owner() -> None:
    adapter = _adapter()
    fake = _FakeGraph()
    adapter._graph = fake  # type: ignore[assignment]

    _run(
        adapter.create_channel(
            "Secret", "x", channel_type="channel_private", owner_external_id=OWNER
        )
    )

    assert fake.created_channels[0]["membership_type"] == "private"
    assert fake.created_channels[0]["owner_aad_id"] == OWNER


def test_a_standard_channel_names_no_owner() -> None:
    adapter = _adapter()
    fake = _FakeGraph()
    adapter._graph = fake  # type: ignore[assignment]

    _run(adapter.create_channel("Open", "x", owner_external_id=OWNER))

    assert fake.created_channels[0]["owner_aad_id"] is None


def test_a_private_channel_without_an_owner_is_refused_before_graph() -> None:
    adapter = _adapter()
    fake = _FakeGraph()
    adapter._graph = fake  # type: ignore[assignment]

    for owner in (None, "29:1a2b3c-channel-account"):
        try:
            _run(
                adapter.create_channel(
                    "Secret",
                    "x",
                    channel_type="channel_private",
                    owner_external_id=owner,
                )
            )
            raised = False
        except ValueError:
            raised = True
        assert raised, owner
    assert fake.created_channels == []


def test_only_a_directory_account_can_own_a_channel() -> None:
    adapter = _adapter()
    assert adapter.can_own_channel(OWNER)
    assert not adapter.can_own_channel("29:1a2b3c-channel-account")
    assert TeamsAdapter.private_channel_needs_owner


def test_create_channel_rejects_group_and_direct() -> None:
    adapter = _adapter()
    adapter._graph = _FakeGraph()  # type: ignore[assignment]

    for bad in ("group", "direct"):
        try:
            _run(adapter.create_channel("x", "y", channel_type=bad))  # type: ignore[arg-type]
            raised = False
        except ValueError:
            raised = True
        assert raised, bad


def test_channel_name_is_sanitized() -> None:
    assert TeamsAdapter.channel_name_for("bug/fix #42: urgent!") == (
        "bug-fix -42- urgent!"
    )
    assert TeamsAdapter.channel_name_for("  ...  ") == "switch"
    assert len(TeamsAdapter.channel_name_for("x" * 80)) == 50


# ── get_channel_type ─────────────────────────────────────────────────────────


def test_get_channel_type_uses_cache() -> None:
    adapter = _adapter()
    adapter._channel_type["19:c@thread.tacv2"] = "channel_private"
    # No Graph client needed — the learned type wins.
    assert _run(adapter.get_channel_type("19:c@thread.tacv2")) == "channel_private"


def test_get_channel_type_falls_back_to_graph() -> None:
    adapter = _adapter()
    adapter._graph = _FakeGraph(membership_type="private")  # type: ignore[assignment]

    resolved = _run(adapter.get_channel_type("19:unknown@thread.tacv2"))

    assert resolved == "channel_private"
    # And it is cached for next time.
    assert adapter._channel_type["19:unknown@thread.tacv2"] == "channel_private"


# ── deeplink ─────────────────────────────────────────────────────────────────


def test_channel_deeplink_is_built_from_ids() -> None:
    adapter = _adapter()
    adapter._team_of_channel["19:c@thread.tacv2"] = "team-7"

    link = _run(adapter.channel_deeplink("19:c@thread.tacv2"))

    assert link is not None
    assert "teams.microsoft.com/l/channel/" in link
    # The channel id is URL-encoded, and team + tenant are query params.
    assert "19%3Ac%40thread.tacv2" in link
    assert "groupId=team-7" in link
    assert "tenantId=tenant-9" in link


def test_a_group_chats_deeplink_opens_the_chat() -> None:
    link = _run(_adapter().channel_deeplink("19:grp@thread.v2"))

    assert link == (
        "https://teams.microsoft.com/l/chat/19%3Agrp%40thread.v2/conversations"
        "?tenantId=tenant-9"
    )


def test_a_chat_between_people_opens_as_a_chat_too() -> None:
    link = _run(_adapter().channel_deeplink("19:a_b@unq.gbl.spaces"))

    assert link is not None
    assert link.startswith(
        "https://teams.microsoft.com/l/chat/19%3Aa_b%40unq.gbl.spaces/"
    )


def test_the_bots_own_one_to_one_chat_links_to_the_chat_with_the_app() -> None:
    # Teams' chat links take a `19:` chat id; the bot's 1:1 chat is an `a:` id,
    # so its link is the one that opens the chat with the bot.
    link = _run(_adapter().channel_deeplink("a:1personal"))

    assert link is not None
    assert link.startswith("https://teams.microsoft.com/l/chat/0/0?users=28:")


# ── add_users_to_channel ─────────────────────────────────────────────────────


def test_add_users_private_channel_adds_channel_members() -> None:
    adapter = _adapter()
    fake = _FakeGraph()
    adapter._graph = fake  # type: ignore[assignment]
    adapter._channel_type["19:c@thread.tacv2"] = "channel_private"

    _run(adapter.add_users_to_channel("19:c@thread.tacv2", ["alice"], ["aad-a"]))

    assert fake.channel_members == [
        {"channel_id": "19:c@thread.tacv2", "user": "aad-a"}
    ]
    assert fake.team_members == []


def test_add_users_standard_channel_adds_team_members() -> None:
    adapter = _adapter()
    fake = _FakeGraph()
    adapter._graph = fake  # type: ignore[assignment]
    adapter._channel_type["19:c@thread.tacv2"] = "channel_public"

    _run(adapter.add_users_to_channel("19:c@thread.tacv2", ["bob"], ["aad-b"]))

    assert fake.team_members == [{"team_id": "team-7", "user": "aad-b"}]
    assert fake.channel_members == []


class _FailingGraph(_FakeGraph):
    async def add_team_member(self, *, team_id: str, user_aad_id: str) -> None:
        if user_aad_id == "aad-bad":
            raise RuntimeError("Graph rejected the member add")
        await super().add_team_member(team_id=team_id, user_aad_id=user_aad_id)


def test_add_users_reports_partial_failure_without_raising() -> None:
    # This used to raise, and raising is what made adding a room answer 500:
    # the call runs inside room creation, so one guest account or one missing
    # Teams permission destroyed the whole request and left a half-provisioned
    # room behind. Every other adapter carries on. Still not silent — who was
    # left out comes back, and room creation reports them.
    adapter = _adapter()
    fake = _FailingGraph()
    adapter._graph = fake  # type: ignore[assignment]
    adapter._channel_type["19:c@thread.tacv2"] = "channel_public"

    failed = _run(
        adapter.add_users_to_channel(
            "19:c@thread.tacv2",
            ["good", "bad"],
            ["aad-good", "aad-bad"],
        )
    )

    assert failed == ["aad-bad"]
    # The user that could be added was added rather than abandoned partway.
    assert fake.team_members == [{"team_id": "team-7", "user": "aad-good"}]


def test_add_users_reports_nothing_when_all_succeed() -> None:
    adapter = _adapter()
    fake = _FakeGraph()
    adapter._graph = fake  # type: ignore[assignment]
    adapter._channel_type["19:c@thread.tacv2"] = "channel_public"

    failed = _run(
        adapter.add_users_to_channel("19:c@thread.tacv2", ["good"], ["aad-good"])
    )

    assert failed == []
