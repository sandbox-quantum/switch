"""The GitHub adapter, with GitHub's side faked.

The person's sign-in (`GitHubConnections`) and the App's token endpoint
(`GitHubInstallationCredentials.mint`) are replaced; what is under test is
what the adapter asks of them and how it answers the broker.
"""

from __future__ import annotations

import json
import logging
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock

import httpx
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

from switch_core.config import SwitchConfig
from switch_core.connections.adapters import (
    AccessToken,
    ConnectionNotRevocable,
    ConnectionSecret,
    IssueRequest,
    ReauthorizationRequiredError,
    ServiceAdapterError,
    ServiceUnavailableError,
)
from switch_core.connections.adapters import github as github_adapter
from switch_core.connections.adapters.github import GitHubAdapter, load_github_app
from switch_core.connections.loader import CATALOG
from switch_core.providers import github as github_provider
from switch_core.providers.github import (
    GitHubAuthorizationError,
    GitHubError,
    GitHubUnavailableError,
    TokenOwner,
    token_owner,
)
from switch_core.providers.github_installation import (
    GitHubPermissionsUnavailableError,
    InstallationToken,
)

READ = CATALOG["github"].definition.access.read.model_dump(exclude_none=True)  # type: ignore[union-attr]
WRITE = CATALOG["github"].definition.access.write.model_dump(exclude_none=True)  # type: ignore[union-attr]
INSTALLATIONS = [
    {
        "id": 456,
        "account": "example-org",
        "repositories": [
            {"id": 789, "name": "example-org/app", "permissions": {"push": True}},
            {"id": 790, "name": "example-org/docs", "permissions": {"push": False}},
        ],
    }
]


def _request(access: str, resources: dict) -> IssueRequest:
    return IssueRequest(
        service="github",
        access=access,  # type: ignore[arg-type]
        reach=WRITE if access == "write" else READ,
        resources=resources,
        pasted=False,
    )


async def _reach(token: str, installation_id: int, wanted: set[int]) -> list | None:
    """`installation_repositories` over `INSTALLATIONS`."""
    for installation in INSTALLATIONS:
        if installation["id"] == installation_id:
            return [r for r in installation["repositories"] if r["id"] in wanted]
    return None


@pytest.fixture
def github() -> AsyncMock:
    connections = AsyncMock()
    connections.installation_repositories = AsyncMock(side_effect=_reach)
    return connections


@pytest.fixture
def signer() -> AsyncMock:
    signer = AsyncMock()
    signer.mint = AsyncMock(
        return_value=InstallationToken(
            "ghs_synthetic", datetime.now(UTC) + timedelta(hours=1), [789]
        )
    )
    return signer


@pytest.fixture
def adapter(github: AsyncMock, signer: AsyncMock) -> GitHubAdapter:
    return GitHubAdapter(CATALOG["github"].definition, github, signer, read_only=False)


class TestRefresh:
    async def test_a_lapsed_sign_in_needs_reauthorization(
        self, adapter: GitHubAdapter, github: AsyncMock
    ) -> None:
        secret = ConnectionSecret(
            {"refresh_token": "ghr_x", "refresh_expires_at": time.time() - 1}
        )
        with pytest.raises(ReauthorizationRequiredError):
            await adapter.refresh(secret)
        github.exchange.assert_not_called()

    @pytest.mark.parametrize(
        ("raised", "expected"),
        [
            (GitHubAuthorizationError("revoked"), ReauthorizationRequiredError),
            (GitHubUnavailableError("down"), ServiceUnavailableError),
            (GitHubError("odd"), ServiceAdapterError),
        ],
    )
    async def test_github_refusals_map_to_the_brokers_errors(
        self, adapter: GitHubAdapter, github: AsyncMock, raised, expected
    ) -> None:
        github.exchange = AsyncMock(side_effect=raised)
        secret = ConnectionSecret(
            {"refresh_token": "ghr_x", "refresh_expires_at": time.time() + 60}
        )
        with pytest.raises(expected):
            await adapter.refresh(secret)

    async def test_a_refresh_keeps_what_it_does_not_replace(
        self, adapter: GitHubAdapter, github: AsyncMock
    ) -> None:
        github.exchange = AsyncMock(
            return_value={"access_token": "gho_new", "refresh_token": "ghr_new"}
        )
        secret = ConnectionSecret(
            {
                "access_token": "gho_old",
                "refresh_token": "ghr_old",
                "refresh_expires_at": time.time() + 60,
                "login": "ada",
                "user_id": 1001,
            }
        )
        renewed = await adapter.refresh(secret)
        github.exchange.assert_awaited_once_with(
            {"grant_type": "refresh_token", "refresh_token": "ghr_old"}
        )
        assert renewed.values["access_token"] == "gho_new"
        assert (renewed.values["login"], renewed.values["user_id"]) == ("ada", 1001)


