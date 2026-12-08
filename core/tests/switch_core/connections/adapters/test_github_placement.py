"""Where a GitHub grant is placed: the installation that reaches most of
what its owner chose, and why each repository it doesn't reach is missing."""

from switch_core.connections.adapters.github_placement import (
    chosen_repositories,
    grant_state,
    place,
)
from switch_core.providers.github import GitHubInstallationReach, GitHubLocated

ACME = 100
BOB = 200


def _repo(id_: int, name: str, owner_id: int, push: bool = True) -> dict:
    return {
        "id": id_,
        "name": name,
        "owner_id": owner_id,
        "permissions": {"push": push},
    }


def _installation(
    id_: int,
    account: str,
    account_id: int,
    repositories: list[dict],
    *,
    all_repositories: bool = False,
    suspended: bool = False,
) -> GitHubInstallationReach:
    return GitHubInstallationReach(
        id=id_,
        account=account,
        account_id=account_id,
        all_repositories=all_repositories,
        suspended=suspended,
        html_url=f"https://github.com/organizations/{account}/settings/installations/{id_}",
        repositories=repositories,
    )


def _chosen(*repos: dict) -> list[dict]:
    return [
        {"id": r["id"], "name": r["name"], "owner_id": r["owner_id"], "state": "ok"}
        for r in repos
    ]


APP = _repo(1, "acme/app", ACME)
API = _repo(2, "acme/api", ACME)
TOOL = _repo(3, "bob/tool", BOB)


def _reasons(placement) -> dict[str, tuple[str | None, str | None]]:
    return {
        repo["name"]: (repo.get("reason"), repo.get("fix_url"))
        for repo in placement.chosen["repositories"]
        if repo["state"] == "missing"
    }


def test_the_installation_reaching_most_is_home_and_the_rest_say_why():
    located = GitHubLocated(
        installations=[
            _installation(10, "acme", ACME, [APP]),
            _installation(20, "bob", BOB, [TOOL]),
        ],
        sso_hidden=[],
    )
    placement = place(
        _chosen(APP, API, TOOL),
        previous_installation=None,
        write=True,
        located=located,
        app_slug="switch-app",
    )
    # A tie of one each: the lowest id.
    assert placement.resources == {
        "installation_id": 10,
        "repository_ids": [1],
        "repository_names": ["acme/app"],
    }
    assert placement.state == "partial"
    assert _reasons(placement) == {
        "acme/api": (
            "not_in_installation",
            "https://github.com/organizations/acme/settings/installations/10",
        ),
        "bob/tool": ("other_account", None),
    }


def test_a_tie_keeps_the_previous_installation():
    located = GitHubLocated(
        installations=[
            _installation(10, "acme", ACME, [APP]),
            _installation(20, "bob", BOB, [TOOL]),
        ],
        sso_hidden=[],
    )
    placement = place(
        _chosen(APP, TOOL),
        previous_installation=20,
        write=False,
        located=located,
        app_slug=None,
    )
    assert placement.resources["installation_id"] == 20


def test_a_write_grant_is_placed_where_its_owner_can_push():
    read_only = _repo(1, "acme/app", ACME, push=False)
    located = GitHubLocated(
        installations=[_installation(10, "acme", ACME, [read_only])], sso_hidden=[]
    )
    write = place(
        _chosen(APP),
        previous_installation=10,
        write=True,
        located=located,
        app_slug=None,
    )
    read = place(
        _chosen(APP),
        previous_installation=10,
        write=False,
        located=located,
        app_slug=None,
    )
    assert write.state == "no_access"
    assert _reasons(write) == {"acme/app": ("not_writable", None)}
    assert read.state == "ok"


def test_an_account_without_the_app_suspended_or_hidden_by_sso():
    located = GitHubLocated(
        installations=[_installation(10, "acme", ACME, [], suspended=True)],
        sso_hidden=[BOB],
    )
    placement = place(
        _chosen(APP, TOOL, _repo(4, "carol/lib", 300)),
        previous_installation=10,
        write=False,
        located=located,
        app_slug="switch-app",
    )
    assert placement.resources["installation_id"] is None
    assert placement.state == "no_access"
    assert _reasons(placement) == {
        "acme/app": (
            "suspended",
            "https://github.com/organizations/acme/settings/installations/10",
        ),
        "bob/tool": ("sso_hidden", None),
        "carol/lib": (
            "app_not_installed",
            "https://github.com/apps/switch-app/installations/new",
        ),
    }


def test_one_gone_from_an_account_the_app_has_all_of_is_unreachable():
    located = GitHubLocated(
        installations=[_installation(10, "acme", ACME, [APP], all_repositories=True)],
        sso_hidden=[],
    )
    placement = place(
        _chosen(APP, API),
        previous_installation=10,
        write=False,
        located=located,
        app_slug=None,
    )
    assert _reasons(placement) == {"acme/api": ("unreachable", None)}


def test_a_grant_made_before_choices_were_kept_chose_its_placement():
    legacy = chosen_repositories(
        {
            "installation_id": 10,
            "repository_ids": [1, 2],
            "repository_names": ["a", "b"],
        },
        {},
    )
    assert [(r["id"], r["name"], r["state"]) for r in legacy] == [
        (1, None, "ok"),
        (2, None, "ok"),
    ]
    assert grant_state({}) == "ok"
