"""Checking a grant against one installation of the GitHub App.

A token request checks the granted repositories against what the person
reaches now. It pages only the granted installation and stops once every
granted repository is found, so a large installation elsewhere, or the rest of
a large one, never stands between an agent and its token.
"""

from __future__ import annotations

import json
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest

from switch_core.providers.github import (
    INSTALLATION_PAGES,
    GitHubConnections,
    GitHubError,
    sso_hidden_organizations,
)


@pytest.fixture
def github(tmp_path) -> GitHubConnections:
    config = tmp_path / "github.json"
    config.write_text(
        json.dumps(
            {
                "client_id": "example-client",
                "client_secret": "SYNTHETIC-PLACEHOLDER",
                "slug": "example-app",
                "origin": "https://switch.example.com",
            }
        )
    )
    return GitHubConnections.from_file(str(config))


def _repo(repo_id: int) -> dict:
    return {
        "id": repo_id,
        "full_name": f"example-org/repo-{repo_id}",
        "permissions": {"push": True},
    }


def _serve(
    monkeypatch,
    installations: dict[int, int],
    suspended: frozenset[int] = frozenset(),
    sso: str | None = None,
) -> list[str]:
    """Answer `/user/installations`, and `/user/installations/{id}/repositories`
    for installations of the given sizes, numbering each one's repositories
    from id*100_000; anything else is a 404. Returns the repository URLs asked
    for."""
    asked: list[str] = []

    async def request(_client, method, url, **kwargs):
        parts = urlsplit(url)
        segments = parts.path.strip("/").split("/")
        if segments == ["user", "installations"]:
            return httpx.Response(
                200,
                headers={} if sso is None else {"X-GitHub-SSO": sso},
                json={
                    "installations": [
                        {
                            "id": i,
                            "account": {"login": "example-org"},
                            "suspended_at": "2026-10-01T00:00:00Z"
                            if i in suspended
                            else None,
                        }
                        for i in installations
                    ]
                },
            )
        asked.append(url)
        if segments[:2] != ["user", "installations"] or len(segments) != 4:
            return httpx.Response(404)
        installation_id = int(segments[2])
        if installation_id not in installations:
            return httpx.Response(404)
        page = int(parse_qs(parts.query)["page"][0])
        first = installation_id * 100_000 + (page - 1) * 100
        last = min(
            first + 100, installation_id * 100_000 + installations[installation_id]
        )
        return httpx.Response(
            200, json={"repositories": [_repo(i) for i in range(first, last)]}
        )

    monkeypatch.setattr(httpx.AsyncClient, "request", request)
    return asked


async def test_only_the_granted_installation_is_paged_and_paging_stops_early(
    github, monkeypatch
) -> None:
    asked = _serve(monkeypatch, {1: 5_000, 2: 3})
    wanted = 1 * 100_000 + 150

    reached = await github.installation_repositories("gho_user", 1, {wanted})

    assert [repo["id"] for repo in reached or []] == [wanted]
    assert len(asked) == 2
    assert all("/user/installations/1/" in url for url in asked)


async def test_an_installation_past_the_pickers_limit_still_answers(
    github, monkeypatch
) -> None:
    _serve(monkeypatch, {1: 2_500})
    wanted = 1 * 100_000 + 2_400

    reached = await github.installation_repositories("gho_user", 1, {wanted})

    assert [repo["id"] for repo in reached or []] == [wanted]


async def test_a_repository_not_in_the_installation_is_left_out(
    github, monkeypatch
) -> None:
    _serve(monkeypatch, {1: 3})

    reached = await github.installation_repositories("gho_user", 1, {100_000, 7})

    assert [repo["id"] for repo in reached or []] == [100_000]


async def test_an_installation_the_person_no_longer_reaches_is_none(
    github, monkeypatch
) -> None:
    _serve(monkeypatch, {1: 3})

    assert await github.installation_repositories("gho_user", 9, {900_000}) is None


async def test_a_suspended_installation_is_refused_with_its_reason(
    github, monkeypatch
) -> None:
    asked = _serve(monkeypatch, {1: 3}, suspended=frozenset({1}))

    with pytest.raises(GitHubError, match="example-org is suspended"):
        await github.installation_repositories("gho_user", 1, {100_000})
    assert asked == []


async def test_an_installation_beyond_the_cap_fails_loudly(github, monkeypatch) -> None:
    _serve(monkeypatch, {1: INSTALLATION_PAGES * 100 + 1})

    with pytest.raises(GitHubError, match="more than"):
        await github.installation_repositories("gho_user", 1, {7})


async def test_placing_grants_finds_them_past_the_pickers_limit_and_stops_early(
    github, monkeypatch
) -> None:
    asked = _serve(monkeypatch, {1: 2_500, 2: 3})
    wanted = {1 * 100_000 + 1_500}

    located = await github.locate("gho_user", wanted)

    assert {
        i.id: [repo["id"] for repo in i.repositories] for i in located.installations
    } == {1: [100_000 + 1_500], 2: []}
    # Installation 1 is paged to its 16th page of 25, and, every repository
    # found, installation 2 not at all.
    assert len(asked) == 16


async def test_placing_grants_passes_over_a_suspended_installation(
    github, monkeypatch
) -> None:
    asked = _serve(monkeypatch, {1: 3, 2: 3}, suspended=frozenset({1}))

    located = await github.locate("gho_user", {100_000, 200_000})

    assert [(i.id, i.suspended) for i in located.installations] == [
        (1, True),
        (2, False),
    ]
    assert all("/user/installations/2/" in url for url in asked)


async def test_the_listing_names_organizations_whose_sso_hid_installations(
    github, monkeypatch
) -> None:
    _serve(monkeypatch, {1: 2}, sso="partial-results; organizations=21955855,20582480")
    reach = await github.repositories("SYNTHETIC-USER-TOKEN")
    assert [i["id"] for i in reach.installations] == [1]
    assert reach.sso_hidden == [20582480, 21955855]


async def test_a_listing_without_the_header_hides_nothing(github, monkeypatch) -> None:
    _serve(monkeypatch, {1: 2})
    assert (await github.repositories("SYNTHETIC-USER-TOKEN")).sso_hidden == []


@pytest.mark.parametrize(
    ("header", "expected"),
    [
        (None, []),
        ("", []),
        ("partial-results; organizations=1,2", [1, 2]),
        ("partial-results; organizations=", []),
        ("required; url=https://github.com/orgs/example/sso?x=1", []),
    ],
)
def test_reading_the_sso_header(header, expected) -> None:
    assert sso_hidden_organizations(header) == expected
