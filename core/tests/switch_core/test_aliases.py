from __future__ import annotations

import pytest

from switch_core.aliases import (
    AliasError,
    check_alias_collisions,
    validate_alias_format,
    validate_alias_map,
)


class TestValidateFormat:
    @pytest.mark.parametrize("alias", ["bob", "bug-bot", "v2.fixer", "a_b", "Bob"])
    def test_valid(self, alias: str) -> None:
        validate_alias_format(alias)  # does not raise

    @pytest.mark.parametrize(
        "alias", ["", "has space", "with@at", "emoji✨", "a/b", "comma,"]
    )
    def test_invalid(self, alias: str) -> None:
        with pytest.raises(AliasError):
            validate_alias_format(alias)


class TestCollisions:
    @pytest.mark.parametrize(
        ("alias", "agent_names", "role_names", "aliases_by_agent", "match"),
        [
            pytest.param(
                "alice", ["alice", "bob"], [], {}, "real name", id="agent-name"
            ),
            pytest.param(
                "ALICE",
                ["alice"],
                [],
                {},
                "real name",
                id="agent-name-case-insensitive",
            ),
            pytest.param("manager", ["alice"], ["manager"], {}, "role", id="role"),
            pytest.param(
                "fixer",
                ["alice", "bob"],
                [],
                {"a1": "fixer"},
                "already used",
                id="other-alias",
            ),
        ],
    )
    def test_a_clash_is_refused(
        self,
        alias: str,
        agent_names: list[str],
        role_names: list[str],
        aliases_by_agent: dict[str, str],
        match: str,
    ) -> None:
        with pytest.raises(AliasError, match=match):
            check_alias_collisions(
                alias,
                target_agent_id="a2",
                agent_names=agent_names,
                role_names=role_names,
                aliases_by_agent=aliases_by_agent,
            )

    @pytest.mark.parametrize(
        ("target_agent_id", "agent_names", "role_names", "aliases_by_agent"),
        [
            # Same agent re-aliasing to a value only it currently holds is fine.
            pytest.param(
                "a1", ["alice"], [], {"a1": "fixer"}, id="replacing-own-alias"
            ),
            pytest.param(
                "a2",
                ["alice", "bob"],
                ["manager"],
                {"a1": "helper"},
                id="no-collision",
            ),
        ],
    )
    def test_no_clash_is_allowed(
        self,
        target_agent_id: str,
        agent_names: list[str],
        role_names: list[str],
        aliases_by_agent: dict[str, str],
    ) -> None:
        check_alias_collisions(
            "fixer",
            target_agent_id=target_agent_id,
            agent_names=agent_names,
            role_names=role_names,
            aliases_by_agent=aliases_by_agent,
        )


class TestValidateMap:
    def test_ok(self) -> None:
        validate_alias_map(
            {"alice": "boss", "bob": "fixer"},
            agent_names=["alice", "bob"],
            role_names=["reviewer"],
        )

    def test_target_not_in_room(self) -> None:
        with pytest.raises(AliasError, match="not an agent in this room"):
            validate_alias_map(
                {"carol": "boss"},
                agent_names=["alice", "bob"],
                role_names=[],
            )

    def test_two_agents_same_alias_in_map(self) -> None:
        with pytest.raises(AliasError, match="already used"):
            validate_alias_map(
                {"alice": "dup", "bob": "dup"},
                agent_names=["alice", "bob"],
                role_names=[],
            )

    def test_alias_equals_other_agent_name(self) -> None:
        with pytest.raises(AliasError, match="real name"):
            validate_alias_map(
                {"alice": "bob"},
                agent_names=["alice", "bob"],
                role_names=[],
            )
