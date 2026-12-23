"""A GitHub grant when its owner signs in again: through another App (an
organization saves its own, replaces it, or removes it), or the same one. The
grant names an installation of the App it was made through; it moves to the
installation of the App signed in through that reaches the same
repositories. One no installation reaches is kept as it was, never removed,
and the owner is told."""

import json
import time
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import update

from switch_core.connections.adapters import ConnectionSecret
from switch_core.connections.adapters.github import GitHubAdapter
from switch_core.connections.broker import Principal, ServiceBroker, ServiceError
from switch_core.connections.loader import CATALOG
from switch_core.db.models import Agent, ServiceGrant
from switch_core.db.stores.service_connection_store import ServiceConnectionStore
from switch_core.db.stores.workspace_service_store import WorkspaceServiceStore
from switch_core.providers.github import (
    GitHubConnections,
    GitHubError,
    GitHubInstallationReach,
    GitHubLocated,
)
from switch_core.providers.github_installation import (
    AppPermissions,
    InstallationPermissions,
)
from tests.conftest import TEST_KEYRING
from tests.switch_core.connections.test_broker import _issue, _user
from tests.switch_core.gateway.agent_route_harness import add_agent

STORE = ServiceConnectionStore()
PROJECT = {"id": 789, "name": "acme/project", "permissions": {"push": True}}
OTHER = {"id": 790, "name": "acme/other", "permissions": {"push": True}}


def _app(
    tmp_path, client_id: str, installations: dict[int, list[dict]], *, fails=False
):
    """An App whose sign-in sees `installations`: id → its repositories."""
    path = tmp_path / f"{client_id}.json"
    path.write_text(
        json.dumps(
            {
                "client_id": client_id,
                "client_secret": "S",
                "slug": client_id,
                "origin": "https://switch.example.com",
            }
        )
    )
    app = GitHubConnections.from_file(str(path))

    async def installation_repositories(token, installation_id, wanted):
        repos = installations.get(installation_id)
        return None if repos is None else [r for r in repos if r["id"] in wanted]

    async def locate(token, wanted):
        if fails:
            raise GitHubError("GitHub is down.")
        return GitHubLocated(
            installations=[
                GitHubInstallationReach(
                    id=i,
                    account="acme",
                    account_id=None,
                    all_repositories=False,
                    suspended=False,
                    html_url=f"https://github.com/organizations/acme/settings/installations/{i}",
                    repositories=[
                        {**r, "owner_id": None} for r in repos if r["id"] in wanted
                    ],
                )
                for i, repos in installations.items()
            ],
            sso_hidden=[],
        )

    app.installation_repositories = installation_repositories
    app.locate = locate
    return app


def _adapter(app) -> GitHubAdapter:
    signer = AsyncMock()
    signer.mint = AsyncMock(
        return_value=type(
            "T",
            (),
            {"token": "ghs_x", "expires_at": datetime.now(UTC) + timedelta(minutes=59)},
        )()
    )
    signer.installation = AsyncMock(
        return_value=InstallationPermissions(
            permissions={"contents": "write", "pull_requests": "write"},
            account="org",
            html_url=None,
        )
    )
    signer.app = AsyncMock(
        return_value=AppPermissions(
            permissions={"contents": "write", "pull_requests": "write"},
            owner="org",
            settings_url=None,
        )
    )
    return GitHubAdapter(CATALOG["github"].definition, app, signer, read_only=False)


async def _world(session_factory, adapter):
    broker = ServiceBroker(
        session_factory=session_factory,
        keyring=TEST_KEYRING,
        catalog=CATALOG,
        adapters={"github": adapter},
        organization_apps=None,
        disabled={},
        store=STORE,
        token_retention=timedelta(days=30),
        workspace_services=WorkspaceServiceStore(),
        workspace_gate=False,
        public_url=None,
        allow_non_expiring_keys=False,
    )
    async with session_factory() as session:
        owner = await _user(session, "max")
        agent = await add_agent(session, name="builder", owner_id=owner.id)
        await session.commit()
    return broker, owner, agent


