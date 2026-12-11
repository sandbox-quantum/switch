from __future__ import annotations

import functools
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from types import SimpleNamespace

from switch_core.budgets import BudgetGuard
from switch_core.clients.admin_messages import (
    AUTO_REPLY_FLAG,
    RELAY_FAILED_ABOUT_KEY,
    ROOM_ONLY_FLAG,
    AdminMessageType,
    admin_extra_content,
)
from switch_core.clients.admin_messages import PLATFORM_MARKER as _PLATFORM_MARKER
from switch_core.db.stores.budget_store import BudgetStanding
from switch_core.delivery.addressing import (
    ADDRESSING_DENIED_MESSAGE as _ADDRESSING_DENIED_MESSAGE,
)
from switch_core.delivery.addressing import (
    ADDRESSING_OWNER_ONLY_MESSAGE as _ADDRESSING_OWNER_ONLY_MESSAGE,
)
from switch_core.delivery.addressing import (
    ADDRESSING_UNCLAIMED_MESSAGE as _ADDRESSING_UNCLAIMED_MESSAGE,
)
from switch_core.delivery.addressing import (
    AddressingDecision as _AddressingDecision,
)
from switch_core.delivery.addressing import (
    AddressingResolver,
)
from switch_core.delivery.addressing import (
    SenderPrincipal as _SenderPrincipal,
)
from switch_core.delivery.recipient import AgentRecipient
from switch_core.transport import InboundMessage, RoomRef


@asynccontextmanager
async def _session_factory():  # type: ignore[no-untyped-def]
    yield object()


def _meta(room_id: str = "room-1") -> SimpleNamespace:
    return SimpleNamespace(room_id=room_id, bridge_id=None)


def _event(sender: str = "@u:switch.local", auto_reply: bool = False) -> InboundMessage:
    content: dict = {"sender_name": "human"}
    if auto_reply:
        content[AUTO_REPLY_FLAG] = True
    return InboundMessage(
        room_id="!matrix:switch.local",
        event_id="$evt",
        sender=sender,
        timestamp=1700000000000,
        content=content,
        body="@fixer help",
        sender_name="human",
    )


