from __future__ import annotations

import pytest
from pydantic import ValidationError

from switch_core.addressing import (
    AddressingPolicy,
    AddressingRule,
    can_address,
    default_agent_policy,
    lets_in_more,
    never_allows,
    owner_and_owner_agents_policy,
    owner_only_policy,
    parse_policy,
    platform_allowed_policy,
    policy_kind,
)


def _allows(policy: AddressingPolicy, **kw: object) -> bool:
    defaults = dict(
        room_id="room-1",
        group_id=None,
        sender_kind="user",
        sender_id="u1",
        sender_user_ids=[],
        sender_owner_user_id=None,
        owner_user_id=None,
    )
    defaults.update(kw)
    return can_address(policy, **defaults)  # type: ignore[arg-type]


class TestOpenPolicy:
    """No rules → open: anyone may address (today's behaviour, preserved)."""

    def test_empty_policy_allows_everyone(self) -> None:
        policy = AddressingPolicy()
        assert policy.is_open() is True
        assert _allows(policy, sender_kind="user", sender_id="anyone") is True
        assert _allows(policy, sender_kind="agent", sender_id="any-agent") is True

    def test_parse_none_is_open(self) -> None:
        assert parse_policy(None).is_open() is True

    def test_parse_empty_dict_is_open(self) -> None:
        assert parse_policy({}).is_open() is True

    def test_policy_with_rules_is_not_open(self) -> None:
        policy = AddressingPolicy(rules=[AddressingRule()])
        assert policy.is_open() is False


class TestDenyByDefault:
    """With rules present, only matching attempts are permitted."""

    def test_wildcard_rule_allows_all(self) -> None:
        # A single all-"*" rule is equivalent to open, but explicitly so.
        policy = AddressingPolicy(rules=[AddressingRule()])
        assert _allows(policy, sender_kind="user", sender_id="u1") is True
        assert _allows(policy, sender_kind="agent", sender_id="a1") is True

    def test_non_matching_room_denied(self) -> None:
        policy = AddressingPolicy(rules=[AddressingRule(rooms=["room-9"])])
        assert _allows(policy, room_id="room-1") is False
        assert _allows(policy, room_id="room-9") is True


class TestSenderKinds:
    """`users` matches human senders; `agents` matches agent senders. The two
    are independent: an empty list on one kind excludes it entirely."""

    def test_users_only_excludes_agents(self) -> None:
        # owner-only shape: allow one human, no agents.
        policy = AddressingPolicy(rules=[AddressingRule(users=["owner"], agents=[])])
        assert _allows(policy, sender_kind="user", sender_id="owner") is True
        assert _allows(policy, sender_kind="user", sender_id="someone") is False
        assert _allows(policy, sender_kind="agent", sender_id="owner") is False

    def test_a_switch_user_named_in_users_is_admitted_however_they_speak(
        self,
    ) -> None:
        policy = AddressingPolicy(rules=[AddressingRule(users=["ann"], agents=[])])
        # In a Switch chat, and from a chat account she claimed.
        assert _allows(policy, sender_id="member-client", sender_user_ids=["ann"])
        assert _allows(policy, sender_id="slack-account", sender_user_ids=["ann"])
        assert not _allows(policy, sender_id="other", sender_user_ids=["bob"])
        assert not _allows(policy, sender_id="unclaimed", sender_user_ids=[])
        # An agent is never the person: it gets in through `agents` only.
        assert not _allows(
            policy, sender_kind="agent", sender_id="a1", sender_owner_user_id="ann"
        )

    def test_agents_only_excludes_users(self) -> None:
        policy = AddressingPolicy(rules=[AddressingRule(users=[], agents=["a1"])])
        assert _allows(policy, sender_kind="agent", sender_id="a1") is True
        assert _allows(policy, sender_kind="agent", sender_id="a2") is False
        assert _allows(policy, sender_kind="user", sender_id="a1") is False

    def test_empty_subset_matches_nothing(self) -> None:
        # A rule with both sender dimensions empty admits no one.
        policy = AddressingPolicy(rules=[AddressingRule(users=[], agents=[])])
        assert _allows(policy, sender_kind="user", sender_id="u1") is False
        assert _allows(policy, sender_kind="agent", sender_id="a1") is False