async def _connect(broker, session_factory, owner, client_id, token, account="1001"):
    secret = ConnectionSecret(
        {
            "access_token": token,
            "expires_at": time.time() + 3600,
            "refresh_token": "ghr_1",
            "refresh_expires_at": time.time() + 86400,
        }
    )
    async with session_factory() as session:
        return await broker.connect(
            session,
            user_id=owner.id,
            service="github",
            consent="write",
            granted_scopes=[],
            account_id=account,
            external_identity="max-gh",
            secret=secret,
            oauth_client_id=client_id,
            method="oauth",
            choices={},
        )


async def _grant(
    broker, session_factory, owner, agent, installation_id, repository_ids
):
    async with session_factory() as session:
        row = await session.get(Agent, agent.id)
        grant, _ = await broker.set_grant(
            session,
            agent=row,
            actor_id=owner.id,
            service="github",
            access="write",
            tool_mode=None,
            tools=None,
            resources={
                "installation_id": installation_id,
                "repository_ids": repository_ids,
            },
        )
        return grant


async def _grants(session_factory, agent):
    async with session_factory() as session:
        return await STORE.list_grants(session, agent.id)


async def test_a_grant_names_its_repositories(session_factory, tmp_path):
    switch = _adapter(_app(tmp_path, "switch", {456: [PROJECT, OTHER]}))
    broker, owner, agent = await _world(session_factory, switch)
    await _connect(broker, session_factory, owner, "switch", "ghu_1")
    await _grant(broker, session_factory, owner, agent, 456, [790, 789])

    (grant,) = await _grants(session_factory, agent)
    assert grant.resources["repository_names"] == ["acme/other", "acme/project"]
    async with session_factory() as session:
        row = await session.get(Agent, agent.id)
        (read,) = await broker.grants_for(session, row, Principal.agent_key())
    assert read["resources"]["repository_names"] == ["acme/other", "acme/project"]
    issued = await _issue(broker, session_factory, agent.id)
    assert issued.resources["repository_names"] == ["acme/other", "acme/project"]


async def test_a_grant_moves_to_the_organizations_app(session_factory, tmp_path):
    broker, owner, agent = await _world(
        session_factory, _adapter(_app(tmp_path, "switch", {456: [PROJECT]}))
    )
    await _connect(broker, session_factory, owner, "switch", "ghu_1")
    before = await _grant(broker, session_factory, owner, agent, 456, [789])
    assert await _issue(broker, session_factory, agent.id)

    broker.replace_adapter("github", _adapter(_app(tmp_path, "org", {999: [PROJECT]})))
    warning = await _connect(broker, session_factory, owner, "org", "ghu_2")

    (grant,) = await _grants(session_factory, agent)
    assert grant.resources == {
        "installation_id": 999,
        "repository_ids": [789],
        "repository_names": ["acme/project"],
    }
    assert grant.revision != before.revision
    assert warning is None or "Grant GitHub again" not in warning
    assert await _issue(broker, session_factory, agent.id)


async def test_a_grant_moves_back_when_the_organization_removes_its_app(
    session_factory, tmp_path
):
    broker, owner, agent = await _world(
        session_factory, _adapter(_app(tmp_path, "org", {999: [PROJECT]}))
    )
    await _connect(broker, session_factory, owner, "org", "ghu_1")
    await _grant(broker, session_factory, owner, agent, 999, [789])

    broker.replace_adapter(
        "github", _adapter(_app(tmp_path, "switch", {456: [PROJECT]}))
    )
    warning = await _connect(broker, session_factory, owner, "switch", "ghu_2")

    (grant,) = await _grants(session_factory, agent)
    assert grant.resources["installation_id"] == 456
    assert await _issue(broker, session_factory, agent.id)
    # The removed App can't revoke its own sign-in: the person is told why.
    assert warning is not None
    assert (
        "Switch no longer uses the GitHub app this sign-in was made through"
    ) in warning
    assert "could not revoke the old sign-in" not in warning