class TestResolveSenderPrincipal:
    """mxid → Client → Agent (agent sender) or ExternalUser (human sender),
    plus every Switch user who has claimed the human's platform identity."""

    def _client(self, *, client, agent, external_user, claimants=()) -> SimpleNamespace:  # type: ignore[no-untyped-def]
        async def _get_by_mxid(_session, _mxid):  # type: ignore[no-untyped-def]
            return client

        async def _agent_by_client(_session, _cid):  # type: ignore[no-untyped-def]
            return agent

        async def _ext_by_client(_session, _cid):  # type: ignore[no-untyped-def]
            return external_user

        async def _claimant_ids(_session, _external_user_id):  # type: ignore[no-untyped-def]
            return list(claimants)

        return SimpleNamespace(
            _client_store=SimpleNamespace(get_by_transport_user_id=_get_by_mxid),
            _agent_store=SimpleNamespace(get_by_client_id=_agent_by_client),
            _external_user_store=SimpleNamespace(
                get_by_client_id=_ext_by_client, claimant_ids=_claimant_ids
            ),
        )

    async def test_agent_sender(self) -> None:
        # An agent carries no Switch user: it is never its owner, even its
        # owner's own agent.
        client = self._client(
            client=SimpleNamespace(id="c1"),
            agent=SimpleNamespace(id="agent-7", owner_id="user-1"),
            external_user=None,
        )

        async def _owner(_model, _id):  # type: ignore[no-untyped-def]
            return SimpleNamespace(metadata_={})

        result = await AddressingResolver.resolve_sender(
            client, SimpleNamespace(get=_owner), "@a:switch.local"
        )
        assert result == ("agent", "agent-7", [], "user-1", None)

    async def test_human_sender_claimed(self) -> None:
        client = self._client(
            client=SimpleNamespace(id="c1"),
            agent=None,
            external_user=SimpleNamespace(id="ext-3"),
            claimants=["user-1"],
        )
        result = await AddressingResolver.resolve_sender(
            client, object(), "@u:switch.local"
        )
        assert result == ("user", "ext-3", ["user-1"], None, None)

    async def test_human_sender_claimed_by_several(self) -> None:
        # Claiming is not exclusive, so the principal carries every claimant
        # rather than picking one.
        client = self._client(
            client=SimpleNamespace(id="c1"),
            agent=None,
            external_user=SimpleNamespace(id="ext-3"),
            claimants=["user-1", "user-2"],
        )
        result = await AddressingResolver.resolve_sender(
            client, object(), "@u:switch.local"
        )
        assert result == ("user", "ext-3", ["user-1", "user-2"], None, None)

    async def test_human_sender_unclaimed(self) -> None:
        # Nobody has linked this platform identity to a Switch user.
        client = self._client(
            client=SimpleNamespace(id="c1"),
            agent=None,
            external_user=SimpleNamespace(id="ext-3"),
        )
        result = await AddressingResolver.resolve_sender(
            client, object(), "@u:switch.local"
        )
        assert result == ("user", "ext-3", [], None, None)

    async def test_unknown_client_is_none(self) -> None:
        client = self._client(client=None, agent=None, external_user=None)
        result = await AddressingResolver.resolve_sender(
            client, object(), "@ghost:switch.local"
        )
        assert result is None

    async def test_client_with_no_agent_or_external_user_is_none(self) -> None:
        # A Client that is neither an agent nor a bridged human and is not the
        # admin (e.g. a bridge client) does not resolve to an addressing principal.
        client = self._client(
            client=SimpleNamespace(id="c1", type="bridge"),
            agent=None,
            external_user=None,
        )
        result = await AddressingResolver.resolve_sender(
            client, object(), "@system:switch.local"
        )
        assert result is None

    async def test_admin_client_resolves_to_platform(self) -> None:
        # The admin client resolves to sender_kind="platform".
        client = self._client(
            client=SimpleNamespace(id="c1", type="admin"),
            agent=None,
            external_user=None,
        )
        result = await AddressingResolver.resolve_sender(
            client, object(), "@switch-admin:switch.local"
        )
        assert result == ("platform", "c1", [], None, None)

    async def test_admin_client_carries_the_person_it_speaks_for(self) -> None:
        client = self._client(
            client=SimpleNamespace(id="c1", type="admin"),
            agent=None,
            external_user=None,
        )
        content = {
            _PLATFORM_MARKER: {"on_behalf_of": {"user_id": "user-9", "name": "Abel"}}
        }
        result = await AddressingResolver.resolve_sender(
            client, object(), "@switch-admin:switch.local", content
        )
        assert result == ("platform", "c1", [], None, "user-9")

    async def test_marker_on_a_human_sender_is_ignored(self) -> None:
        # Only the admin client's marker is read: a human or agent event that
        # carries a copy of it borrows no authority.
        client = self._client(
            client=SimpleNamespace(id="c1", type="external_user"),
            agent=None,
            external_user=SimpleNamespace(id="ext-3"),
        )
        content = {
            _PLATFORM_MARKER: {"on_behalf_of": {"user_id": "user-9", "name": "Abel"}}
        }
        result = await AddressingResolver.resolve_sender(
            client, object(), "@u:switch.local", content
        )
        assert result == ("user", "ext-3", [], None, None)


def _allowed_client(
    *,
    policy: dict | None,
    principal: tuple[str, str, list[str]] | None,
    sender_owner_id: str | None = None,
    group_id: str | None = None,
    owner_id: str | None = None,
    on_behalf_of: str | None = None,
    claimed_external_ids: tuple[str, ...] = (),
    claimed_on_bridges: tuple[str, ...] = (),
) -> SimpleNamespace:
    """Fake resolver for `permitted`: the agent carries `policy` and is owned
    by `owner_id`, the sender resolves to `principal` (kind, id, claimants)
    owned by `sender_owner_id`, and the room has `group_id`. Every chat account
    is on bridge `bridge-1`, and the owner has claimed the accounts in
    `claimed_external_ids`, each on its bridge in `claimed_on_bridges` (or
    `bridge-1`)."""

    agent = SimpleNamespace(
        id="a-fixer", name="fixer", addressing_policy=policy, owner_id=owner_id
    )

    async def _resolve(_session, _mxid, _content=None):  # type: ignore[no-untyped-def]
        if principal is None:
            return None
        kind, sender_id, claimants = principal
        return _SenderPrincipal(  # type: ignore[arg-type]
            kind, sender_id, claimants, sender_owner_id, on_behalf_of=on_behalf_of
        )

    async def _get_room(_session, _room_id):  # type: ignore[no-untyped-def]
        return SimpleNamespace(group_id=group_id)

    async def _claimed(_session, _user_id):  # type: ignore[no-untyped-def]
        bridges = claimed_on_bridges or ("bridge-1",) * len(claimed_external_ids)
        return [
            SimpleNamespace(id=ext_id, bridge_id=bridge_id)
            for ext_id, bridge_id in zip(claimed_external_ids, bridges, strict=True)
        ]

    async def _get_external(_session, external_user_id):  # type: ignore[no-untyped-def]
        return SimpleNamespace(id=external_user_id, bridge_id="bridge-1")

    resolver = SimpleNamespace(
        agent=agent,
        resolve_sender=_resolve,
        _room_store=SimpleNamespace(get=_get_room),
        _external_user_store=SimpleNamespace(get_by_user=_claimed, get=_get_external),
    )
    # The real reads `permitted` makes through the stores above.
    resolver.group_of = AddressingResolver.group_of.__get__(resolver)
    resolver.claimed_accounts = AddressingResolver.claimed_accounts.__get__(resolver)
    resolver.owner_linked_beside = AddressingResolver.owner_linked_beside.__get__(
        resolver
    )
    return resolver