class TestRoomAndGroupScoping:
    def test_room_subset(self) -> None:
        policy = AddressingPolicy(rules=[AddressingRule(rooms=["r1", "r2"])])
        assert _allows(policy, room_id="r1") is True
        assert _allows(policy, room_id="r3") is False

    def test_group_subset(self) -> None:
        policy = AddressingPolicy(rules=[AddressingRule(room_groups=["g1"])])
        assert _allows(policy, group_id="g1") is True
        assert _allows(policy, group_id="g2") is False

    def test_ungrouped_room_only_matches_wildcard_group(self) -> None:
        # group_id None (ungrouped room) is admitted by "*" but not by a subset.
        wildcard = AddressingPolicy(rules=[AddressingRule(room_groups="*")])
        subset = AddressingPolicy(rules=[AddressingRule(room_groups=["g1"])])
        assert _allows(wildcard, group_id=None) is True
        assert _allows(subset, group_id=None) is False

    def test_room_and_group_are_conjunctive(self) -> None:
        # Both must match within a single rule.
        policy = AddressingPolicy(
            rules=[AddressingRule(rooms=["r1"], room_groups=["g1"])]
        )
        assert _allows(policy, room_id="r1", group_id="g1") is True
        assert _allows(policy, room_id="r1", group_id="g2") is False
        assert _allows(policy, room_id="r2", group_id="g1") is False


class TestMultipleRules:
    def test_any_rule_permits(self) -> None:
        # Two rules: humans in r1, or agent a1 anywhere.
        policy = AddressingPolicy(
            rules=[
                AddressingRule(rooms=["r1"], agents=[]),
                AddressingRule(agents=["a1"], users=[]),
            ]
        )
        assert _allows(policy, room_id="r1", sender_kind="user", sender_id="u1") is True
        assert (
            _allows(policy, room_id="r2", sender_kind="user", sender_id="u1") is False
        )
        assert (
            _allows(policy, room_id="r2", sender_kind="agent", sender_id="a1") is True
        )
        assert (
            _allows(policy, room_id="r2", sender_kind="agent", sender_id="a2") is False
        )