async def test_a_grant_the_new_app_reaches_in_part_keeps_the_rest_missing(
    session_factory, tmp_path
):
    broker, owner, agent = await _world(
        session_factory, _adapter(_app(tmp_path, "switch", {456: [PROJECT, OTHER]}))
    )
    await _connect(broker, session_factory, owner, "switch", "ghu_1")
    await _grant(broker, session_factory, owner, agent, 456, [789, 790])

    # The organization's App is installed on only one of the two.
    broker.replace_adapter("github", _adapter(_app(tmp_path, "org", {999: [PROJECT]})))
    warning = await _connect(broker, session_factory, owner, "org", "ghu_2")

    (grant,) = await _grants(session_factory, agent)
    assert grant.resources == {
        "installation_id": 999,
        "repository_ids": [789],
        "repository_names": ["acme/project"],
    }
    other = next(
        repo for repo in grant.chosen_resources["repositories"] if repo["id"] == 790
    )
    assert (other["state"], other["reason"]) == ("missing", "not_in_installation")
    assert other["fix_url"].endswith("/installations/999")
    assert warning is not None
    assert (
        "These agents no longer reach every GitHub repository they were granted: "
        "builder (1 of 2). Their grants are kept"
    ) in warning
    # A token reaches what is placed.
    assert (await _issue(broker, session_factory, agent.id)).resources[
        "repository_ids"
    ] == [789]


async def test_a_grant_the_new_app_reaches_none_of_is_kept_without_access(
    session_factory, tmp_path
):
    broker, owner, agent = await _world(
        session_factory, _adapter(_app(tmp_path, "switch", {456: [PROJECT]}))
    )
    await _connect(broker, session_factory, owner, "switch", "ghu_1")
    await _grant(broker, session_factory, owner, agent, 456, [789])

    broker.replace_adapter("github", _adapter(_app(tmp_path, "org", {})))
    warning = await _connect(broker, session_factory, owner, "org", "ghu_2")

    (grant,) = await _grants(session_factory, agent)
    assert grant.resources["installation_id"] is None
    (repo,) = grant.chosen_resources["repositories"]
    assert (repo["name"], repo["reason"]) == ("acme/project", "app_not_installed")
    assert repo["fix_url"] == "https://github.com/apps/org/installations/new"
    assert warning is not None and "builder (0 of 1)" in warning
    with pytest.raises(ServiceError) as refused:
        await _issue(broker, session_factory, agent.id)
    assert refused.value.code == "grant_no_access"
    assert "acme/project" in refused.value.message


async def test_a_kept_grant_moves_once_the_app_reaches_its_repositories(
    session_factory, tmp_path
):
    broker, owner, agent = await _world(
        session_factory, _adapter(_app(tmp_path, "switch", {456: [PROJECT, OTHER]}))
    )
    await _connect(broker, session_factory, owner, "switch", "ghu_1")
    await _grant(broker, session_factory, owner, agent, 456, [789, 790])
    broker.replace_adapter("github", _adapter(_app(tmp_path, "org", {999: [PROJECT]})))
    await _connect(broker, session_factory, owner, "org", "ghu_2")

    # Someone adds the other repository to the organization's App on GitHub.
    broker.replace_adapter(
        "github", _adapter(_app(tmp_path, "org", {999: [PROJECT, OTHER]}))
    )
    warning = await _connect(broker, session_factory, owner, "org", "ghu_3")

    (grant,) = await _grants(session_factory, agent)
    assert grant.resources["installation_id"] == 999
    assert grant.resources["repository_ids"] == [789, 790]
    assert warning is None or "no longer reach" not in warning
    assert await _issue(broker, session_factory, agent.id)


async def test_a_repository_added_back_comes_back_when_a_token_is_asked_for(
    session_factory, tmp_path
):
    broker, owner, agent = await _world(
        session_factory, _adapter(_app(tmp_path, "switch", {456: [PROJECT, OTHER]}))
    )
    await _connect(broker, session_factory, owner, "switch", "ghu_1")
    await _grant(broker, session_factory, owner, agent, 456, [789, 790])
    broker.replace_adapter("github", _adapter(_app(tmp_path, "org", {999: [PROJECT]})))
    await _connect(broker, session_factory, owner, "org", "ghu_2")
    broker.replace_adapter(
        "github", _adapter(_app(tmp_path, "org", {999: [PROJECT, OTHER]}))
    )
    # Long enough since the last look.
    async with session_factory() as session:
        await session.execute(
            update(ServiceGrant).values(
                reach_checked_at=datetime.now(UTC) - timedelta(minutes=5)
            )
        )
        await session.commit()

    issued = await _issue(broker, session_factory, agent.id)

    assert issued.resources["repository_ids"] == [789, 790]
    (grant,) = await _grants(session_factory, agent)
    assert all(repo["state"] == "ok" for repo in grant.chosen_resources["repositories"])