async def _decide(  # type: ignore[no-untyped-def]
    client: SimpleNamespace, room_id: str = "room-1", content: dict | None = None
):
    # No session is opened here: the resolver reads through the one it is
    # handed, so `permitted` never takes a pool slot of its own.
    return await AddressingResolver.permitted(
        client,
        object(),
        agent=client.agent,
        room_id=room_id,
        sender="@u:switch.local",
        content=content,
    )


PLATFORM_CONTENT = {_PLATFORM_MARKER: {}}


class TestAddressingAllowed:
    async def test_open_policy_allows_without_lookup(self) -> None:
        # No policy → open; must not even need a resolvable sender.
        client = _allowed_client(policy=None, principal=None)
        assert (await _decide(client)).allowed is True

    async def test_permitted_sender(self) -> None:
        policy = {"rules": [{"users": ["ext-3"], "agents": []}]}
        client = _allowed_client(policy=policy, principal=("user", "ext-3", []))
        assert (await _decide(client)).allowed is True

    async def test_denied_sender(self) -> None:
        policy = {"rules": [{"users": ["ext-3"], "agents": []}]}
        client = _allowed_client(policy=policy, principal=("user", "someone-else", []))
        decision = await _decide(client)
        assert decision.allowed is False
        assert decision.refusal == _ADDRESSING_DENIED_MESSAGE

    async def test_unresolvable_sender_fails_closed(self) -> None:
        # A restricted agent must not be addressable by an unresolvable sender.
        policy = {"rules": [{"users": ["ext-3"], "agents": []}]}
        client = _allowed_client(policy=policy, principal=None)
        decision = await _decide(client)
        assert decision.allowed is False
        assert decision.refusal == _ADDRESSING_DENIED_MESSAGE

    async def test_group_scoped_policy(self) -> None:
        policy = {"rules": [{"room_groups": ["g1"], "agents": []}]}
        allowed = _allowed_client(
            policy=policy, principal=("user", "u1", []), group_id="g1"
        )
        denied = _allowed_client(
            policy=policy, principal=("user", "u1", []), group_id="g2"
        )
        assert (await _decide(allowed)).allowed is True
        assert (await _decide(denied)).allowed is False