class TestOwnerRule:
    """`owner=True` admits the agent's owner as a symbolic subject, resolved
    at enforcement time from `owner_user_id` and the set of Switch users who
    have claimed the sender's platform account."""

    def _policy(self) -> AddressingPolicy:
        # Owner and nobody else: no other human, no agent.
        return AddressingPolicy(rules=[AddressingRule(users=[], agents=[], owner=True)])

    def test_owner_matches(self) -> None:
        assert (
            _allows(
                self._policy(),
                sender_kind="user",
                sender_id="ext-3",
                sender_user_ids=["user-1"],
                owner_user_id="user-1",
            )
            is True
        )

    def test_different_user_denied(self) -> None:
        assert (
            _allows(
                self._policy(),
                sender_kind="user",
                sender_id="ext-9",
                sender_user_ids=["user-2"],
                owner_user_id="user-1",
            )
            is False
        )

    def test_owner_among_several_claimants_matches(self) -> None:
        # Claiming is not exclusive: a shared or duplicated account may be
        # claimed by several Switch users, and the owner need only be one of
        # them. Requiring them to be the sole claimant would let anyone else
        # deny the owner their own agent just by claiming the account too.
        assert (
            _allows(
                self._policy(),
                sender_kind="user",
                sender_id="ext-3",
                sender_user_ids=["user-2", "user-1", "user-3"],
                owner_user_id="user-1",
            )
            is True
        )

    def test_claimants_without_the_owner_denied(self) -> None:
        # Claimed, just not by the owner — a stranger's claim admits nobody.
        assert (
            _allows(
                self._policy(),
                sender_kind="user",
                sender_id="ext-9",
                sender_user_ids=["user-2", "user-3"],
                owner_user_id="user-1",
            )
            is False
        )

    def test_ownerless_agent_denies(self) -> None:
        # No owner to match against — not a permissive guess.
        assert (
            _allows(
                self._policy(),
                sender_kind="user",
                sender_id="ext-3",
                sender_user_ids=["user-1"],
                owner_user_id=None,
            )
            is False
        )

    def test_unclaimed_identity_denies(self) -> None:
        # The platform identity belongs to no Switch user, so it cannot be
        # recognised as the owner even if the human behind it is.
        assert (
            _allows(
                self._policy(),
                sender_kind="user",
                sender_id="ext-3",
                sender_user_ids=[],
                owner_user_id="user-1",
            )
            is False
        )

    def test_both_none_denies(self) -> None:
        assert (
            _allows(
                self._policy(),
                sender_kind="user",
                sender_id="ext-3",
                sender_user_ids=[],
                owner_user_id=None,
            )
            is False
        )

    def test_agent_sender_is_never_the_owner(self) -> None:
        # An agent owned by the same person is still just an agent: it must be
        # admitted through `agents`, never through `owner`.
        assert (
            _allows(
                self._policy(),
                sender_kind="agent",
                sender_id="agent-7",
                sender_user_ids=["user-1"],
                owner_user_id="user-1",
            )
            is False
        )

    def test_owner_still_scoped_by_room(self) -> None:
        # `owner` widens the sender dimension, not the room/group ones.
        policy = AddressingPolicy(
            rules=[AddressingRule(rooms=["r1"], users=[], agents=[], owner=True)]
        )
        assert (
            _allows(
                policy,
                room_id="r1",
                sender_user_ids=["user-1"],
                owner_user_id="user-1",
            )
            is True
        )
        assert (
            _allows(
                policy,
                room_id="r2",
                sender_user_ids=["user-1"],
                owner_user_id="user-1",
            )
            is False
        )

    def test_owner_flag_off_ignores_the_ids(self) -> None:
        policy = AddressingPolicy(rules=[AddressingRule(users=[], agents=[])])
        assert (
            _allows(
                policy,
                sender_user_ids=["user-1"],
                owner_user_id="user-1",
            )
            is False
        )


class TestOwnerAgentsRule:
    """`owner_agents`: any agent the target's owner also owns (CHOO-2137).

    The counterpart to `owner` on the other side of the sender split. It exists
    because an owner's orchestration is the owner acting: a manager agent
    handing work to a worker both belong to the same person, and listing each
    one by id goes stale the next time they register one.
    """

    OWNED = AddressingPolicy(
        rules=[AddressingRule(users=[], agents=[], owner_agents=True)]
    )

    def test_an_agent_of_the_same_owner_is_admitted(self) -> None:
        assert (
            _allows(
                self.OWNED,
                sender_kind="agent",
                sender_id="manager",
                sender_owner_user_id="user-1",
                owner_user_id="user-1",
            )
            is True
        )

    def test_somebody_elses_agent_is_not(self) -> None:
        assert (
            _allows(
                self.OWNED,
                sender_kind="agent",
                sender_id="their-manager",
                sender_owner_user_id="user-2",
                owner_user_id="user-1",
            )
            is False
        )

    def test_an_unowned_sender_does_not_inherit_the_fleet(self) -> None:
        # Ownerless is not a wildcard. An agent registered without an owner
        # must not slip into every owner-scoped policy at once.
        assert (
            _allows(
                self.OWNED,
                sender_kind="agent",
                sender_id="orphan",
                sender_owner_user_id=None,
                owner_user_id="user-1",
            )
            is False
        )

    def test_an_unowned_target_admits_nobody_this_way(self) -> None:
        # Two ownerless agents are not each other's, and matching None to None
        # would make them so.
        assert (
            _allows(
                self.OWNED,
                sender_kind="agent",
                sender_id="orphan",
                sender_owner_user_id=None,
                owner_user_id=None,
            )
            is False
        )

    def test_it_does_not_let_the_owner_in_as_a_human(self) -> None:
        # The two subjects are separate on purpose: "my agents may" is not
        # "I may". Only `owner` admits the person.
        assert (
            _allows(
                self.OWNED,
                sender_kind="user",
                sender_id="ext-3",
                sender_user_ids=["user-1"],
                owner_user_id="user-1",
            )
            is False
        )

    def test_it_is_still_scoped_by_room(self) -> None:
        policy = AddressingPolicy(
            rules=[AddressingRule(rooms=["r1"], users=[], agents=[], owner_agents=True)]
        )
        for room, expected in (("r1", True), ("r2", False)):
            assert (
                _allows(
                    policy,
                    room_id=room,
                    sender_kind="agent",
                    sender_id="manager",
                    sender_owner_user_id="user-1",
                    owner_user_id="user-1",
                )
                is expected
            )

    def test_off_by_default_for_a_policy_written_before_it_existed(self) -> None:
        # Stored policies carry no `owner_agents` key. Reading absence as true
        # would quietly widen every existing owner-only agent.
        policy = parse_policy({"rules": [{"users": [], "agents": [], "owner": True}]})
        assert policy.rules[0].owner_agents is False
        assert (
            _allows(
                policy,
                sender_kind="agent",
                sender_id="manager",
                sender_owner_user_id="user-1",
                owner_user_id="user-1",
            )
            is False
        )