async def test_a_repository_taken_off_the_app_is_marked_when_a_token_is_asked_for(
    session_factory, tmp_path
):
    broker, owner, agent = await _world(
        session_factory, _adapter(_app(tmp_path, "switch", {456: [PROJECT, OTHER]}))
    )
    await _connect(broker, session_factory, owner, "switch", "ghu_1")
    await _grant(broker, session_factory, owner, agent, 456, [789, 790])

    broker.replace_adapter(
        "github", _adapter(_app(tmp_path, "switch", {456: [PROJECT]}))
    )
    issued = await _issue(broker, session_factory, agent.id)

    assert issued.resources["repository_ids"] == [789]
    # The token says what it is short of, so the session can say why.
    assert issued.missing_repositories == [
        {"name": "acme/other", "reason": "not_in_installation"}
    ]
    (grant,) = await _grants(session_factory, agent)
    assert grant.resources["repository_ids"] == [789]
    missing = [
        repo["name"]
        for repo in grant.chosen_resources["repositories"]
        if repo["state"] == "missing"
    ]
    assert missing == ["acme/other"]


async def test_dropping_a_missing_repository_forgets_it(session_factory, tmp_path):
    broker, owner, agent = await _world(
        session_factory, _adapter(_app(tmp_path, "switch", {456: [PROJECT, OTHER]}))
    )
    await _connect(broker, session_factory, owner, "switch", "ghu_1")
    await _grant(broker, session_factory, owner, agent, 456, [789, 790])
    broker.replace_adapter("github", _adapter(_app(tmp_path, "org", {999: [PROJECT]})))
    await _connect(broker, session_factory, owner, "org", "ghu_2")
    (before,) = await _grants(session_factory, agent)

    async with session_factory() as session:
        with pytest.raises(ServiceError):
            await broker.drop_repositories(session, before, {789}, owner.id)
    async with session_factory() as session:
        dropped = await broker.drop_repositories(session, before, {790}, owner.id)

    assert [repo["id"] for repo in dropped.chosen_resources["repositories"]] == [789]
    assert dropped.revision == before.revision


async def test_a_kept_grant_moves_back_when_the_old_app_returns(
    session_factory, tmp_path
):
    broker, owner, agent = await _world(
        session_factory, _adapter(_app(tmp_path, "switch", {456: [PROJECT, OTHER]}))
    )
    await _connect(broker, session_factory, owner, "switch", "ghu_1")
    await _grant(broker, session_factory, owner, agent, 456, [789, 790])
    broker.replace_adapter("github", _adapter(_app(tmp_path, "org", {999: [PROJECT]})))
    await _connect(broker, session_factory, owner, "org", "ghu_2")

    broker.replace_adapter(
        "github", _adapter(_app(tmp_path, "switch", {456: [PROJECT, OTHER]}))
    )
    await _connect(broker, session_factory, owner, "switch", "ghu_3")

    (grant,) = await _grants(session_factory, agent)
    assert grant.resources["installation_id"] == 456
    assert grant.resources["repository_ids"] == [789, 790]
    assert await _issue(broker, session_factory, agent.id)


async def test_grants_stay_when_the_new_app_cannot_be_asked(session_factory, tmp_path):
    broker, owner, agent = await _world(
        session_factory, _adapter(_app(tmp_path, "switch", {456: [PROJECT]}))
    )
    await _connect(broker, session_factory, owner, "switch", "ghu_1")
    before = await _grant(broker, session_factory, owner, agent, 456, [789])

    broker.replace_adapter(
        "github", _adapter(_app(tmp_path, "org", {999: [PROJECT]}, fails=True))
    )
    warning = await _connect(broker, session_factory, owner, "org", "ghu_2")

    (grant,) = await _grants(session_factory, agent)
    assert grant.resources == before.resources
    assert warning is not None
    assert (
        "GitHub could not list the repositories the app you connected through "
        "reaches. These agents' grants were kept as they were, and give no "
        "GitHub access until you connect GitHub again: builder."
    ) in warning