class TestPlatformAddressing:
    """The platform's own messages are denied unless a rule opts the agent
    in, even by an open policy. A message it sends on a person's behalf is
    judged as that person, for that one event."""

    async def test_a_relay_failure_notice_reaches_a_restricted_agent(self) -> None:
        # Telling an agent its own message went undelivered asks nothing of it
        # on anyone's authority, so a policy that admits only one person does
        # not keep it out.
        policy = {"rules": [{"users": ["ext-3"], "agents": []}]}
        client = _allowed_client(policy=policy, principal=("platform", "c1", []))
        notice = {
            **admin_extra_content(AdminMessageType.RELAY_FAILED),
            RELAY_FAILED_ABOUT_KEY: "a-fixer",
        }
        assert (await _decide(client, content=notice)).allowed is True

    async def test_a_relay_failure_notice_about_another_agent_is_not_let_in(
        self,
    ) -> None:
        policy = {"rules": [{"users": ["ext-3"], "agents": []}]}
        client = _allowed_client(policy=policy, principal=("platform", "c1", []))
        notice = {
            **admin_extra_content(AdminMessageType.RELAY_FAILED),
            RELAY_FAILED_ABOUT_KEY: "a-someone-else",
        }
        assert (await _decide(client, content=notice)).allowed is False

    async def test_open_policy_denies_bare_platform(self) -> None:
        client = _allowed_client(policy=None, principal=("platform", "c1", []))
        decision = await _decide(client, content=PLATFORM_CONTENT)
        assert decision.allowed is False
        assert decision.refusal == _ADDRESSING_DENIED_MESSAGE

    async def test_platform_rule_admits_bare_platform(self) -> None:
        policy = {"rules": [{"users": [], "agents": [], "platform": True}]}
        client = _allowed_client(policy=policy, principal=("platform", "c1", []))
        assert (await _decide(client, content=PLATFORM_CONTENT)).allowed is True

    async def test_open_policy_admits_platform_on_behalf_of_anyone(self) -> None:
        client = _allowed_client(
            policy=None, principal=("platform", "c1", []), on_behalf_of="user-9"
        )
        assert (await _decide(client, content=PLATFORM_CONTENT)).allowed is True

    async def test_owner_rule_admits_platform_on_behalf_of_the_owner(self) -> None:
        policy = {"rules": [{"users": [], "agents": [], "owner": True}]}
        as_owner = _allowed_client(
            policy=policy,
            principal=("platform", "c1", []),
            owner_id="user-9",
            on_behalf_of="user-9",
        )
        as_stranger = _allowed_client(
            policy=policy,
            principal=("platform", "c1", []),
            owner_id="user-9",
            on_behalf_of="user-2",
        )
        assert (await _decide(as_owner, content=PLATFORM_CONTENT)).allowed is True
        assert (await _decide(as_stranger, content=PLATFORM_CONTENT)).allowed is False

    async def test_users_list_admits_platform_via_a_claimed_account(self) -> None:
        policy = {"rules": [{"users": ["ext-3"], "agents": []}]}
        claimed = _allowed_client(
            policy=policy,
            principal=("platform", "c1", []),
            on_behalf_of="user-9",
            claimed_external_ids=("ext-1", "ext-3"),
        )
        unclaimed = _allowed_client(
            policy=policy,
            principal=("platform", "c1", []),
            on_behalf_of="user-9",
        )
        assert (await _decide(claimed, content=PLATFORM_CONTENT)).allowed is True
        assert (await _decide(unclaimed, content=PLATFORM_CONTENT)).allowed is False

    async def test_on_behalf_of_never_reaches_a_platform_rule(self) -> None:
        # A platform opt-in admits the platform's own voice, not everyone it
        # might speak for: the person is judged as a user, and this rule
        # admits no users.
        policy = {"rules": [{"users": [], "agents": [], "platform": True}]}
        client = _allowed_client(
            policy=policy, principal=("platform", "c1", []), on_behalf_of="user-9"
        )
        assert (await _decide(client, content=PLATFORM_CONTENT)).allowed is False

    async def test_an_agents_own_schedule_reaches_it_under_owner_only(self) -> None:
        # A schedule an agent set speaks as that agent. Owner-only admits no
        # agent, but the agent asking itself carries nobody else's request.
        policy = {"rules": [{"users": [], "agents": [], "owner": True}]}
        client = _allowed_client(
            policy=policy,
            principal=("agent", "a-fixer", []),
            sender_owner_id="user-9",
            owner_id="user-9",
        )
        assert (await _decide(client, content=PLATFORM_CONTENT)).allowed is True

    async def test_another_agents_schedule_is_still_judged(self) -> None:
        policy = {"rules": [{"users": [], "agents": [], "owner": True}]}
        client = _allowed_client(
            policy=policy,
            principal=("agent", "a-other", []),
            sender_owner_id="user-9",
            owner_id="user-9",
        )
        assert (await _decide(client, content=PLATFORM_CONTENT)).allowed is False

    async def test_marked_event_from_a_human_keeps_the_open_fast_path(self) -> None:
        # The marker on a non-platform sender is noise: an open policy still
        # admits them, and a restricted one judges them as themselves.
        open_client = _allowed_client(policy=None, principal=("user", "ext-3", []))
        assert (await _decide(open_client, content=PLATFORM_CONTENT)).allowed is True
        unresolved = _allowed_client(policy=None, principal=None)
        assert (await _decide(unresolved, content=PLATFORM_CONTENT)).allowed is True