class TestOwnerAndOwnerAgentsPolicy:
    """The shape a Switch Console agent is created on."""

    def test_admits_the_owner_and_their_agents(self) -> None:
        policy = owner_and_owner_agents_policy()
        assert (
            _allows(
                policy,
                sender_kind="user",
                sender_id="ext-3",
                sender_user_ids=["user-1"],
                owner_user_id="user-1",
            )
            is True
        )
        assert (
            _allows(
                policy,
                sender_kind="agent",
                sender_id="manager",
                sender_owner_user_id="user-1",
                owner_user_id="user-1",
            )
            is True
        )

    def test_and_nobody_else(self) -> None:
        policy = owner_and_owner_agents_policy()
        assert (
            _allows(
                policy,
                sender_kind="user",
                sender_id="ext-9",
                sender_user_ids=["user-2"],
                owner_user_id="user-1",
            )
            is False
        )
        assert (
            _allows(
                policy,
                sender_kind="agent",
                sender_id="their-agent",
                sender_owner_user_id="user-2",
                owner_user_id="user-1",
            )
            is False
        )

    def test_shape(self) -> None:
        assert owner_and_owner_agents_policy().model_dump() == {
            "rules": [
                {
                    "rooms": "*",
                    "room_groups": "*",
                    "users": [],
                    "agents": [],
                    "owner": True,
                    "owner_agents": True,
                    "platform": False,
                }
            ]
        }


class TestOwnerOnlyPolicy:
    """Strictly the owner: the narrower of the two shortcuts."""

    def test_admits_only_the_owner(self) -> None:
        policy = owner_only_policy([])
        assert policy.is_open() is False
        assert (
            _allows(
                policy,
                sender_kind="user",
                sender_id="ext-3",
                sender_user_ids=["user-1"],
                owner_user_id="user-1",
            )
            is True
        )
        assert (
            _allows(
                policy,
                sender_kind="user",
                sender_id="ext-9",
                sender_user_ids=["user-2"],
                owner_user_id="user-1",
            )
            is False
        )
        assert (
            _allows(
                policy,
                sender_kind="agent",
                sender_id="agent-7",
                sender_user_ids=[],
                owner_user_id="user-1",
            )
            is False
        )

    def test_allowed_agent_is_let_in(self) -> None:
        # How a dispatcher (manager / orchestrator) is granted access.
        policy = owner_only_policy(["dispatcher"])
        assert (
            _allows(
                policy,
                sender_kind="agent",
                sender_id="dispatcher",
                sender_user_ids=[],
                owner_user_id="user-1",
            )
            is True
        )
        assert (
            _allows(
                policy,
                sender_kind="agent",
                sender_id="other-agent",
                sender_user_ids=[],
                owner_user_id="user-1",
            )
            is False
        )
        # Still owner-only on the human side.
        assert (
            _allows(
                policy,
                sender_kind="user",
                sender_id="dispatcher",
                sender_user_ids=["user-2"],
                owner_user_id="user-1",
            )
            is False
        )
        assert (
            _allows(
                policy,
                sender_kind="user",
                sender_id="ext-3",
                sender_user_ids=["user-1"],
                owner_user_id="user-1",
            )
            is True
        )

    def test_applies_in_every_room(self) -> None:
        policy = owner_only_policy([])
        assert (
            _allows(
                policy,
                room_id="any-room",
                group_id="any-group",
                sender_user_ids=["user-1"],
                owner_user_id="user-1",
            )
            is True
        )
        assert (
            _allows(
                policy,
                room_id="other-room",
                group_id=None,
                sender_user_ids=["user-1"],
                owner_user_id="user-1",
            )
            is True
        )

    def test_shape(self) -> None:
        assert owner_only_policy(["a1"]).model_dump() == {
            "rules": [
                {
                    "rooms": "*",
                    "room_groups": "*",
                    "users": [],
                    "agents": ["a1"],
                    "owner": True,
                    "owner_agents": False,
                    "platform": False,
                }
            ]
        }


