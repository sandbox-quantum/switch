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


class TestSenderKinds:
    """`users` matches human senders; `agents` matches agent senders."""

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


class TestAdmitsOthers:
    """Whether anyone but the owner can address the agent."""

    OWN = {"owner_identity_ids": {"ext-owner"}}

    def test_open_policy_admits_others(self) -> None:
        assert AddressingPolicy().admits_others(**self.OWN) is True

    def test_the_owner_alone_does_not(self) -> None:
        assert owner_only_policy([]).admits_others(**self.OWN) is False

    def test_the_owners_agents_do_not(self) -> None:
        assert owner_and_owner_agents_policy().admits_others(**self.OWN) is False
        assert default_agent_policy().admits_others(**self.OWN) is False

    def test_an_agent_named_by_id_does(self) -> None:
        assert owner_only_policy(["own-agent"]).admits_others(**self.OWN) is True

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