class TestOwnerAddressing:
    """An owner-scoped policy resolves the owner at enforcement time from the
    agent's `owner_id` and the Switch users who have claimed the sender's
    platform account."""

    _POLICY = {"rules": [{"users": [], "agents": [], "owner": True}]}

    async def test_owner_allowed(self) -> None:
        client = _allowed_client(
            policy=self._POLICY,
            principal=("user", "ext-3", ["user-1"]),
            owner_id="user-1",
        )
        assert (await _decide(client)).allowed is True

    async def test_owner_among_several_claimants_allowed(self) -> None:
        # Someone else claiming the same account does not lock the owner out.
        client = _allowed_client(
            policy=self._POLICY,
            principal=("user", "ext-3", ["user-2", "user-1"]),
            owner_id="user-1",
        )
        assert (await _decide(client)).allowed is True

    async def test_other_user_denied_with_generic_wording(self) -> None:
        # This sender IS claimed — they just aren't the owner, so telling them
        # to link their account would be wrong.
        client = _allowed_client(
            policy=self._POLICY,
            principal=("user", "ext-9", ["user-2"]),
            owner_id="user-1",
        )
        decision = await _decide(client)
        assert decision.allowed is False
        assert decision.refusal == _ADDRESSING_DENIED_MESSAGE

    async def test_claimed_by_others_only_denied_with_generic_wording(self) -> None:
        # Several claimants, none of them the owner: still claimed, so the
        # "link your account" wording would be misleading.
        client = _allowed_client(
            policy=self._POLICY,
            principal=("user", "ext-9", ["user-2", "user-3"]),
            owner_id="user-1",
        )
        decision = await _decide(client)
        assert decision.allowed is False
        assert decision.refusal == _ADDRESSING_DENIED_MESSAGE

    async def test_unclaimed_sender_gets_link_your_account_wording(self) -> None:
        client = _allowed_client(
            policy=self._POLICY,
            principal=("user", "ext-3", []),
            owner_id="user-1",
        )
        decision = await _decide(client)
        assert decision.allowed is False
        assert decision.refusal == _ADDRESSING_UNCLAIMED_MESSAGE
        # Written for both people who read it (GitHub #1185): the owner, who
        # links, and a colleague, who asks the owner.
        assert "link this account" in decision.refusal
        assert "ask my owner to let you in" in decision.refusal

    async def test_unclaimed_sender_beside_a_linked_owner_is_not_told_to_link(
        self,
    ) -> None:
        # The owner already has an account linked on this platform, so the
        # unlinked sender is someone else, and linking cannot help them.
        client = _allowed_client(
            policy=self._POLICY,
            principal=("user", "ext-3", []),
            owner_id="user-1",
            claimed_external_ids=("ext-owner",),
        )
        decision = await _decide(client)
        assert decision.allowed is False
        assert decision.refusal == _ADDRESSING_OWNER_ONLY_MESSAGE
        assert "link" not in decision.refusal

    async def test_owner_linked_elsewhere_still_hears_how_to_link(self) -> None:
        # A link on another platform says nothing about this account: it may
        # be the owner's own, not yet linked.
        client = _allowed_client(
            policy=self._POLICY,
            principal=("user", "ext-3", []),
            owner_id="user-1",
            claimed_external_ids=("ext-owner",),
            claimed_on_bridges=("bridge-2",),
        )
        decision = await _decide(client)
        assert decision.refusal == _ADDRESSING_UNCLAIMED_MESSAGE

    async def test_unclaimed_sender_without_owner_rule_gets_generic_wording(
        self,
    ) -> None:
        # Nothing to link an account for: the policy never consults the owner.
        client = _allowed_client(
            policy={"rules": [{"users": ["ext-3"], "agents": []}]},
            principal=("user", "someone-else", []),
            owner_id="user-1",
        )
        decision = await _decide(client)
        assert decision.allowed is False
        assert decision.refusal == _ADDRESSING_DENIED_MESSAGE

    async def test_agent_sender_denied_generically(self) -> None:
        # An agent is never the owner, and the unclaimed wording is meaningless
        # for it — it has no chat account to link.
        client = _allowed_client(
            policy=self._POLICY,
            principal=("agent", "agent-7", []),
            owner_id="user-1",
        )
        decision = await _decide(client)
        assert decision.allowed is False
        assert decision.refusal == _ADDRESSING_DENIED_MESSAGE

    async def test_ownerless_agent_denies_its_would_be_owner(self) -> None:
        client = _allowed_client(
            policy=self._POLICY,
            principal=("user", "ext-3", ["user-1"]),
            owner_id=None,
        )
        assert (await _decide(client)).allowed is False

    async def test_allowed_agent_still_gets_in(self) -> None:
        policy = {"rules": [{"users": [], "agents": ["agent-7"], "owner": True}]}
        client = _allowed_client(
            policy=policy,
            principal=("agent", "agent-7", []),
            owner_id="user-1",
        )
        assert (await _decide(client)).allowed is True