class TestGrantChecks:
    async def test_the_resources_come_back_in_order(
        self, adapter: GitHubAdapter
    ) -> None:
        checked = await adapter.check_grant(
            "gho_user",
            _request("read", {"installation_id": 456, "repository_ids": [790, 789]}),
        )
        assert checked == {
            "installation_id": 456,
            "repository_ids": [789, 790],
            "repository_names": ["example-org/app", "example-org/docs"],
        }

    @pytest.mark.parametrize(
        "resources",
        [
            {},
            {"installation_id": 456, "repository_ids": []},
            {"installation_id": 456, "repository_ids": [789, 789]},
            {"installation_id": 456, "repository_ids": list(range(1, 502))},
            {"installation_id": True, "repository_ids": [789]},
        ],
    )
    async def test_a_malformed_reach_is_refused_before_asking_github(
        self, adapter: GitHubAdapter, github: AsyncMock, resources
    ) -> None:
        with pytest.raises(ServiceAdapterError, match="1 to 500"):
            await adapter.check_grant("gho_user", _request("read", resources))
        github.installation_repositories.assert_not_called()

    async def test_an_installation_the_person_no_longer_reaches(
        self, adapter: GitHubAdapter
    ) -> None:
        with pytest.raises(ServiceAdapterError, match="installation"):
            await adapter.check_grant(
                "gho_user",
                _request("read", {"installation_id": 999, "repository_ids": [789]}),
            )

    async def test_a_repository_the_person_no_longer_sees(
        self, adapter: GitHubAdapter
    ) -> None:
        with pytest.raises(ServiceAdapterError, match="1 of the chosen"):
            await adapter.check_grant(
                "gho_user",
                _request("read", {"installation_id": 456, "repository_ids": [789, 1]}),
            )

    async def test_write_needs_push_on_every_repository(
        self, adapter: GitHubAdapter
    ) -> None:
        resources = {"installation_id": 456, "repository_ids": [789, 790]}
        assert await adapter.check_grant("gho_user", _request("read", resources))
        with pytest.raises(ServiceAdapterError, match="example-org/docs"):
            await adapter.check_grant("gho_user", _request("write", resources))

    async def test_a_revoked_sign_in_needs_reauthorization(
        self, adapter: GitHubAdapter, github: AsyncMock
    ) -> None:
        github.installation_repositories = AsyncMock(
            side_effect=GitHubAuthorizationError("401")
        )
        with pytest.raises(ReauthorizationRequiredError):
            await adapter.check_grant(
                "gho_user",
                _request("read", {"installation_id": 456, "repository_ids": [789]}),
            )