class TestRequiresOwnerIdentity:
    """Flags a policy that admits nobody until the owner claims an identity."""

    def test_false_when_open(self) -> None:
        assert AddressingPolicy().requires_owner_identity() is False

    def test_false_without_owner_rules(self) -> None:
        policy = AddressingPolicy(rules=[AddressingRule(users=["u1"], agents=[])])
        assert policy.requires_owner_identity() is False

    def test_true_when_any_rule_is_owner_scoped(self) -> None:
        policy = AddressingPolicy(
            rules=[
                AddressingRule(users=["u1"], agents=[]),
                AddressingRule(users=[], agents=[], owner=True),
            ]
        )
        assert policy.requires_owner_identity() is True

    def test_true_for_owner_only_policy(self) -> None:
        assert owner_only_policy([]).requires_owner_identity() is True


class TestPolicyKind:
    """Which Console choice a stored policy is, as agents read it back."""

    def test_no_policy_is_anyone(self) -> None:
        assert policy_kind(None) == "anyone"

    def test_no_rules_is_anyone(self) -> None:
        assert policy_kind({"rules": []}) == "anyone"

    def test_owner_only(self) -> None:
        assert policy_kind(owner_only_policy([]).model_dump()) == "owner_only"

    def test_default_is_owner_and_owner_agents(self) -> None:
        assert (
            policy_kind(default_agent_policy().model_dump()) == "owner_and_owner_agents"
        )

    def test_a_rule_stored_without_its_defaults_still_matches(self) -> None:
        stored = {"rules": [{"users": [], "agents": [], "owner": True}]}
        assert policy_kind(stored) == "owner_only"

    def test_owner_only_with_granted_agents_is_custom(self) -> None:
        assert policy_kind(owner_only_policy(["a1"]).model_dump()) == "custom"

    def test_named_people_are_custom(self) -> None:
        policy = AddressingPolicy(rules=[AddressingRule(users=["u1"], agents=[])])
        assert policy_kind(policy.model_dump()) == "custom"