async def test_signing_in_again_through_the_same_app_when_github_fails_says_nothing(
    session_factory, tmp_path
):
    broker, owner, agent = await _world(
        session_factory, _adapter(_app(tmp_path, "switch", {456: [PROJECT]}))
    )
    await _connect(broker, session_factory, owner, "switch", "ghu_1")
    before = await _grant(broker, session_factory, owner, agent, 456, [789])

    broker.replace_adapter(
        "github", _adapter(_app(tmp_path, "switch", {456: [PROJECT]}, fails=True))
    )
    warning = await _connect(broker, session_factory, owner, "switch", "ghu_2")

    (grant,) = await _grants(session_factory, agent)
    assert grant.revision == before.revision
    assert warning is None or "no GitHub access" not in warning


async def test_signing_in_again_through_the_same_app_leaves_grants_alone(
    session_factory, tmp_path
):
    broker, owner, agent = await _world(
        session_factory, _adapter(_app(tmp_path, "switch", {456: [PROJECT]}))
    )
    await _connect(broker, session_factory, owner, "switch", "ghu_1")
    before = await _grant(broker, session_factory, owner, agent, 456, [789])
    await _connect(broker, session_factory, owner, "switch", "ghu_2")

    (grant,) = await _grants(session_factory, agent)
    assert grant.resources["installation_id"] == 456
    assert grant.revision == before.revision


async def test_checking_again_brings_back_a_repository_added_on_github(
    session_factory, tmp_path
):
    broker, owner, agent = await _world(
        session_factory, _adapter(_app(tmp_path, "switch", {456: [PROJECT, OTHER]}))
    )
    await _connect(broker, session_factory, owner, "switch", "ghu_1")
    await _grant(broker, session_factory, owner, agent, 456, [789, 790])
    broker.replace_adapter(
        "github", _adapter(_app(tmp_path, "switch", {456: [PROJECT]}))
    )
    await _issue(broker, session_factory, agent.id)
    (short,) = await _grants(session_factory, agent)
    broker.replace_adapter(
        "github", _adapter(_app(tmp_path, "switch", {456: [PROJECT, OTHER]}))
    )

    async with session_factory() as session:
        checked = await broker.place_grant(
            session, short.id, actor_id=owner.id, trigger="check"
        )

    assert checked.resources["repository_ids"] == [789, 790]
    assert all(r["state"] == "ok" for r in checked.chosen_resources["repositories"])
    assert checked.revision != short.revision


async def test_the_sweep_checks_only_grants_short_of_repositories_and_not_lately(
    session_factory, tmp_path
):
    broker, owner, agent = await _world(
        session_factory, _adapter(_app(tmp_path, "switch", {456: [PROJECT, OTHER]}))
    )
    await _connect(broker, session_factory, owner, "switch", "ghu_1")
    await _grant(broker, session_factory, owner, agent, 456, [789, 790])
    broker.replace_adapter(
        "github", _adapter(_app(tmp_path, "switch", {456: [PROJECT]}))
    )
    await _issue(broker, session_factory, agent.id)
    broker.replace_adapter(
        "github", _adapter(_app(tmp_path, "switch", {456: [PROJECT, OTHER]}))
    )

    # Checked just now: left for later.
    async with session_factory() as session:
        assert (
            await broker.sweep_short_grants(
                session, older_than=timedelta(hours=6), limit=50
            )
            == 0
        )
    async with session_factory() as session:
        await session.execute(
            update(ServiceGrant).values(
                reach_checked_at=datetime.now(UTC) - timedelta(hours=7)
            )
        )
        await session.commit()
    async with session_factory() as session:
        assert (
            await broker.sweep_short_grants(
                session, older_than=timedelta(hours=6), limit=50
            )
            == 1
        )

    (grant,) = await _grants(session_factory, agent)
    assert grant.resources["repository_ids"] == [789, 790]
    # Nothing missing now: the next sweep passes it by.
    async with session_factory() as session:
        await session.execute(
            update(ServiceGrant).values(
                reach_checked_at=datetime.now(UTC) - timedelta(hours=7)
            )
        )
        await session.commit()
    async with session_factory() as session:
        assert (
            await broker.sweep_short_grants(
                session, older_than=timedelta(hours=6), limit=50
            )
            == 0
        )