class TestIssue:
    async def test_mints_for_exactly_the_grant_with_the_levels_permissions(
        self, adapter: GitHubAdapter, signer: AsyncMock, github: AsyncMock
    ) -> None:
        issued = await adapter.issue(
            AccessToken("gho_user", datetime.now(UTC) + timedelta(hours=8)),
            _request("read", {"installation_id": 456, "repository_ids": [789]}),
        )
        github.installation_repositories.assert_awaited_once_with(
            "gho_user", 456, {789}
        )
        signer.mint.assert_awaited_once_with(
            456,
            [789],
            {"checks": "read", "contents": "read", "pull_requests": "read"},
        )
        assert issued.revocable
        assert issued.resources == {
            "installation_id": 456,
            "repository_ids": [789],
            "repository_names": ["example-org/app"],
        }
        assert issued.token not in repr(issued)

    async def test_falls_back_to_required_permissions_when_app_lacks_optional_checks(
        self, adapter: GitHubAdapter, signer: AsyncMock
    ) -> None:
        fallback_token = InstallationToken(
            "ghs_fallback", datetime.now(UTC) + timedelta(hours=1), [789]
        )
        signer.mint = AsyncMock(
            side_effect=[
                GitHubPermissionsUnavailableError("missing checks"),
                fallback_token,
            ]
        )
        issued = await adapter.issue(
            AccessToken("gho_user", datetime.now(UTC) + timedelta(hours=8)),
            _request("read", {"installation_id": 456, "repository_ids": [789]}),
        )
        assert issued.token == "ghs_fallback"
        assert signer.mint.await_count == 2
        assert signer.mint.await_args_list[0].args == (
            456,
            [789],
            {"checks": "read", "contents": "read", "pull_requests": "read"},
        )
        assert signer.mint.await_args_list[1].args == (
            456,
            [789],
            {"contents": "read", "pull_requests": "read"},
        )

    async def test_does_not_retry_on_non_permission_mint_errors(
        self, adapter: GitHubAdapter, signer: AsyncMock
    ) -> None:
        signer.mint = AsyncMock(side_effect=GitHubUnavailableError("rate limited"))
        with pytest.raises(ServiceUnavailableError):
            await adapter.issue(
                AccessToken("gho_user", datetime.now(UTC) + timedelta(hours=8)),
                _request("read", {"installation_id": 456, "repository_ids": [789]}),
            )
        assert signer.mint.await_count == 1

    async def test_nothing_is_minted_when_the_person_lost_access(
        self, adapter: GitHubAdapter, signer: AsyncMock
    ) -> None:
        with pytest.raises(ServiceAdapterError):
            await adapter.issue(
                AccessToken("gho_user", datetime.now(UTC) + timedelta(hours=8)),
                _request("write", {"installation_id": 456, "repository_ids": [790]}),
            )
        signer.mint.assert_not_called()

    def test_the_summary_counts_what_it_reaches(self, adapter: GitHubAdapter) -> None:
        assert (
            adapter.summary("Build bot", "write", {"repository_ids": [1, 2]})
            == "Build bot can read and push to 2 repositories, acting as the GitHub App."
        )
        assert adapter.summary("Reader", "read", {"repository_ids": [1]}) == (
            "Reader can read 1 repository, acting as the GitHub App."
        )

    def test_the_summary_names_what_it_reaches_where_it_knows(
        self, adapter: GitHubAdapter
    ) -> None:
        assert adapter.summary(
            "Build bot",
            "write",
            {"repository_ids": [1, 2], "repository_names": ["o/a", "o/b"]},
        ) == ("Build bot can read and push to o/a, o/b, acting as the GitHub App.")


_BASE = dict(
    db_host="db",
    db_port="5432",
    db_user="postgres",
    db_password="pw",
    db_name="switch",
    id_server_name="switch.local",
    agent_registration_token="token",
    secret_keys="test:xxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx",
    gateway_admin_email="admin@example.com",
    gateway_admin_password="pw",
)


def _config(**overrides: object) -> SwitchConfig:
    return SwitchConfig(**{**_BASE, **overrides})  # type: ignore[arg-type]