class TestAdmitsOthers:
    """Whether anyone but the owner can address the agent."""

    OWN = {"owner_identity_ids": {"ext-owner"}, "agent_id": "the-agent"}

    def test_open_policy_admits_others(self) -> None:
        assert AddressingPolicy().admits_others(**self.OWN) is True

    def test_the_owner_alone_does_not(self) -> None:
        assert owner_only_policy([]).admits_others(**self.OWN) is False

    def test_the_owners_agents_do_not(self) -> None:
        assert owner_and_owner_agents_policy().admits_others(**self.OWN) is False
        assert default_agent_policy().admits_others(**self.OWN) is False

    def test_an_agent_named_by_id_does(self) -> None:
        assert owner_only_policy(["own-agent"]).admits_others(**self.OWN) is True

    def test_the_agent_itself_named_by_id_does_not(self) -> None:
        # A rule letting the agent reach itself (its own schedule) lets nobody
        # else in.
        assert owner_only_policy(["the-agent"]).admits_others(**self.OWN) is False
        room_rule = AddressingPolicy(
            rules=[
                *owner_only_policy([]).rules,
                AddressingRule(rooms=["room-x"], users=[], agents=["the-agent"]),
            ]
        )
        assert room_rule.admits_others(**self.OWN) is False

    def test_another_agent_beside_itself_does(self) -> None:
        assert (
            owner_only_policy(["the-agent", "own-agent"]).admits_others(**self.OWN)
            is True
        )

    def test_the_owners_agents_are_still_allowed_to_address_it(self) -> None:
        assert owner_and_owner_agents_policy().allows(
            room_id="room-x",
            group_id=None,
            sender_kind="agent",
            sender_id="own-agent",
            sender_user_ids=[],
            sender_owner_user_id="owner",
            owner_user_id="owner",
        )

    def test_anyone_in_one_room_does(self) -> None:
        policy = AddressingPolicy(
            rules=[
                *owner_only_policy([]).rules,
                AddressingRule(rooms=["room-x"], users="*", agents=[]),
            ]
        )
        assert policy.admits_others(**self.OWN) is True

    def test_another_persons_identity_or_agent_does(self) -> None:
        assert (
            AddressingPolicy(
                rules=[AddressingRule(users=["ext-other"], agents=[])]
            ).admits_others(**self.OWN)
            is True
        )
        assert owner_only_policy(["their-agent"]).admits_others(**self.OWN) is True

    def test_the_owners_own_identity_does_not(self) -> None:
        policy = AddressingPolicy(
            rules=[AddressingRule(users=["ext-owner"], agents=[])]
        )
        assert policy.admits_others(**self.OWN) is False

    def test_a_platform_rule_does_not(self) -> None:
        policy = AddressingPolicy(
            rules=[
                *owner_only_policy([]).rules,
                *platform_allowed_policy().rules,
            ]
        )
        assert policy.admits_others(**self.OWN) is False


class TestValidation:
    def test_rejects_bad_dimension_scalar(self) -> None:
        with pytest.raises(ValidationError):
            AddressingRule(rooms="everyone")  # type: ignore[arg-type]

    def test_rejects_non_string_ids(self) -> None:
        with pytest.raises(ValidationError):
            AddressingRule(users=[1, 2])  # type: ignore[list-item]

    def test_roundtrips_through_dict(self) -> None:
        policy = AddressingPolicy(
            rules=[AddressingRule(rooms=["r1"], users=["u1"], agents=[])]
        )
        assert parse_policy(policy.model_dump()) == policy

    def test_owner_flag_roundtrips(self) -> None:
        policy = owner_only_policy(["a1"])
        assert parse_policy(policy.model_dump()) == policy

    def test_stored_policy_without_owner_key_defaults_to_false(self) -> None:
        # A pre-CHOO-2137 blob has no `owner` key; it must not become truthy.
        policy = parse_policy({"rules": [{"users": ["u1"], "agents": []}]})
        assert policy.requires_owner_identity() is False

    def test_stored_policy_without_platform_key_defaults_to_false(self) -> None:
        # A policy stored before the platform key existed must deny the platform.
        policy = parse_policy({"rules": [{"users": ["u1"], "agents": []}]})
        assert policy.rules[0].platform is False
        assert _allows(policy, sender_kind="platform", sender_id="switch") is False

    def test_platform_flag_roundtrips(self) -> None:
        policy = platform_allowed_policy()
        assert parse_policy(policy.model_dump()) == policy