class TestOwnerAgentsAddressing:
    """`owner_agents` on the room-message path (CHOO-2137)."""

    _POLICY = {"rules": [{"users": [], "agents": [], "owner_agents": True}]}

    async def test_an_agent_of_the_same_owner_is_let_in(self) -> None:
        client = _allowed_client(
            policy=self._POLICY,
            principal=("agent", "manager", []),
            sender_owner_id="user-1",
            owner_id="user-1",
        )
        assert (await _decide(client)).allowed is True

    async def test_somebody_elses_agent_is_refused(self) -> None:
        client = _allowed_client(
            policy=self._POLICY,
            principal=("agent", "their-manager", []),
            sender_owner_id="user-2",
            owner_id="user-1",
        )
        decision = await _decide(client)
        assert decision.allowed is False
        assert decision.refusal == _ADDRESSING_DENIED_MESSAGE

    async def test_the_owner_in_person_is_not_covered_by_it(self) -> None:
        # Only `owner` admits the human. A rule that says "my agents may" and
        # silently also meant "I may" would make the two shortcuts identical.
        client = _allowed_client(
            policy=self._POLICY,
            principal=("user", "ext-3", ["user-1"]),
            owner_id="user-1",
        )
        assert (await _decide(client)).allowed is False

    async def test_the_refusal_does_not_tell_an_agent_to_link_an_account(
        self,
    ) -> None:
        # The unclaimed-identity wording is for a human whose chat account
        # nobody has claimed. An agent has none to link, so pointing it at that
        # would send whoever reads the room down the wrong path.
        policy = {
            "rules": [{"users": [], "agents": [], "owner": True, "owner_agents": True}]
        }
        client = _allowed_client(
            policy=policy,
            principal=("agent", "stranger", []),
            sender_owner_id="user-2",
            owner_id="user-1",
        )
        assert (await _decide(client)).refusal == _ADDRESSING_DENIED_MESSAGE


def _standing(*, spent: int) -> BudgetStanding:
    return BudgetStanding(
        id="budget-1",
        agent_id="agent-1",
        agent_name="fixer",
        metric="turns",
        model="",
        amount_limit=10,
        period_hours=24,
        spent=spent,
        resets_at=datetime(2026, 1, 2, tzinfo=UTC),
    )


class _FakeBudgetStore:
    def __init__(self, standings: list[BudgetStanding]) -> None:
        self._standings = standings

    async def standings(self, _session, *, tenant_id, agent_id):  # type: ignore[no-untyped-def]
        return self._standings


def _gate_client(  # type: ignore[no-untyped-def]
    *,
    allowed: bool,
    refusal: str = _ADDRESSING_DENIED_MESSAGE,
    budgets: list[BudgetStanding] | None = None,
    owner: str | None = None,
):
    """Fake client for _gate_addressed and the auto-reply it hands back.
    `owner` is how the agent's owner can be named in the room, if at all."""
    sent: list[dict] = []

    async def _owner_to_ask(_session, _agent, _bridge_id):  # type: ignore[no-untyped-def]
        return owner

    async def _addressing_allowed(
        _session, _agent, _sender_user_id, _room_id, _content=None
    ):  # type: ignore[no-untyped-def]
        return _AddressingDecision(allowed=allowed, refusal="" if allowed else refusal)

    async def _send_message(room_id, body, **kwargs):  # type: ignore[no-untyped-def]
        sent.append({"room_id": room_id, "body": body, **kwargs})

    def _sender_handle(_event):  # type: ignore[no-untyped-def]
        return "human"

    async def _hosted_block(_session, _agent):  # type: ignore[no-untyped-def]
        return None  # not a paused or turned-off hosted agent

    client = SimpleNamespace(
        agent=SimpleNamespace(id="agent-1", name="fixer"),
        _hosted_block=_hosted_block,
        _owner_to_ask=_owner_to_ask,
        tenant_id="tenant-1",
        _budget_guard=BudgetGuard(_FakeBudgetStore(budgets or [])),  # type: ignore[arg-type]
        _addressing_allowed=_addressing_allowed,
        actor=SimpleNamespace(send_message=_send_message),
        _sender_handle=_sender_handle,
        _triggered_by_auto_reply=AgentRecipient._triggered_by_auto_reply,
    )
    client._post_auto_reply = AgentRecipient._post_auto_reply.__get__(client)
    client.sent = sent  # type: ignore[attr-defined]
    return client


def _room() -> RoomRef:
    return RoomRef(room_id="!matrix:switch.local")


async def _gate(client: SimpleNamespace, event: SimpleNamespace):  # type: ignore[no-untyped-def]
    """Run the gate and post whatever refusal it hands back, the way on_message
    does — the gate itself never touches Matrix, so that its caller can close
    the database session first."""
    outcome = await AgentRecipient._gate_addressed(
        client, None, client.agent, event, _meta()
    )
    if outcome.refusal is not None:
        await client._post_auto_reply(
            "!matrix:switch.local", event, outcome.refusal, "$root"
        )
    return outcome