def _app_files(tmp_path: Path) -> tuple[str, str]:
    settings = tmp_path / "github.json"
    settings.write_text(
        json.dumps(
            {
                "client_id": "example-client",
                "client_secret": "SYNTHETIC-PLACEHOLDER",
                "slug": "example-app",
                "origin": "https://switch.example.com",
            }
        )
    )
    key = tmp_path / "app.pem"
    key.write_bytes(
        rsa.generate_private_key(public_exponent=65537, key_size=2048).private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    return str(settings), str(key)


def _set_origin(settings: str, origin: str) -> None:
    path = Path(settings)
    path.write_text(json.dumps({**json.loads(path.read_text()), "origin": origin}))


class TestSettings:
    def test_both_or_neither(self, tmp_path: Path) -> None:
        settings, key = _app_files(tmp_path)
        with pytest.raises(ValueError, match="together or not at all"):
            _config(github_app_config_path=settings)
        with pytest.raises(ValueError, match="together or not at all"):
            _config(github_app_private_key_path=key)
        with pytest.raises(ValueError, match="absolute path"):
            _config(
                github_app_config_path=settings, github_app_private_key_path="a.pem"
            )

    def test_the_new_settings_name_the_app(self, tmp_path: Path, caplog) -> None:
        settings, key = _app_files(tmp_path)
        app = load_github_app(
            _config(github_app_config_path=settings, github_app_private_key_path=key)
        )
        assert app is not None
        assert app.connections.client_id == "example-client"
        assert "deprecated" not in caplog.text and "stop working" not in caplog.text

    def test_nothing_set_means_no_app(self) -> None:
        assert load_github_app(_config()) is None

    def test_an_app_on_this_computer_is_called_back_over_http(
        self, tmp_path: Path
    ) -> None:
        settings, key = _app_files(tmp_path)
        _set_origin(settings, "http://127.0.0.1:8000")
        app = load_github_app(
            _config(github_app_config_path=settings, github_app_private_key_path=key)
        )
        assert app is not None
        assert app.connections.callback == (
            "http://127.0.0.1:8000/gateway/provider-connections/github/callback"
        )

    def test_an_origin_github_would_not_call_back_stops_the_server_saying_so(
        self, tmp_path: Path
    ) -> None:
        settings, key = _app_files(tmp_path)
        _set_origin(settings, "http://switch.example.com")
        with pytest.raises(ValueError, match="'http://switch.example.com' is neither"):
            load_github_app(
                _config(
                    github_app_config_path=settings, github_app_private_key_path=key
                )
            )

    def test_the_hosted_settings_without_a_key_connect_but_cannot_grant(
        self, tmp_path: Path, caplog
    ) -> None:
        caplog.set_level(logging.WARNING)
        settings, _ = _app_files(tmp_path)
        app = load_github_app(_config(hosted_github_config_path=settings))
        assert app is not None and app.signer is None
        assert "GITHUB_APP_CONFIG_PATH" in caplog.text
        assert "not granted to agents" in caplog.text
        adapter = GitHubAdapter(
            CATALOG["github"].definition,
            app.connections,
            app.signer,
            read_only=app.read_only,
        )
        assert not adapter.can_issue


TOKEN = CATALOG["github"].definition.auth.paste_method("token")


class TestPastedToken:
    def test_the_secret_is_the_token_itself(self, adapter: GitHubAdapter) -> None:
        assert TOKEN is not None
        secret = adapter.pasted_secret(TOKEN, {"pat": "github_pat_SYNTHETIC"}, {})

        assert secret.values == {
            "access_token": "github_pat_SYNTHETIC",
            "method": "token",
        }
        pasted = adapter.pasted(secret)
        assert pasted is not None
        assert (pasted.method, pasted.values, pasted.choices) == (
            TOKEN,
            {"pat": "github_pat_SYNTHETIC"},
            {},
        )

    def test_a_sign_in_holds_no_pasted_token(self, adapter: GitHubAdapter) -> None:
        assert adapter.pasted(ConnectionSecret({"access_token": "ghu_x"})) is None

    def test_a_method_github_no_longer_takes_must_be_pasted_again(
        self, adapter: GitHubAdapter
    ) -> None:
        with pytest.raises(ReauthorizationRequiredError):
            adapter.pasted(ConnectionSecret({"access_token": "x", "method": "keys"}))

    @pytest.mark.parametrize(("expires", "ends"), [(True, "vendor"), (False, "never")])
    async def test_github_says_whether_the_token_ends(
        self, adapter: GitHubAdapter, monkeypatch, expires: bool, ends: str
    ) -> None:
        assert TOKEN is not None
        seen: list[dict] = []

        async def owner(headers: dict[str, str]) -> TokenOwner:
            seen.append(headers)
            return TokenOwner(1001, "ada-gh", expires=expires)

        monkeypatch.setattr(github_adapter, "token_owner", owner)

        assert await adapter.check_pasted(TOKEN, {"pat": "github_pat_X"}, {}) == ends
        identity = await adapter.identify_pasted(TOKEN, {"pat": "github_pat_X"}, {})
        assert (identity.account_id, identity.label) == ("1001", "ada-gh")
        assert seen == [{"Authorization": "Bearer github_pat_X"}] * 2

    async def test_a_refused_token_must_be_pasted_again(
        self, adapter: GitHubAdapter, monkeypatch
    ) -> None:
        assert TOKEN is not None

        async def refused(headers: dict[str, str]) -> TokenOwner:
            raise GitHubAuthorizationError("401")

        monkeypatch.setattr(github_adapter, "token_owner", refused)

        with pytest.raises(ReauthorizationRequiredError, match="pasted token"):
            await adapter.check_pasted(TOKEN, {"pat": "github_pat_X"}, {})

    async def test_a_pasted_token_is_not_refreshed(
        self, adapter: GitHubAdapter, github: AsyncMock
    ) -> None:
        with pytest.raises(ServiceAdapterError, match="not refreshed"):
            await adapter.refresh(
                ConnectionSecret({"access_token": "x", "method": "token"})
            )
        github.exchange.assert_not_called()

    async def test_issue_hands_out_the_token_and_mints_nothing(
        self, adapter: GitHubAdapter, signer: AsyncMock
    ) -> None:
        request = IssueRequest(
            service="github", access="write", reach=WRITE, resources={}, pasted=True
        )

        issued = await adapter.issue(AccessToken("github_pat_X", None), request)

        assert (
            issued.token,
            issued.expires_at,
            issued.resources,
            issued.revocable,
        ) == (
            "github_pat_X",
            None,
            {},
            False,
        )
        signer.mint.assert_not_called()

    async def test_a_pasted_token_cannot_be_revoked_by_switch(
        self, adapter: GitHubAdapter, github: AsyncMock
    ) -> None:
        with pytest.raises(ConnectionNotRevocable, match="Delete it in GitHub"):
            await adapter.revoke_connection(
                ConnectionSecret({"access_token": "x", "method": "token"}), "token"
            )
        github.revoke.assert_not_called()

    def test_the_summary_says_it_acts_as_the_owner(
        self, adapter: GitHubAdapter
    ) -> None:
        assert adapter.summary("planner", "write", {}) == (
            "planner can use GitHub with your personal access token, as far as "
            "it allows, acting as you."
        )


def _github_answering(monkeypatch, handler) -> None:
    real = httpx.AsyncClient

    def client(**kwargs):
        return real(transport=httpx.MockTransport(handler), **kwargs)

    monkeypatch.setattr(github_provider.httpx, "AsyncClient", client)


class TestTokenOwner:
    async def test_reads_the_account_and_the_expiration_header(
        self, monkeypatch
    ) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            assert request.url == "https://api.github.com/user"
            assert request.headers["Authorization"] == "Bearer github_pat_X"
            return httpx.Response(
                200,
                json={"id": 1001, "login": "ada-gh"},
                headers={
                    "GitHub-Authentication-Token-Expiration": "2027-01-01 00:00:00 UTC"
                },
            )

        _github_answering(monkeypatch, handler)

        owner = await token_owner({"Authorization": "Bearer github_pat_X"})

        assert owner == TokenOwner(1001, "ada-gh", expires=True)

    async def test_no_expiration_header_is_a_token_that_never_ends(
        self, monkeypatch
    ) -> None:
        _github_answering(
            monkeypatch,
            lambda request: httpx.Response(200, json={"id": 1001, "login": "ada-gh"}),
        )

        owner = await token_owner({"Authorization": "Bearer ghp_X"})

        assert owner.expires is False

    @pytest.mark.parametrize(
        ("status", "raised"),
        [
            (401, GitHubAuthorizationError),
            (503, GitHubUnavailableError),
            (403, GitHubError),
        ],
    )
    async def test_refusals(self, monkeypatch, status: int, raised) -> None:
        _github_answering(monkeypatch, lambda request: httpx.Response(status, json={}))

        with pytest.raises(raised):
            await token_owner({"Authorization": "Bearer x"})

    async def test_an_answer_without_an_account_is_refused(self, monkeypatch) -> None:
        _github_answering(
            monkeypatch, lambda request: httpx.Response(200, json={"id": "1"})
        )

        with pytest.raises(GitHubError, match="did not name"):
            await token_owner({"Authorization": "Bearer x"})


class TestGrantResources:
    async def test_lists_installations_and_repositories_for_app_sign_in(
        self, adapter: GitHubAdapter, github: AsyncMock
    ) -> None:
        github.repositories = AsyncMock(
            return_value=github_provider.GitHubReach(
                installations=INSTALLATIONS, sso_hidden=False
            )
        )

        found = await adapter.list_grant_resources("gho_x", pasted=False)

        assert found is not None
        assert found.resource_kind == "repositories"
        assert found.resource_key == "repositories"
        assert len(found.groups) == 1
        assert found.groups[0].id == "456"
        assert found.groups[0].label == "example-org"
        assert [(i.id, i.writable) for i in found.groups[0].items] == [
            ("example-org/app", True),
            ("example-org/docs", False),
        ]
        assert "SSO" not in (found.hint or "")

        github.repositories = AsyncMock(
            return_value=github_provider.GitHubReach(
                installations=INSTALLATIONS, sso_hidden=True
            )
        )
        sso_found = await adapter.list_grant_resources("gho_x", pasted=False)
        assert sso_found is not None
        assert "SSO" in (sso_found.hint or "")

    async def test_pasted_token_is_not_resource_selectable(
        self, adapter: GitHubAdapter, github: AsyncMock
    ) -> None:
        github.repositories = AsyncMock()

        assert await adapter.list_grant_resources("ghp_x", pasted=True) is None
        github.repositories.assert_not_awaited()

    async def test_resolves_repository_names_and_passes_normalized_dicts_through(
        self, adapter: GitHubAdapter, github: AsyncMock
    ) -> None:
        github.repositories = AsyncMock(
            return_value=github_provider.GitHubReach(
                installations=INSTALLATIONS, sso_hidden=False
            )
        )

        resolved = await adapter.resolve_grant_resources(
            "gho_x",
            {"repositories": ["example-org/docs", "example-org/app"]},
            pasted=False,
        )
        assert resolved == {"installation_id": 456, "repository_ids": [789, 790]}

        normalized = {"installation_id": 456, "repository_ids": [789]}
        assert (
            await adapter.resolve_grant_resources("gho_x", normalized, pasted=False)
            == normalized
        )

        with pytest.raises(ServiceAdapterError, match="Pass only"):
            await adapter.resolve_grant_resources(
                "gho_x",
                {"repositories": ["example-org/app"], "installation_id": 456},
                pasted=False,
            )

        with pytest.raises(ServiceAdapterError, match="Choose 1 to 50"):
            await adapter.resolve_grant_resources(
                "gho_x", {"repositories": []}, pasted=False
            )
