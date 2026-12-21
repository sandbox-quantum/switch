"""Property tests for `connector.github-grant-reach-sound`
(`switch_core.connections.adapters.github_placement`).

Generates arbitrary chosen repository sets and GitHub installation topologies
(multiple accounts, suspended installations, SSO-hidden orgs, read/write
permissions, and previous installations) and checks every placement invariant.
"""

from __future__ import annotations

from typing import Any

import pytest
from hypothesis import given
from hypothesis import strategies as st

from switch_core.connections.adapters.github_placement import (
    NOTHING_PLACED,
    grant_state,
    missing_repositories,
    place,
)
from switch_core.providers.github import (
    GitHubInstallationReach,
    GitHubLocated,
    repository_writable,
)

VALID_REASONS = frozenset(
    {
        "not_in_installation",
        "app_not_installed",
        "sso_hidden",
        "suspended",
        "other_account",
        "not_writable",
        "unreachable",
    }
)

REPO_IDS = st.integers(min_value=1, max_value=12)
ACCOUNT_IDS = st.integers(min_value=100, max_value=103)


@st.composite
def _placement_scenario(
    draw: st.DrawFn,
) -> tuple[list[dict[str, Any]], GitHubLocated, int | None, bool]:
    chosen_ids = draw(st.lists(REPO_IDS, min_size=1, max_size=6, unique=True))
    chosen: list[dict[str, Any]] = []
    repo_owners: dict[int, int] = {}
    for rid in chosen_ids:
        owner_id = draw(ACCOUNT_IDS)
        repo_owners[rid] = owner_id
        chosen.append(
            {
                "id": rid,
                "name": f"acct-{owner_id}/repo-{rid}",
                "owner_id": owner_id,
                "state": "ok",
            }
        )

    inst_count = draw(st.integers(min_value=0, max_value=4))
    installations: list[GitHubInstallationReach] = []
    # Each repo appears in at most one usable installation in GitHub's model,
    # since a repo belongs to one owner account and an App has at most one
    # installation per account.
    used_accounts = draw(
        st.lists(ACCOUNT_IDS, min_size=inst_count, max_size=inst_count, unique=True)
    )
    for idx, acct_id in enumerate(used_accounts, start=1):
        inst_id = draw(st.integers(min_value=idx * 10, max_value=idx * 10 + 9))
        suspended = draw(st.booleans())
        all_repos = draw(st.booleans())
        # Candidate repos owned by this account (chosen or extra unchosen ones).
        acct_repo_ids = [rid for rid, oid in repo_owners.items() if oid == acct_id]
        extra_ids = draw(
            st.lists(st.integers(min_value=20, max_value=25), max_size=2, unique=True)
        )
        visible_ids = draw(
            st.lists(
                st.sampled_from([*acct_repo_ids, *extra_ids]),
                unique=True,
            )
            if (acct_repo_ids or extra_ids)
            else st.just([])
        )
        repos = []
        for rid in visible_ids:
            can_push = draw(st.booleans())
            repos.append(
                {
                    "id": rid,
                    "name": f"acct-{acct_id}/repo-{rid}",
                    "owner_id": acct_id,
                    "permissions": {"push": can_push, "pull": True},
                }
            )
        installations.append(
            GitHubInstallationReach(
                id=inst_id,
                account=f"acct-{acct_id}",
                account_id=acct_id,
                all_repositories=all_repos,
                suspended=suspended,
                html_url=f"https://github.com/settings/installations/{inst_id}",
                repositories=repos,
            )
        )

    sso_hidden = draw(st.lists(ACCOUNT_IDS, max_size=2, unique=True))
    located = GitHubLocated(installations=installations, sso_hidden=sso_hidden)
    prev_candidates: list[int | None] = [None, *[i.id for i in installations], 999]
    previous = draw(st.sampled_from(prev_candidates))
    write = draw(st.booleans())
    app_slug = draw(st.sampled_from(["switch-test", None]))
    return chosen, located, previous, write, app_slug