class TestPlatformSenderKind:
    """Platform senders are always denied unless explicitly allowed.

    Unlike user/agent, an open policy (no rules) also refuses the platform.
    This is "deny by default with no configuration needed."
    """

    def test_open_policy_denies_platform(self) -> None:
        policy = AddressingPolicy()
        assert policy.is_open() is True
        # Users and agents still allowed; only platform is refused.
        assert _allows(policy, sender_kind="user", sender_id="u1") is True
        assert _allows(policy, sender_kind="agent", sender_id="a1") is True
        assert _allows(policy, sender_kind="platform", sender_id="switch") is False

    def test_rules_without_platform_deny_it(self) -> None:
        # A rule admitting everyone (wildcard users + agents) still denies platform.
        policy = AddressingPolicy(rules=[AddressingRule()])
        assert _allows(policy, sender_kind="user", sender_id="u1") is True
        assert _allows(policy, sender_kind="agent", sender_id="a1") is True
        assert _allows(policy, sender_kind="platform", sender_id="switch") is False

    def test_platform_rule_allows_it(self) -> None:
        policy = AddressingPolicy(
            rules=[AddressingRule(users=[], agents=[], platform=True)]
        )
        assert _allows(policy, sender_kind="platform", sender_id="switch") is True

    def test_platform_rule_respects_room_scoping(self) -> None:
        policy = AddressingPolicy(
            rules=[AddressingRule(rooms=["r1"], users=[], agents=[], platform=True)]
        )
        assert (
            _allows(policy, room_id="r1", sender_kind="platform", sender_id="switch")
            is True
        )
        assert (
            _allows(policy, room_id="r2", sender_kind="platform", sender_id="switch")
            is False
        )

    def test_platform_rule_respects_group_scoping(self) -> None:
        policy = AddressingPolicy(
            rules=[
                AddressingRule(room_groups=["g1"], users=[], agents=[], platform=True)
            ]
        )
        assert (
            _allows(policy, group_id="g1", sender_kind="platform", sender_id="switch")
            is True
        )
        assert (
            _allows(policy, group_id="g2", sender_kind="platform", sender_id="switch")
            is False
        )

    def test_platform_does_not_fall_through_to_agents_dim(self) -> None:
        # A wildcard agents dimension must NOT admit platform: the platform
        # early return in _matches() prevents the fallthrough.
        policy = AddressingPolicy(rules=[AddressingRule(agents="*")])
        assert _allows(policy, sender_kind="platform", sender_id="switch") is False

    def test_platform_flag_off_by_default_for_old_policies(self) -> None:
        # A policy stored before the platform key existed carries none; it must
        # default to False rather than silently admitting the platform.
        policy = parse_policy({"rules": [{"users": [], "agents": [], "owner": True}]})
        assert policy.rules[0].platform is False
        assert _allows(policy, sender_kind="platform", sender_id="switch") is False

    def test_owner_only_policy_denies_platform(self) -> None:
        policy = owner_only_policy([])
        assert _allows(policy, sender_kind="platform", sender_id="switch") is False

    def test_owner_and_owner_agents_policy_denies_platform(self) -> None:
        policy = owner_and_owner_agents_policy()
        assert _allows(policy, sender_kind="platform", sender_id="switch") is False

    def test_platform_allowed_policy_shape(self) -> None:
        policy = platform_allowed_policy()
        assert policy.model_dump() == {
            "rules": [
                {
                    "rooms": "*",
                    "room_groups": "*",
                    "users": [],
                    "agents": [],
                    "owner": False,
                    "owner_agents": False,
                    "platform": True,
                }
            ]
        }

    def test_platform_allowed_policy_admits_platform(self) -> None:
        policy = platform_allowed_policy()
        assert _allows(policy, sender_kind="platform", sender_id="switch") is True

    def test_platform_allowed_policy_denies_users_and_agents(self) -> None:
        # Platform-only: no human, no agent.
        policy = platform_allowed_policy()
        assert _allows(policy, sender_kind="user", sender_id="u1") is False
        assert _allows(policy, sender_kind="agent", sender_id="a1") is False

    def test_mixed_rule_with_platform_and_owner(self) -> None:
        # A single rule that admits the owner AND the platform.
        policy = AddressingPolicy(
            rules=[AddressingRule(users=[], agents=[], owner=True, platform=True)]
        )
        assert (
            _allows(
                policy,
                sender_kind="user",
                sender_id="ext-3",
                sender_user_ids=["user-1"],
                owner_user_id="user-1",
            )
            is True
        )
        assert _allows(policy, sender_kind="platform", sender_id="switch") is True
        assert (
            _allows(
                policy,
                sender_kind="user",
                sender_id="ext-9",
                sender_user_ids=["user-2"],
                owner_user_id="user-1",
            )
            is False
        )


