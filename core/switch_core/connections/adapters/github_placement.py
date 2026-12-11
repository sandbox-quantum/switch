"""Where a GitHub grant is placed: what its owner chose, and what of it the
GitHub App in use reaches now.

A grant keeps every repository its owner chose (`chosen_resources`), by
GitHub's repository id, which is the same through any App. Its `resources`
are the placement: one installation of the App in use, and the chosen
repositories the owner reaches through it now, which is what a token
reaches. Placing again (after a reconnect, when a token is asked for, on a
check) moves the grant to the installation that reaches most of them, so a
grant follows its owner from one App to another and back, and a repository
the App stops reaching is kept, with why, until the owner drops it.

`place` decides; it reads nothing and writes nothing.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Literal

from switch_core.providers.github import (
    GitHubInstallationReach,
    GitHubLocated,
    repository_writable,
)

# Why a chosen repository is not reached now, each with its own fix.
MissingReason = Literal[
    # The App is installed on the repository's account, on selected
    # repositories, and this one is not selected: add it there.
    "not_in_installation",
    # The App has no installation the owner sees on the repository's
    # account: install it there.
    "app_not_installed",
    # The repository's organization hides its installation until the owner
    # authorizes its single sign-on: connect GitHub again and authorize it.
    "sso_hidden",
    # The App's installation on the repository's account is suspended.
    "suspended",
    # Reached, but through an installation on another account than the
    # grant's: one grant reaches one account's repositories.
    "other_account",
    # Reached, but the owner can no longer push to it, for a write grant.
    "not_writable",
    # GitHub no longer shows it to the owner (deleted, moved, or their own
    # access removed), though the App is installed on all of its account.
    "unreachable",
]

GrantState = Literal["ok", "partial", "no_access"]

NOTHING_PLACED: dict[str, Any] = {
    "installation_id": None,
    "repository_ids": [],
    "repository_names": [],
}


@dataclass(frozen=True)
class Placement:
    """A grant placed again: its `resources` (what a token reaches) and its
    `chosen_resources` (every repository chosen, and why each one missing
    is)."""

    resources: dict[str, Any]
    chosen: dict[str, Any]

    @property
    def state(self) -> GrantState:
        return grant_state(self.chosen)


def chosen_repositories(
    resources: dict[str, Any], chosen: dict[str, Any]
) -> list[dict[str, Any]]:
    """The repositories a grant's owner chose, each {id, name, owner_id,
    state, ...}. A grant made before Switch kept them has only its
    placement, so that is what was chosen."""
    repositories = chosen.get("repositories")
    if isinstance(repositories, list):
        return [dict(repo) for repo in repositories if isinstance(repo, dict)]
    ids = resources.get("repository_ids")
    names = resources.get("repository_names")
    if not isinstance(ids, list):
        return []
    # Names were kept sorted, not in id order, so they can't be matched to
    # ids: a legacy grant's names come with its first placement.
    only = names[0] if isinstance(names, list) and len(names) == len(ids) == 1 else None
    return [
        {
            "id": repository_id,
            "name": only if isinstance(only, str) else None,
            "owner_id": None,
            "state": "ok",
        }
        for repository_id in ids
        if type(repository_id) is int
    ]


def initial_chosen(visible: list[dict[str, Any]]) -> dict[str, Any]:
    """What a grant made now chose: the repositories just checked, all
    reached."""
    return {
        "repositories": [
            {
                "id": repo["id"],
                "name": repo["name"],
                "owner_id": repo.get("owner_id"),
                "state": "ok",
            }
            for repo in sorted(visible, key=lambda repo: repo["name"].lower())
        ]
    }


def grant_state(chosen: dict[str, Any]) -> GrantState:
    """ok where every chosen repository is reached, no_access where none
    is, partial in between. A grant that names no repositories (made before
    Switch kept them) is ok."""
    repositories = chosen.get("repositories")
    if not isinstance(repositories, list) or not repositories:
        return "ok"
    reached = sum(1 for repo in repositories if repo.get("state") == "ok")
    if reached == len(repositories):
        return "ok"
    return "partial" if reached else "no_access"


def missing_repositories(chosen: dict[str, Any]) -> list[dict[str, Any]]:
    repositories = chosen.get("repositories")
    if not isinstance(repositories, list):
        return []
    return [repo for repo in repositories if repo.get("state") == "missing"]


def _owner_login(name: str | None) -> str | None:
    if not isinstance(name, str) or "/" not in name:
        return None
    return name.split("/", 1)[0].lower()


def _owners_installation(
    repo: dict[str, Any], installations: list[GitHubInstallationReach]
) -> GitHubInstallationReach | None:
    """The installation on the account `repo` belongs to, by its id where
    known, else by its login."""
    owner_id = repo.get("owner_id")
    login = _owner_login(repo.get("name"))
    for installation in installations:
        if owner_id is not None and installation.account_id == owner_id:
            return installation
        if owner_id is None and login == installation.account.lower():
            return installation
    return None


def place(
    chosen: list[dict[str, Any]],
    *,
    previous_installation: int | None,
    write: bool,
    located: GitHubLocated,
    app_slug: str | None,
) -> Placement:
    """Place the chosen repositories: in the installation that reaches the
    most of them (for a write grant, that the owner can push to), keeping
    to the previous one on a tie, then the lowest id. Each one that
    installation does not reach is kept, missing, with why."""
    usable = [i for i in located.installations if not i.suspended]
    found: dict[int, tuple[GitHubInstallationReach, dict[str, Any]]] = {
        repo["id"]: (installation, repo)
        for installation in usable
        for repo in installation.repositories
    }

    def placeable(installation: GitHubInstallationReach) -> list[int]:
        return [
            repo["id"]
            for repo in installation.repositories
            if not write or repository_writable(repo)
        ]

    wanted = {repo["id"] for repo in chosen}
    home = max(
        (i for i in usable if wanted & set(placeable(i))),
        key=lambda i: (
            len(wanted & set(placeable(i))),
            i.id == previous_installation,
            -i.id,
        ),
        default=None,
    )
    placed = set() if home is None else wanted & set(placeable(home))
    repositories: list[dict[str, Any]] = []
    for repo in chosen:
        reached = found.get(repo["id"])
        name = repo.get("name") if reached is None else reached[1]["name"]
        owner_id = repo.get("owner_id") if reached is None else reached[1]["owner_id"]
        entry: dict[str, Any] = {"id": repo["id"], "name": name, "owner_id": owner_id}
        if repo["id"] in placed:
            repositories.append({**entry, "state": "ok"})
            continue
        reason: MissingReason
        fix_url: str | None = None
        owners = _owners_installation(entry, located.installations)
        if reached is not None and write and not repository_writable(reached[1]):
            reason = "not_writable"
        elif reached is not None:
            reason = "other_account"
        elif owner_id is not None and owner_id in located.sso_hidden:
            reason = "sso_hidden"
        elif owners is not None and owners.suspended:
            reason, fix_url = "suspended", owners.html_url
        elif owners is not None and not owners.all_repositories:
            reason, fix_url = "not_in_installation", owners.html_url
        elif owners is not None:
            reason = "unreachable"
        else:
            reason = "app_not_installed"
            if app_slug is not None:
                fix_url = f"https://github.com/apps/{app_slug}/installations/new"
        repositories.append(
            {**entry, "state": "missing", "reason": reason, "fix_url": fix_url}
        )
    names = {repo["id"]: repo["name"] for repo in repositories if repo["id"] in placed}
    resources = (
        dict(NOTHING_PLACED)
        if home is None
        else {
            "installation_id": home.id,
            "repository_ids": sorted(placed),
            "repository_names": sorted(n for n in names.values() if isinstance(n, str)),
        }
    )
    return Placement(resources=resources, chosen={"repositories": repositories})