def _expected_missing_reason(
    repo: dict[str, Any],
    located: GitHubLocated,
    *,
    write: bool,
    app_slug: str | None,
) -> tuple[str, str | None]:
    found: dict[int, tuple[GitHubInstallationReach, dict[str, Any]]] = {}
    for inst in located.installations:
        if inst.suspended:
            continue
        for inst_repo in inst.repositories:
            found.setdefault(inst_repo["id"], (inst, inst_repo))

    reached = found.get(repo["id"])
    owner_id = repo.get("owner_id") if reached is None else reached[1]["owner_id"]
    owners = next(
        (
            inst
            for inst in located.installations
            if owner_id is not None and inst.account_id == owner_id
        ),
        None,
    )
    if reached is not None and write and not repository_writable(reached[1]):
        return "not_writable", None
    if reached is not None:
        return "other_account", None
    if owner_id is not None and owner_id in located.sso_hidden:
        return "sso_hidden", None
    if owners is not None and owners.suspended:
        return "suspended", owners.html_url
    if owners is not None and not owners.all_repositories:
        return "not_in_installation", owners.html_url
    if owners is not None:
        return "unreachable", None
    fix_url = (
        f"https://github.com/apps/{app_slug}/installations/new"
        if app_slug is not None
        else None
    )
    return "app_not_installed", fix_url


@pytest.mark.property("connector.github-grant-reach-sound")
@given(scenario=_placement_scenario())
def test_github_placement_is_sound_maximal_and_lossless(
    scenario: tuple[list[dict[str, Any]], GitHubLocated, int | None, bool, str | None],
) -> None:
    """`place` only places chosen, reachable, non-suspended (and writable for
    write grants) repositories from one optimal installation, preserves all
    chosen repositories, and is idempotent."""
    chosen, located, previous, write, app_slug = scenario
    result = place(
        chosen,
        previous_installation=previous,
        write=write,
        located=located,
        app_slug=app_slug,
    )

    wanted_ids = [r["id"] for r in chosen]
    wanted_set = set(wanted_ids)
    placed_ids = result.resources["repository_ids"]
    placed_set = set(placed_ids)
    inst_id = result.resources["installation_id"]

    # 1. No chosen repository is ever silently dropped; order is preserved.
    out_repos = result.chosen["repositories"]
    assert [r["id"] for r in out_repos] == wanted_ids
    assert placed_set <= wanted_set
    assert placed_ids == sorted(placed_set)

    # 2. Every chosen repo is partitioned into "ok" (exactly placed) or
    #    "missing" (with a valid reason).
    ok_ids = {r["id"] for r in out_repos if r["state"] == "ok"}
    missing = missing_repositories(result.chosen)
    missing_ids = {r["id"] for r in missing}
    assert ok_ids == placed_set
    assert missing_ids == wanted_set - placed_set
    assert all(r["reason"] in VALID_REASONS for r in missing)
    chosen_by_id = {r["id"]: r for r in chosen}
    for repo in missing:
        expected_reason, expected_fix_url = _expected_missing_reason(
            chosen_by_id[repo["id"]], located, write=write, app_slug=app_slug
        )
        assert (repo["reason"], repo.get("fix_url")) == (
            expected_reason,
            expected_fix_url,
        )

    # 3. Grant state agrees with placed count and NOTHING_PLACED.
    assert result.state == grant_state(result.chosen)
    if not placed_set:
        assert result.state == "no_access"
        assert result.resources == NOTHING_PLACED
    elif placed_set == wanted_set:
        assert result.state == "ok"
    else:
        assert result.state == "partial"

    # 4. Placed repositories come from one non-suspended installation and
    #    respect write permissions.
    by_id = {i.id: i for i in located.installations}
    usable = [i for i in located.installations if not i.suspended]

    def placeable_set(inst: GitHubInstallationReach) -> set[int]:
        return {
            r["id"]
            for r in inst.repositories
            if r["id"] in wanted_set and (not write or repository_writable(r))
        }

    best_count = max((len(placeable_set(i)) for i in usable), default=0)
    if best_count == 0:
        assert inst_id is None
        assert placed_set == set()
    else:
        assert inst_id is not None
        home = by_id[inst_id]
        assert not home.suspended
        assert placed_set == placeable_set(home)
        assert len(placed_set) == best_count
        # Tie-breaking: if previous_installation achieves best_count, it wins.
        prev_inst = by_id.get(previous) if previous is not None else None
        if (
            prev_inst is not None
            and not prev_inst.suspended
            and len(placeable_set(prev_inst)) == best_count
        ):
            assert inst_id == previous

    # 5. Re-placing the output against the same GitHub view is idempotent.
    again = place(
        out_repos,
        previous_installation=inst_id,
        write=write,
        located=located,
        app_slug=app_slug,
    )
    assert again.resources == result.resources
    assert again.state == result.state