class TestGateAddressed:
    async def test_allowed_stays_addressed(self) -> None:
        client = _gate_client(allowed=True)
        outcome = await _gate(client, _event())
        assert outcome.addressed is True
        assert outcome.refusal is None
        assert client.sent == []

    async def test_denied_demotes_and_replies(self) -> None:
        client = _gate_client(allowed=False)
        outcome = await _gate(client, _event())
        assert outcome.addressed is False
        assert len(client.sent) == 1
        reply = client.sent[0]
        assert _ADDRESSING_DENIED_MESSAGE in reply["body"]
        assert reply["body"].startswith("@human")
        # Guarded so a denied auto-reply can't re-trigger another one.
        assert reply["extra_content"] == {AUTO_REPLY_FLAG: True}
        assert reply["thread_root_id"] == "$root"

    async def test_a_reply_to_a_message_kept_in_switch_is_kept_there(self) -> None:
        client = _gate_client(allowed=False)
        event = _event()
        event.content[ROOM_ONLY_FLAG] = True
        await _gate(client, event)
        assert client.sent[0]["extra_content"] == {
            AUTO_REPLY_FLAG: True,
            ROOM_ONLY_FLAG: True,
        }

    async def test_an_owner_who_can_be_named_is_asked_in_the_same_reply(self) -> None:
        client = _gate_client(allowed=False, owner="ada")
        await _gate(client, _event())
        assert client.sent[0]["body"] == (
            "You can't talk to me in this room: my owner, @ada, has "
            "limited who can talk to me here. @ada, do you want to let @human "
            "talk to me in this room? Reply yes here and I'll ask you to "
            "approve it."
        )

    async def test_an_owner_only_agent_asks_its_owner_too(self) -> None:
        client = _gate_client(
            allowed=False, refusal=_ADDRESSING_OWNER_ONLY_MESSAGE, owner="ada"
        )
        await _gate(client, _event())
        body = client.sent[0]["body"]
        assert body.startswith("I only talk to my owner, @ada. @ada, do you")
        assert "let @human talk to me in this room" in body

    async def test_a_sender_who_may_be_the_owner_is_not_asked_about(self) -> None:
        """An unlinked account may be the owner's own: linking it settles
        that, and asking the owner to let themselves in would not."""
        client = _gate_client(
            allowed=False, refusal=_ADDRESSING_UNCLAIMED_MESSAGE, owner="ada"
        )
        await _gate(client, _event())
        assert _ADDRESSING_UNCLAIMED_MESSAGE in client.sent[0]["body"]

    async def test_denied_auto_reply_does_not_ping_pong(self) -> None:
        # If the tagging message was itself an auto-reply, do not reply again.
        client = _gate_client(allowed=False)
        outcome = await _gate(client, _event(auto_reply=True))
        assert outcome.addressed is False
        assert outcome.refusal is None
        assert client.sent == []

    async def test_reply_carries_the_decision_wording(self) -> None:
        # The refusal the decision chose is what the sender sees, not a
        # re-derived generic one.
        client = _gate_client(allowed=False, refusal=_ADDRESSING_UNCLAIMED_MESSAGE)
        await _gate(client, _event())
        assert _ADDRESSING_UNCLAIMED_MESSAGE in client.sent[0]["body"]

    async def test_nothing_is_posted_from_inside_the_gate(self) -> None:
        # The point of returning the refusal: the caller holds a database
        # session while the gate runs and must close it before talking to
        # Matrix.
        client = _gate_client(allowed=False)
        outcome = await AgentRecipient._gate_addressed(
            client, None, client.agent, _event(), _meta()
        )
        assert outcome.refusal == _ADDRESSING_DENIED_MESSAGE
        assert client.sent == []

    async def test_an_agent_within_its_budget_stays_addressed(self) -> None:
        client = _gate_client(allowed=True, budgets=[_standing(spent=9)])
        outcome = await _gate(client, _event())
        assert outcome.addressed is True
        assert client.sent == []

    async def test_an_agent_over_budget_is_demoted_and_says_so(self) -> None:
        client = _gate_client(allowed=True, budgets=[_standing(spent=10)])
        outcome = await _gate(client, _event())
        assert outcome.addressed is False
        reply = client.sent[0]
        assert "Agent fixer has reached its budget of 10 turns per 24h" in reply["body"]
        assert "2026-01-02 00:00 UTC" in reply["body"]
        assert reply["extra_content"] == {AUTO_REPLY_FLAG: True}

    async def test_an_over_budget_agent_does_not_answer_an_auto_reply(self) -> None:
        client = _gate_client(allowed=True, budgets=[_standing(spent=10)])
        outcome = await _gate(client, _event(auto_reply=True))
        assert outcome.addressed is False
        assert client.sent == []

    async def test_a_denied_sender_hears_the_policy_not_the_budget(self) -> None:
        client = _gate_client(allowed=False, budgets=[_standing(spent=10)])
        await _gate(client, _event())
        assert _ADDRESSING_DENIED_MESSAGE in client.sent[0]["body"]


def _command(
    args: str = "", user_id: str = "@u:switch.local", command: str = "reset"
) -> SimpleNamespace:
    return SimpleNamespace(
        command=command, args=args, user_id=user_id, thread_id="$cmd"
    )


