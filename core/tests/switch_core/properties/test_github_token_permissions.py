"""Property tests for `connector.github-token-within-accepted`
(`switch_core.connections.adapters.github.token_permissions`).

Generates a level's required and optional permissions and what an
installation accepted, including levels GitHub knows that a level never asks
for (`admin`) and values it does not know, and checks what a token is asked
for against all three.
"""

from __future__ import annotations

from typing import Any

import pytest
from hypothesis import given
from hypothesis import strategies as st

from switch_core.connections.adapters.github import permission_rank, token_permissions

NAMES = ["contents", "pull_requests", "issues", "metadata", "checks", "actions"]
LEVEL = st.sampled_from(["read", "write"])
ACCEPTED_VALUE = st.sampled_from(["read", "write", "admin", "none", "", None, 3])


@st.composite
def _scenario(
    draw: st.DrawFn,
) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
    names = draw(st.lists(st.sampled_from(NAMES), unique=True))
    split = draw(st.integers(min_value=0, max_value=len(names)))
    required = {name: draw(LEVEL) for name in names[:split]}
    optional = {name: draw(LEVEL) for name in names[split:]}
    accepted = draw(st.dictionaries(st.sampled_from(NAMES), ACCEPTED_VALUE))
    return required, optional, accepted


@pytest.mark.property("connector.github-token-within-accepted")
@given(scenario=_scenario())
def test_a_token_never_asks_for_more_than_the_level_or_the_installation(
    scenario: tuple[dict[str, Any], dict[str, Any], dict[str, Any]],
) -> None:
    required, optional, accepted = scenario
    permissions, short = token_permissions(required, optional, accepted)

    # Every required permission, exactly as the level names it.
    for name, level in required.items():
        assert permissions[name] == level

    # Nothing the level does not name, and nothing above read or write.
    assert set(permissions) <= set(required) | set(optional)
    assert set(permissions.values()) <= {"read", "write"}

    for name, wanted in optional.items():
        given_level = permissions.get(name)
        expected = min(permission_rank(wanted), permission_rank(accepted.get(name)))
        # An optional permission only where the installation accepted it,
        # at the lower of the two levels.
        assert permission_rank(given_level) == expected
        # `short` names it exactly when it got less than the level asked.
        if given_level == wanted:
            assert name not in short
        else:
            assert short[name] == given_level

    assert set(short) <= set(optional)