class TestNeverAllows:
    @pytest.mark.parametrize(
        "rule",
        [
            AddressingRule(rooms=[]),
            AddressingRule(room_groups=[]),
            AddressingRule(users=[], agents=[]),
        ],
    )
    def test_a_rule_that_can_never_let_anyone_in_says_why(
        self, rule: AddressingRule
    ) -> None:
        assert never_allows(rule) is not None

    @pytest.mark.parametrize(
        "rule",
        [
            AddressingRule(),
            AddressingRule(users=[], agents=[], owner=True),
            AddressingRule(users=[], agents=[], owner_agents=True),
            AddressingRule(users=[], agents=[], platform=True),
            AddressingRule(users=["u-1"], agents=[]),
            AddressingRule(rooms=["r-1"], users=[], agents=["a-1"]),
        ],
    )
    def test_a_rule_that_lets_someone_in_somewhere_is_fine(
        self, rule: AddressingRule
    ) -> None:
        assert never_allows(rule) is None

    def test_none_of_the_built_in_policies_has_one(self) -> None:
        for policy in (
            owner_only_policy([]),
            owner_and_owner_agents_policy(),
            default_agent_policy(),
            platform_allowed_policy(),
        ):
            assert [never_allows(rule) for rule in policy.rules] == [None] * len(
                policy.rules
            )


class TestLetsInMore:
    """Whether a new policy admits someone besides the owner that the old one
    did not: what only the owner may do (`PUT /agents/{id}/addressing-policy`)."""

    OPEN = AddressingPolicy()
    OWNER_ONLY = owner_only_policy([])

    def test_opening_a_restricted_agent_does(self) -> None:
        assert lets_in_more(self.OPEN, self.OWNER_ONLY) is True
        assert lets_in_more(self.OPEN, default_agent_policy()) is True

    def test_restricting_an_open_agent_does_not(self) -> None:
        assert lets_in_more(self.OWNER_ONLY, self.OPEN) is False
        assert lets_in_more(default_agent_policy(), self.OPEN) is False
        assert lets_in_more(self.OPEN, self.OPEN) is False

    def test_the_owner_alone_never_does(self) -> None:
        anywhere = AddressingPolicy(
            rules=[AddressingRule(users=[], agents=[], owner=True)]
        )
        in_one_room = AddressingPolicy(
            rules=[AddressingRule(rooms=["r1"], users=[], agents=[], owner=True)]
        )
        assert lets_in_more(anywhere, in_one_room) is False

    def test_the_owners_agents_do(self) -> None:
        assert lets_in_more(default_agent_policy(), self.OWNER_ONLY) is True
        assert lets_in_more(self.OWNER_ONLY, default_agent_policy()) is False

    def test_naming_someone_new_does(self) -> None:
        one = AddressingPolicy(rules=[AddressingRule(users=["u1"], agents=[])])
        two = AddressingPolicy(rules=[AddressingRule(users=["u1", "u2"], agents=[])])
        assert lets_in_more(two, one) is True
        assert lets_in_more(one, two) is False
        assert lets_in_more(owner_only_policy(["a1"]), self.OWNER_ONLY) is True

    def test_more_rooms_for_someone_else_does(self) -> None:
        narrow = AddressingPolicy(
            rules=[AddressingRule(rooms=["r1"], users="*", agents=[])]
        )
        wide = AddressingPolicy(rules=[AddressingRule(users="*", agents=[])])
        assert lets_in_more(wide, narrow) is True
        assert lets_in_more(narrow, wide) is False

    def test_removing_a_rule_does_not(self) -> None:
        people = AddressingRule(rooms=["r1"], users=["u1"], agents=[])
        both = AddressingPolicy(rules=[*self.OWNER_ONLY.rules, people])
        assert lets_in_more(self.OWNER_ONLY, both) is False
        assert lets_in_more(AddressingPolicy(rules=[people]), both) is False

    def test_the_platform_does_even_on_an_open_agent(self) -> None:
        """An open policy still keeps the platform's own messages out."""
        with_platform = AddressingPolicy(
            rules=[AddressingRule(users=[], agents=[], owner=True, platform=True)]
        )
        assert lets_in_more(with_platform, self.OPEN) is True
        assert lets_in_more(with_platform, with_platform) is False