def _command_client(*, allowed: bool, targets_me: bool):  # type: ignore[no-untyped-def]
    """Fake client for _gate_command: records any command reply posted."""
    replies: list[dict] = []

    async def _addressing_allowed(
        _session, _agent, _sender_user_id, _room_id, _content=None
    ):  # type: ignore[no-untyped-def]
        return _AddressingDecision(
            allowed=allowed, refusal="" if allowed else _ADDRESSING_DENIED_MESSAGE
        )

    async def _targets_me(_session, _args, _room_id):  # type: ignore[no-untyped-def]
        return targets_me

    async def _reply_command(room_id, body, **kwargs):  # type: ignore[no-untyped-def]
        replies.append({"room_id": room_id, "body": body, **kwargs})

    agent = SimpleNamespace(name="fixer")

    async def _fresh_agent(_session):  # type: ignore[no-untyped-def]
        return agent

    client = SimpleNamespace(
        agent=agent,
        session_factory=_session_factory,
        _fresh_agent=_fresh_agent,
        _addressing_allowed=_addressing_allowed,
        _command_targets_me_explicitly=_targets_me,
        reply_command=_reply_command,
    )
    client.replies = replies  # type: ignore[attr-defined]
    client._command_refusal = functools.partial(  # type: ignore[attr-defined]
        AgentRecipient._command_refusal, client
    )
    return client


class TestGateCommand:
    """Commands drive the agent as surely as a message does, so they run
    through the same policy — but a room-wide command is declined quietly."""

    async def test_allowed_passes_through(self) -> None:
        client = _command_client(allowed=True, targets_me=True)
        result = await AgentRecipient._gate_command(
            client, _room(), _command(args="@fixer"), _meta()
        )
        assert result is True
        assert client.replies == []

    async def test_denied_and_explicitly_targeted_replies(self) -> None:
        client = _command_client(allowed=False, targets_me=True)
        result = await AgentRecipient._gate_command(
            client, _room(), _command(args="@fixer"), _meta()
        )
        assert result is False
        assert len(client.replies) == 1
        reply = client.replies[0]
        assert reply["room_id"] == "!matrix:switch.local"
        assert reply["body"] == _ADDRESSING_DENIED_MESSAGE
        assert reply["thread_root_id"] == "$cmd"

    async def test_denied_room_wide_command_is_declined_quietly(self) -> None:
        # `!reset-all-agents` (or a bare `!reset`) makes no claim about this
        # agent; answering every one would flood a room of restricted agents.
        client = _command_client(allowed=False, targets_me=False)
        result = await AgentRecipient._gate_command(
            client, _room(), _command(command="reset-all-agents", args=""), _meta()
        )
        assert result is False
        assert client.replies == []


class TestCommandTargetsMeExplicitly:
    """Only an `@` token naming this agent (name, alias, or a role it holds)
    counts as explicit targeting."""

    def _client(self, *, name: str = "fixer", alias: bool = False, role: bool = False):  # type: ignore[no-untyped-def]
        async def _tags_alias(_session, _text, _room_id):  # type: ignore[no-untyped-def]
            return alias

        async def _tags_role(_session, _text, _room_id):  # type: ignore[no-untyped-def]
            return role

        client = SimpleNamespace(
            agent=SimpleNamespace(name=name),
            _text_tags_my_alias=_tags_alias,
            _text_tags_my_role=_tags_role,
        )
        client._args_tag_my_name = lambda text: AgentRecipient._args_tag_my_name(  # type: ignore[attr-defined]
            client, text
        )
        return client

    async def test_no_at_token_is_not_explicit(self) -> None:
        client = self._client()
        assert (
            await AgentRecipient._command_targets_me_explicitly(
                client, None, "", "room-1"
            )
            is False
        )

    async def test_own_name_is_explicit(self) -> None:
        client = self._client()
        assert (
            await AgentRecipient._command_targets_me_explicitly(
                client, None, "@fixer", "room-1"
            )
            is True
        )

    async def test_another_agents_name_is_not_explicit(self) -> None:
        client = self._client()
        assert (
            await AgentRecipient._command_targets_me_explicitly(
                client, None, "@someone-else", "room-1"
            )
            is False
        )

    async def test_alias_is_explicit(self) -> None:
        client = self._client(alias=True)
        assert (
            await AgentRecipient._command_targets_me_explicitly(
                client, None, "@nickname", "room-1"
            )
            is True
        )

    async def test_held_role_is_explicit(self) -> None:
        client = self._client(role=True)
        assert (
            await AgentRecipient._command_targets_me_explicitly(
                client, None, "@manager", "room-1"
            )
            is True
        )
